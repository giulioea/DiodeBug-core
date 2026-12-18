"""Model-specific Gemini thinking and published standard-tier price estimates."""

from datetime import datetime, timezone


def request_error(exc):
    # SDK exceptions may embed credential-bearing URLs: expose only safe codes.
    code = getattr(exc, "code", None)
    reasons = {
        400: "Google rejected the request configuration",
        401: "Google rejected the API credentials",
        403: "Google denied access; check API permissions and billing",
        404: "The selected Google model is unavailable for this account; choose another model",
        429: "Google quota or rate limit reached; check the project quota and billing",
        500: "Google encountered a temporary server error",
        503: "Google is temporarily unavailable",
        504: "Google timed out before completing the request",
    }
    reason = reasons.get(code, "Gemini request failed (" + type(exc).__name__ + ")")
    return (
        reason
        + (f" (HTTP {code})" if code in reasons else "")
        + "; completed calls are preserved and charges may be unknown."
    )


def thinking_config(model, effort, max_output):
    if model.removeprefix("models/").startswith("gemini-2.5-"):
        budget = {"low": 512, "medium": 4096, "high": 16384}[effort]
        return {"thinking_budget": max(512, min(budget, max_output - 512))}
    return {"thinking_level": effort}


def model_pricing(settings, model):
    # Verified against ai.google.dev/gemini-api/docs/pricing, 2026-11-06.
    # Estimates only: actual charges remain unknown unless reported by Google.
    rates = (
        settings.gemini_input_usd,
        settings.gemini_output_usd,
        settings.gemini_search_usd,
    )
    if model == settings.gemini_model and all(rate >= 0 for rate in rates):
        return rates
    flash = (
        (0.75, 3.75, 0.014)
        if datetime.now(timezone.utc).year < 2027
        else (1.5, 7.5, 0.014)
    )
    return {
        "gemini-4-hydrogen": (1.50, 7.50, 0.014),
        "gemini-3.8-flash": flash,
        "gemini-2.5-flash-lite": (0.1, 0.4, 0.035),
        "gemini-3.5-flash-lite": (0.3, 2.5, 0.014),
    }.get(model)


def gemini_estimate(settings, model, usage, *, search_queries=0):
    rates = model_pricing(settings, model)
    counts = usage
    if (
        rates is None
        or not {"input_tokens", "output_tokens"} <= counts.keys()
        or search_queries is None
    ):
        return None
    # Standard list-price estimate before any free quotas or caching discounts.
    return (
        counts["input_tokens"] * rates[0]
        + (counts["output_tokens"] + counts.get("reasoning_tokens", 0)) * rates[1]
    ) / 1_000_000 + search_queries * rates[2]
