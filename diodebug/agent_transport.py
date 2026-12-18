"""One paid tool-loop turn, with durable accounting and no transport retries."""

import json

import httpx

from .db import atomic_json, identifier
from .gemini_config import gemini_estimate
from .provider import API, ProviderError, deadline, openrouter_error


def turn(boundary, review, key, request, validator):
    store = boundary.store
    previous = store.rows(
        "SELECT id FROM attempts WHERE review_id=? AND task_key=? AND status='succeeded' ORDER BY started DESC LIMIT 1",
        (review["id"], key),
    )
    if previous:
        reply = json.loads(
            (
                store.folder(review["id"])
                / "attempts"
                / previous[0]["id"]
                / "result.json"
            ).read_text()
        )
        validator(reply)
        return reply
    aid = identifier()
    folder = store.folder(review["id"]) / "attempts" / aid
    folder.mkdir(parents=True)
    store.begin_attempt(aid, review, key)
    received = False
    try:
        if review["settings"]["backend"] == "openrouter":
            with (
                deadline(review["settings"]["timeout"]),
                httpx.Client(
                    transport=boundary.transport, timeout=review["settings"]["timeout"]
                ) as client,
            ):
                response = client.post(
                    API + "/chat/completions",
                    json=request,
                    headers={"Authorization": "Bearer " + boundary.settings.api_key},
                )
                received = True
                reply = response.json()
                usage = reply.get("usage") or {}
                store.execute(
                    "UPDATE attempts SET generation_id=?,cost=?,usage=? WHERE id=?",
                    (reply.get("id"), usage.get("cost"), json.dumps(usage), aid),
                )
                if response.is_error or reply.get("error"):
                    raise ProviderError(openrouter_error(reply, response.status_code))
                response.raise_for_status()
        else:
            from google import genai
            from google.genai import types

            options = types.HttpOptions(
                timeout=review["settings"]["timeout"] * 1000,
                retry_options=types.HttpRetryOptions(attempts=1),
            )
            client = (
                boundary.client_factory()
                if boundary.client_factory
                else genai.Client(
                    vertexai=False,
                    api_key=boundary.settings.gemini_key,
                    http_options=options,
                )
            )
            try:
                with deadline(review["settings"]["timeout"]):
                    response = client.models.generate_content(
                        model=review["model"],
                        contents=[
                            types.Content.model_validate(c) for c in request["contents"]
                        ],
                        config=types.GenerateContentConfig.model_validate(
                            request["config"]
                        ),
                    )
                received = True
                usage = (
                    response.usage_metadata.model_dump(mode="json", exclude_none=True)
                    if response.usage_metadata
                    else {}
                )
                if response.usage_metadata:
                    u = response.usage_metadata
                    usage.update(
                        input_tokens=u.prompt_token_count or 0,
                        output_tokens=u.candidates_token_count or 0,
                        reasoning_tokens=u.thoughts_token_count or 0,
                        cached_input_tokens=u.cached_content_token_count or 0,
                    )
                estimate = gemini_estimate(boundary.settings, review["model"], usage)
                store.execute(
                    "UPDATE attempts SET generation_id=?,usage=?,estimated_cost=? WHERE id=?",
                    (
                        getattr(response, "response_id", None),
                        json.dumps(usage),
                        estimate,
                        aid,
                    ),
                )
                if (
                    not response.candidates
                    or str(response.candidates[0].finish_reason).split(".")[-1]
                    != "STOP"
                ):
                    raise ProviderError(
                        "Gemini returned blocked or incomplete tool output."
                    )
                content = response.candidates[0].content
                reply = {"content": content.model_dump(mode="json", exclude_none=True)}
            finally:
                client.close()
        validator(reply)
        atomic_json(folder / "result.json", reply)
        store.finish_attempt(aid, "succeeded")
        return reply
    except Exception as exc:
        if review["settings"]["backend"] == "gemini" and not isinstance(
            exc, ProviderError
        ):
            from .gemini_config import request_error

            message = request_error(exc)
        elif isinstance(exc, ProviderError):
            message = boundary.scrub(str(exc))
        else:
            message = (
                "Tool turn request or validation failed (" + type(exc).__name__ + ")."
            )
        store.finish_attempt(aid, "failed" if received else "unknown", message[:2000])
        raise ProviderError(message) from None
