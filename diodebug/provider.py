"""OpenRouter boundary: explicit calls, native PDFs, durable attempts, no retries."""

import base64
import copy
import json
import math
import re
import signal
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import httpx

from .db import atomic_json, identifier, now
from .models import response_schema
from .parser import likely_ics

API = "https://openrouter.ai/api/v1"


class ProviderError(RuntimeError):
    pass


@contextmanager
def deadline(seconds):
    """Wall clock deadline for the worker's main thread, including HTTP keepalives."""
    if threading.current_thread() is not threading.main_thread():
        raise ProviderError("Paid calls must run in the separate worker main thread.")

    def expired(signum, frame):
        raise TimeoutError(
            "Operation exceeded its execution deadline; remote billing outcome may be unknown."
        )

    previous = signal.signal(signal.SIGALRM, expired)
    previous_timer = signal.getitimer(signal.ITIMER_REAL)
    started = time.monotonic()
    limit = min(seconds, previous_timer[0]) if previous_timer[0] else seconds
    signal.setitimer(signal.ITIMER_REAL, limit)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
        if previous_timer[0]:
            signal.setitimer(
                signal.ITIMER_REAL,
                max(0.000001, previous_timer[0] - (time.monotonic() - started)),
                previous_timer[1],
            )


def wire_schema(schema):
    # Adapt array bounds for provider schema compatibility.
    # Retain these bounds in the Pydantic validator; only adapt the wire schema.
    if isinstance(schema, list):
        return [wire_schema(v) for v in schema]
    if not isinstance(schema, dict):
        return schema
    result = {
        k: wire_schema(v)
        for k, v in schema.items()
        if k not in ("maxItems", "minItems")
    }
    bounds = []
    if "minItems" in schema:
        bounds.append(f"at least {schema['minItems']} items")
    if "maxItems" in schema:
        bounds.append(f"at most {schema['maxItems']} items")
    if bounds:
        result["description"] = (
            result.get("description", "") + " Return " + " and ".join(bounds) + "."
        ).strip()
    return result


def discovery_from_citations(schema, payload, message):
    """Select only HTTPS URLs present in both the answer and search receipts."""
    observed = {
        a.get("url_citation", {}).get("url")
        for a in message.get("annotations", [])
        if a.get("type") == "url_citation"
    }
    selected = []
    for token in re.findall(r'https://[^\s<>"`{}\[\]]+', message.get("content") or ""):
        url = next(
            (value for value in (token, token.rstrip(".,;:!?)'")) if value in observed),
            None,
        )
        if url and url not in selected:
            selected.append(url)
    return schema.model_validate(
        {
            "candidates": [
                {
                    "url": url,
                    "manufacturer": payload.get("manufacturer", ""),
                    "reason": "URL selected in the search answer and backed by an observed citation; PDF and exact part identity still require validation.",
                }
                for url in selected[:5]
            ],
            "limitations": []
            if selected
            else [
                "No HTTPS document URL was selected with an observed search citation. Supply a matching PDF manually."
            ],
        }
    )


def openrouter_error(raw, status_code=None):
    error = raw.get("error", {})
    if not isinstance(error, dict):
        error = {"message": str(error)}
    code = error.get("code", status_code)
    metadata = error.get("metadata") or {}
    if str(code) in ("408", "504") or (
        isinstance(metadata, dict) and metadata.get("error_type") == "timeout"
    ):
        label = f" ({code})" if code else ""
        return f"OpenRouter timed out while generating this response{label}. Completed work is saved. Retry remaining work to continue; the timed-out request may have been charged."
    message = error.get("message", str(error))
    return (
        f"OpenRouter error {code}: {message}"
        if code
        else "OpenRouter returned an error: " + message
    )


class OpenRouter:
    def __init__(self, settings, store, transport=None):
        self.settings, self.store = settings, store
        self.transport = transport

    def scrub(self, value):
        if isinstance(value, str):
            return (
                value.replace(self.settings.api_key, "[REDACTED]")
                if self.settings.api_key
                else value
            )
        if isinstance(value, list):
            return [self.scrub(v) for v in value]
        if isinstance(value, dict):
            return {k: self.scrub(v) for k, v in value.items()}
        return value

    def ready(self, backend=None):
        return bool(self.settings.api_key)

    def model_info(self, model, refresh=False, backend=None):
        path = self.store.root / "model-pricing.json"
        cached = json.loads(path.read_text()) if path.exists() else None
        if cached and not refresh:
            age = (
                datetime.now(timezone.utc)
                - datetime.fromisoformat(cached["checked_at"])
            ).total_seconds()
            if age < 86400 and any(item["id"] == model for item in cached["models"]):
                return self._select(cached, model, False)
        try:
            with httpx.Client(transport=self.transport, timeout=15) as client:
                response = client.get(API + "/models")
                response.raise_for_status()
                items = response.json()["data"]
            cached = {"checked_at": now(), "models": items}
            atomic_json(path, cached)
            return self._select(cached, model, False)
        except (httpx.HTTPError, ValueError, KeyError):
            if cached:
                return self._select(cached, model, True)
            raise ProviderError(
                "Model pricing is unavailable. Check the connection and refresh the estimate."
            )

    @staticmethod
    def _select(cached, model, stale):
        info = next((m for m in cached["models"] if m["id"] == model), None)
        if not info:
            raise ProviderError(
                f"Configured model {model} is not in the OpenRouter catalog."
            )
        if "file" not in info.get("architecture", {}).get("input_modalities", []):
            raise ProviderError("Configured model does not support native PDF input.")
        supported = info.get("supported_parameters", [])
        if not {"response_format", "tools"} <= set(supported):
            raise ProviderError(
                "Configured model must support structured output and search tools."
            )
        return {**info, "checked_at": cached["checked_at"], "stale": stale}

    def call(
        self,
        review,
        task_key,
        system,
        payload,
        schema,
        documents=(),
        search=False,
        validator=None,
    ):
        successful = self.store.rows(
            "SELECT id FROM attempts WHERE review_id=? AND task_key=? AND status='succeeded' ORDER BY started DESC LIMIT 1",
            (review["id"], task_key),
        )
        if successful:
            saved = (
                self.store.folder(review["id"])
                / "attempts"
                / successful[0]["id"]
                / "result.json"
            )
            result = schema.model_validate_json(saved.read_text())
            if validator:
                validator(result)
            return result
        if not self.settings.api_key:
            raise ProviderError(
                "Set OPENROUTER_API_KEY before starting an OpenRouter review."
            )
        content = [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]
        total_bytes = 0
        for document in documents:
            raw = Path(document["path"]).read_bytes()
            total_bytes += len(raw)
            content.append(
                {
                    "type": "file",
                    "file": {
                        "filename": f"{document['id']}.pdf",
                        "file_data": "data:application/pdf;base64,"
                        + base64.b64encode(raw).decode("ascii"),
                    },
                }
            )
        if total_bytes > 35 * 1024 * 1024:
            raise ProviderError(
                "Combined task PDFs exceed the 35 MiB local request limit. Split the subsystem before retrying."
            )
        configuration = review["settings"]
        limit = configuration["max_output"]
        price = review["estimate"].get("model_info", {})
        pages = sum(d["pages"] for d in documents)
        estimated_input = len(content[0]["text"]) + len(system) + pages * 258
        if estimated_input + limit > price.get("context_length", 1048576):
            raise ProviderError(
                "Task exceeds the model context window. No connectivity or PDF content was truncated."
            )
        body = {
            "model": review["model"],
            "stream": False,
            "max_tokens": limit,
            "reasoning": {"effort": configuration["reasoning"]},
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": content},
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": schema.__name__,
                    "strict": True,
                    "schema": wire_schema(response_schema(schema)),
                },
            },
            "provider": {"require_parameters": True, "data_collection": "deny"},
            "usage": {"include": True},
        }
        if documents:
            body["plugins"] = [{"id": "file-parser", "pdf": {"engine": "native"}}]
        if search:
            # Grounded search answers can be prose even when a JSON schema is supplied.
            # Construct discovery records from observed citations instead of repairing text.
            body.pop("response_format")
            body["tools"] = [
                {
                    "type": "openrouter:web_search",
                    "parameters": {
                        "engine": "exa",
                        "max_uses": 1,
                        "max_results": 5,
                        "max_total_results": 5,
                        "max_characters": 2000,
                    },
                }
            ]
        attempt_id = identifier()
        folder = self.store.folder(review["id"]) / "attempts" / attempt_id
        folder.mkdir(parents=True)
        self.store.begin_attempt(attempt_id, review, task_key)
        response_received = False
        try:
            with (
                deadline(configuration["timeout"]),
                httpx.Client(
                    transport=self.transport, timeout=configuration["timeout"]
                ) as client,
            ):
                # Server-side inference cannot be interrupted by a client deadline.
                # httpx read/write timeouts are complemented by the worker process deadline.
                response = client.post(
                    API + "/chat/completions",
                    json=body,
                    headers={"Authorization": "Bearer " + self.settings.api_key},
                )
                response_received = True
                raw = response.json()
                usage = raw.get("usage") or {}
                cost = usage.get("cost")
                generation = raw.get("id")
                if cost is None and generation:
                    try:
                        metadata = client.get(
                            API + "/generation",
                            params={"id": generation},
                            headers={
                                "Authorization": "Bearer " + self.settings.api_key
                            },
                            timeout=10,
                        )
                        metadata.raise_for_status()
                        billing = metadata.json()["data"]
                        cost = billing.get("total_cost")
                    except (httpx.HTTPError, ValueError, KeyError):
                        pass
                self.store.execute(
                    "UPDATE attempts SET generation_id=?,cost=?,usage=? WHERE id=?",
                    (generation, cost, json.dumps(usage), attempt_id),
                )
                if response.is_error:
                    error = raw.get("error", {})
                    message = openrouter_error(raw, response.status_code)
                    metadata = (
                        error.get("metadata", {}) if isinstance(error, dict) else {}
                    )
                    retry_after = response.headers.get("retry-after") or metadata.get(
                        "headers", {}
                    ).get("Retry-After")
                    if retry_after:
                        message += f" Retry after {retry_after} seconds; completed calls are preserved."
                    raise ProviderError(message)
                response.raise_for_status()
            if raw.get("error"):
                raise ProviderError(openrouter_error(raw))
            choice = raw["choices"][0]
            if choice.get("finish_reason") != "stop":
                raise ProviderError(
                    "Model response was incomplete: " + str(choice.get("finish_reason"))
                )
            result = (
                discovery_from_citations(schema, payload, choice["message"])
                if search
                else schema.model_validate_json(choice["message"]["content"])
            )
            if validator:
                validator(result)
            atomic_json(folder / "result.json", self.scrub(result.model_dump()))
            self.store.finish_attempt(attempt_id, "succeeded")
            return result
        except Exception as exc:
            status = "failed" if response_received else "unknown"
            message = (
                self.scrub(str(exc))
                if isinstance(exc, ProviderError)
                else (
                    "OpenRouter request or validation failed ("
                    + type(exc).__name__
                    + ")."
                )
            )
            self.store.finish_attempt(attempt_id, status, message[:2000])
            raise ProviderError(message) from None


def estimate_cost(graph, info, settings, tasks=None, parts=None, documents=None):
    if info.get("pricing") is None:
        return {
            "available": True,
            "low": None,
            "high": None,
            "pricing_checked_at": info["checked_at"],
            "stale_pricing": info["stale"],
            "model_info": info,
            "assumptions": "Provider reports no monetary price. Actual charges remain unknown, not zero.",
        }
    count = len(likely_ics(graph))
    unique = len({graph["components"][r]["value"] for r in likely_ics(graph)})
    subsystems = max(1, math.ceil(len(graph["components"]) / 50))
    calls = 2 + count + subsystems
    search_count = unique
    page_low, page_high = count * 20, count * 200
    if tasks is not None:
        calls = 2 + len(tasks)
        search_count = len(
            {p["part_number"] for p in parts or [] if p["status"] != "skipped"}
        )
        documents = documents or {}
        page_low = page_high = 0
        for task in tasks:
            refs = json.loads(task["refs"])
            ids = {
                p["document_id"]
                for p in parts or []
                if p["ref"] in refs and p["document_id"]
            }
            known = sum(documents[d]["pages"] for d in ids)
            missing = len(
                {
                    p["part_number"]
                    for p in parts or []
                    if p["ref"] in refs and p["status"] == "unresolved"
                }
            )
            page_low += known + missing * 20
            page_high += known + missing * 200
    prompt_rate = float(info["pricing"]["prompt"])
    image_rate = float(info["pricing"].get("image", prompt_rate))
    output_rate = float(info["pricing"]["completion"])
    if settings.get("engine_version") == "specialist-v2":
        scopes = len(tasks) if tasks is not None else subsystems + 4
        # Tool conversations can need several separately billed generations.
        # Return a bounded scenario range, not the old one-call-per-scope estimate.
        low_calls = min(
            settings["review_max_calls"],
            1 + scopes * 3 + max(1, math.ceil(scopes / 4)) * 3,
        )
        high_calls = settings["review_max_calls"]
        input_per_turn = max(4000, len(graph["text"]) / 4 / max(1, subsystems) + 4000)
        low = low_calls * (input_per_turn * prompt_rate + 1500 * output_rate)
        high = high_calls * (
            (input_per_turn * 3 + 12000) * prompt_rate
            + settings["max_output"] * output_rate
        )
        return {
            "available": True,
            "low": round(low, 4),
            "high": round(high, 4),
            "estimated_calls": low_calls,
            "estimated_call_range": [low_calls, high_calls],
            "estimated_searches": search_count,
            "pdf_pages": [page_low, page_high],
            "pricing_checked_at": info["checked_at"],
            "stale_pricing": info["stale"],
            "model_info": info,
            "assumptions": f"Functional scopes, interface checks and independent verification use multi-turn evidence tools. Scenario: {low_calls}–{high_calls} separately billed generations, with variable history and page-image input. Search/discovery and actual token use may vary. The attempt ceiling is not a dollar cap; this estimate is not a spending cap.",
        }
    size = len(graph["text"])
    token_low = calls * (size / 4 + 1500)
    token_high = calls * (size / 2 + 5000)
    low = (
        token_low * prompt_rate
        + page_low * 258 * image_rate
        + calls * 2000 * output_rate
    )
    high = (
        token_high * prompt_rate
        + page_high * 258 * image_rate
        + calls * settings["max_output"] * output_rate
    )
    search_low = search_count * (
        settings["search_usd"] + 6000 * prompt_rate + 2000 * output_rate
    )
    search_high = search_count * (
        settings["search_usd"]
        + 10000 * prompt_rate
        + settings["max_output"] * output_rate
    )
    return {
        "available": True,
        "low": round(low + search_low, 4),
        "high": round(high + search_high, 4),
        "estimated_calls": calls,
        "estimated_searches": search_count,
        "pdf_pages": [page_low, page_high],
        "pricing_checked_at": info["checked_at"],
        "stale_pricing": info["stale"],
        "model_info": info,
        "assumptions": "One planning call, IC/subsystem calls, and one final merge using saved findings and the netlist without resending PDFs; 20–200 pages per unknown PDF; 2,000–configured maximum output tokens per call including reasoning. Search and PDF input included. This is an estimate, not a spending cap.",
    }


class Providers:
    def __init__(self, settings, store):
        from .gemini_provider import Gemini

        self.settings, self.store = settings, store
        self.providers = {
            "openrouter": OpenRouter(settings, store),
            "gemini": Gemini(settings, store),
        }

    def ready(self, backend=None):
        backend = backend or self.settings.backend
        return (
            backend in self.settings.enabled_backends
            and bool(self.settings.model_for(backend))
            and self.providers[backend].ready()
        )

    def model_info(self, model, refresh=False, backend=None):
        backend = backend or self.settings.backend
        if (
            backend not in self.settings.enabled_backends
            or model not in self.settings.models_for(backend)
        ):
            raise ProviderError(
                "The selected model is not configured for this provider."
            )
        return self.providers[backend].model_info(model, refresh=refresh)

    def check_budget(self, review):
        current = self.store.review(review["id"])
        if (
            self.store.execution_seconds(current["id"])
            >= current["settings"]["review_wall_seconds"]
        ):
            raise InterruptedError(
                "Review time limit reached. Increase DIODEBUG_REVIEW_WALL_SECONDS if needed."
            )
        if self.store.review_bytes(current["id"]) > self.settings.max_review_bytes:
            raise InterruptedError("Local review storage limit reached.")

    def call(self, review, task_key, *args, **kwargs):
        self.check_budget(review)
        backend = review["settings"]["backend"]
        self.model_info(review["model"], backend=backend)
        # Successful checkpoints are free to reuse; attempts, including failures, consume the ceiling.
        succeeded = self.store.rows(
            "SELECT id FROM attempts WHERE review_id=? AND task_key=? AND status='succeeded'",
            (review["id"], task_key),
        )
        if not succeeded:
            with self.store.connect() as db:
                count = db.execute(
                    "SELECT COUNT(*) FROM attempts WHERE review_id=?", (review["id"],)
                ).fetchone()[0]
                if count >= review["settings"]["review_max_calls"]:
                    raise InterruptedError(
                        "Review call ceiling reached. Start a fresh review for a new budget."
                    )
        elapsed = self.store.execution_seconds(review["id"])
        remaining = max(1, int(review["settings"]["review_wall_seconds"] - elapsed))
        bounded = copy.deepcopy(review)
        bounded["settings"]["timeout"] = min(remaining, review["settings"]["timeout"])
        return self.providers[backend].call(bounded, task_key, *args, **kwargs)

    def scrub(self, value):
        if isinstance(value, str):
            for key in (self.settings.api_key, self.settings.gemini_key):
                if key:
                    value = value.replace(key, "[REDACTED]")
        return value

    def step(self, review, task_key, request, validator):
        """Reserve every tool-loop generation against the shared review budget."""
        from .agent_transport import turn

        self.check_budget(review)
        self.model_info(review["model"], backend=review["settings"]["backend"])
        cached = self.store.rows(
            "SELECT id FROM attempts WHERE review_id=? AND task_key=? AND status='succeeded'",
            (review["id"], task_key),
        )
        if not cached:
            count = self.store.rows(
                "SELECT COUNT(*) AS n FROM attempts WHERE review_id=?", (review["id"],)
            )[0]["n"]
            if count >= review["settings"]["review_max_calls"]:
                raise InterruptedError(
                    "Review call ceiling reached. Adjust DIODEBUG_REVIEW_MAX_CALLS if needed."
                )
        bounded = copy.deepcopy(review)
        remaining = max(
            1,
            int(
                review["settings"]["review_wall_seconds"]
                - self.store.execution_seconds(review["id"])
            ),
        )
        bounded["settings"]["timeout"] = min(review["settings"]["timeout"], remaining)
        return turn(
            self.providers[review["settings"]["backend"]],
            bounded,
            task_key,
            request,
            validator,
        )
