"""Direct Gemini API boundary with durable attempts and no automatic retries."""

import json
from pathlib import Path
from urllib.parse import urlsplit

from .db import atomic_json, identifier, now
from .gemini_config import (
    gemini_estimate,
    model_pricing,
    request_error,
    thinking_config,
)
from .models import response_schema
from .provider import ProviderError, deadline

# Grounded links are restricted to Google's end-user display workflow.
GOOGLE_SEARCH_ENABLED = False


class Gemini:
    def __init__(self, settings, store, client_factory=None):
        self.settings, self.store, self.client_factory = settings, store, client_factory

    def ready(self):
        return bool(self.settings.gemini_key)

    def model_info(self, model, refresh=False):
        rates = model_pricing(self.settings, model)
        if rates is None:
            raise ProviderError(
                "Configure input, output and search prices for the selected Gemini model."
            )
        return {
            "id": model,
            "checked_at": now(),
            "stale": False,
            "context_length": 1048576,
            "pricing": {
                "prompt": str(rates[0] / 1e6),
                "completion": str(rates[1] / 1e6),
            },
            "pricing_source": "Published Google standard-tier estimates or default-model overrides; actual charges may differ.",
        }

    def scrub(self, value):
        if isinstance(value, str):
            for key in (self.settings.gemini_key, self.settings.api_key):
                if key:
                    value = value.replace(key, "[REDACTED]")
        return value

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
        if search and not GOOGLE_SEARCH_ENABLED:
            raise ProviderError(
                "Google Search grounding is disabled for automatic datasheet discovery."
            )
        from google import genai
        from google.genai import types

        successful = self.store.rows(
            "SELECT id FROM attempts WHERE review_id=? AND task_key=? AND status='succeeded' ORDER BY started DESC LIMIT 1",
            (review["id"], task_key),
        )
        if successful:
            result = schema.model_validate_json(
                (
                    self.store.folder(review["id"])
                    / "attempts"
                    / successful[0]["id"]
                    / "result.json"
                ).read_text()
            )
            if validator:
                validator(result)
            return result
        if not self.ready():
            raise ProviderError("Set GEMINI_API_KEY before starting a Gemini review.")
        parts = [types.Part.from_text(text=json.dumps(payload, ensure_ascii=False))]
        size = 0
        for document in documents:
            raw = Path(document["path"]).read_bytes()
            size += len(raw)
            # Inline requests are deliberately bounded; no persistent provider file uploads.
            if size > 15 * 1024 * 1024:
                raise ProviderError(
                    "Gemini inline PDFs exceed the 15 MiB local task limit; reduce the task documents."
                )
            parts.append(types.Part.from_bytes(data=raw, mime_type="application/pdf"))
        attempt_id = identifier()
        folder = self.store.folder(review["id"]) / "attempts" / attempt_id
        folder.mkdir(parents=True)
        self.store.begin_attempt(attempt_id, review, task_key)
        client = None
        received = False
        try:
            options = types.HttpOptions(
                timeout=review["settings"]["timeout"] * 1000,
                retry_options=types.HttpRetryOptions(attempts=1),
            )
            client = (
                self.client_factory()
                if self.client_factory
                else genai.Client(
                    vertexai=False,
                    api_key=self.settings.gemini_key,
                    http_options=options,
                )
            )
            config = {
                "system_instruction": system,
                "max_output_tokens": review["settings"]["max_output"],
                "thinking_config": thinking_config(
                    review["model"],
                    review["settings"]["reasoning"],
                    review["settings"]["max_output"],
                ),
            }
            if search:
                config["tools"] = [types.Tool(google_search=types.GoogleSearch())]
            else:
                from .agent import expanded_schema

                config.update(
                    response_mime_type="application/json",
                    response_json_schema=expanded_schema(response_schema(schema)),
                )
            with deadline(review["settings"]["timeout"]):
                response = client.models.generate_content(
                    model=review["model"],
                    contents=parts,
                    config=types.GenerateContentConfig(**config),
                )
            received = True
            usage = response.usage_metadata
            usage_data = (
                usage.model_dump(mode="json", exclude_none=True) if usage else {}
            )
            if usage:
                usage_data.update(
                    input_tokens=usage.prompt_token_count or 0,
                    output_tokens=usage.candidates_token_count or 0,
                    reasoning_tokens=usage.thoughts_token_count or 0,
                    cached_input_tokens=usage.cached_content_token_count or 0,
                )
            metadata = (
                response.candidates[0].grounding_metadata
                if search and response.candidates
                else None
            )
            queries = (
                len(metadata.web_search_queries)
                if metadata and metadata.web_search_queries
                else None
            )
            estimate = gemini_estimate(
                self.settings,
                review["model"],
                usage_data,
                search_queries=queries if search else 0,
            )
            self.store.execute(
                "UPDATE attempts SET generation_id=?,usage=?,estimated_cost=? WHERE id=?",
                (
                    getattr(response, "response_id", None),
                    json.dumps(usage_data),
                    estimate,
                    attempt_id,
                ),
            )
            if (
                not response.candidates
                or str(response.candidates[0].finish_reason).split(".")[-1] != "STOP"
            ):
                raise ProviderError("Gemini returned blocked or incomplete output.")
            if search:
                # Derive acquisition candidates exclusively from observed grounding sources.
                chunks = metadata.grounding_chunks if metadata else []
                candidates = []
                for chunk in chunks or []:
                    web = chunk.web
                    if (
                        web
                        and web.uri
                        and urlsplit(web.uri).scheme == "https"
                        and web.uri not in {c["url"] for c in candidates}
                    ):
                        candidates.append(
                            {
                                "url": web.uri,
                                "manufacturer": payload.get("manufacturer", ""),
                                "reason": "Observed Google Search grounding source; PDF identity still requires validation.",
                            }
                        )
                result = schema.model_validate(
                    {
                        "candidates": candidates[:5],
                        "limitations": [
                            "Grounded sources may be product pages rather than PDFs; download and part identity must be validated."
                        ],
                    }
                )
            else:
                result = schema.model_validate_json(response.text or "")
            if validator:
                try:
                    validator(result)
                except ValueError as exc:
                    atomic_json(
                        folder / "validation-error.json", {"type": type(exc).__name__}
                    )
                    label = (
                        "review plan"
                        if task_key == "decomposition"
                        else "review output"
                    )
                    raise ProviderError(
                        "Gemini returned a "
                        + label
                        + " that failed validation. Completed work is saved; retry the remaining work."
                    ) from None
            atomic_json(folder / "result.json", result.model_dump())
            self.store.finish_attempt(attempt_id, "succeeded")
            return result
        except Exception as exc:
            # Raw transport exceptions can contain URLs with credentials. Return a bounded generic message.
            message = request_error(exc)
            if isinstance(exc, ProviderError):
                message = self.scrub(str(exc))
            self.store.finish_attempt(
                attempt_id, "failed" if received else "unknown", message
            )
            raise ProviderError(message) from None
        finally:
            if client and hasattr(client, "close"):
                client.close()
