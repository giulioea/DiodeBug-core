from dataclasses import dataclass, replace
import logging
from pathlib import Path
import os
import secrets
from urllib.parse import urlsplit

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent

# Stable OpenRouter models with native PDF, tool and structured-output support.
# Catalog capability checks still run when preparing a review.
DEFAULT_OPENROUTER_MODELS = (
    'google/gemini-3.8-flash',
    'google/gemini-2.5-flash-lite',
    'google/gemini-3.5-flash-lite',
)
DEFAULT_GEMINI_MODELS = tuple(model.removeprefix('google/') for model in DEFAULT_OPENROUTER_MODELS) + ('gemini-4-hydrogen',)


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    api_key: str = ""
    gemini_key: str = ""
    model: str = "google/gemini-3.8-flash"
    openrouter_models: tuple[str, ...] = DEFAULT_OPENROUTER_MODELS
    backend: str = "openrouter"
    enabled_backends: tuple[str, ...] = ("openrouter",)
    gemini_model: str = "gemini-3.8-flash"
    gemini_models: tuple[str, ...] = DEFAULT_GEMINI_MODELS
    reasoning: str = "medium"
    engine_version: str = "specialist-v2"
    review_tool_calls: int = 24
    timeout: int = 600
    max_output: int = 32768
    search_usd: float = 0.007
    port: int = 8000
    hosted: bool = False
    public_url: str = "http://localhost:8000"
    session_secret: str = ""
    session_hours: int = 12
    max_queued: int = 2
    max_reviews: int = 20
    max_user_bytes: int = 512 * 1024 * 1024
    review_wall_seconds: int = 7200
    review_max_calls: int = 400
    gemini_input_usd: float = -1
    gemini_output_usd: float = -1
    gemini_search_usd: float = -1
    proxy_ips: str = "127.0.0.1"
    bind_host: str = ""
    free_beta: bool = False
    resend_key: str = ""
    email_from: str = ""
    core_url: str = ""
    beta_max_components: int = 150
    beta_max_pins: int = 1500
    beta_budget_micro: int = 0
    beta_review_micro: int = 0

    def beta_configuration_errors(self):
        return [name for name, valid in (
            ('DIODEBUG_ENABLED_BACKENDS=gemini', self.enabled_backends == ('gemini',)),
            ('DIODEBUG_BACKEND=gemini', self.backend == 'gemini'),
            ('DIODEBUG_ENGINE_VERSION=specialist-v2', self.engine_version == 'specialist-v2'),
            ('GEMINI_API_KEY', bool(self.gemini_key.strip())),
            ('DIODEBUG_RESEND_API_KEY', bool(self.resend_key.strip())),
            ('DIODEBUG_EMAIL_FROM', bool(self.email_from.strip())),
            ('DIODEBUG_CORE_URL (HTTPS)', self.core_url.startswith('https://') and len(self.core_url) > 8),
            ('DIODEBUG_BETA_MAX_COMPONENTS', self.beta_max_components > 0),
            ('DIODEBUG_BETA_MAX_PINS', self.beta_max_pins > 0),
            ('DIODEBUG_BETA_BUDGET_MICRO_USD', self.beta_budget_micro > 0),
            ('DIODEBUG_BETA_REVIEW_MICRO_USD', self.beta_review_micro > 0),
        ) if not valid]

    def __post_init__(self):
        if self.free_beta and (errors := self.beta_configuration_errors()):
            raise ValueError('Invalid free beta configuration: ' + ', '.join(errors))
        if any(m.removeprefix('google/') == 'gemini-4-neon'
               for m in (self.model, self.gemini_model, *self.openrouter_models, *self.gemini_models)):
            raise ValueError('Gemini 4 Neon is not available for reviews.')
        if self.engine_version not in ('legacy','specialist-v2') or not 1 <= self.review_tool_calls <= 48:
            raise ValueError('Invalid review engine or evidence tool budget.')
        if self.reasoning not in ('low','medium','high'):
            raise ValueError('Invalid reasoning level.')
        if not self.enabled_backends or not set(self.enabled_backends) <= {"openrouter", "gemini"}:
            raise ValueError("Enable only supported API backends.")
        if self.backend not in self.enabled_backends:
            raise ValueError("The default backend must be enabled.")
        parsed = urlsplit(self.public_url)
        if not parsed.hostname or parsed.path not in ("", "/") or parsed.query or parsed.fragment or parsed.username:
            raise ValueError("PUBLIC_URL must be an origin without path or credentials.")
        if parsed.scheme not in ("http", "https") or (self.hosted and parsed.scheme != "https"):
            raise ValueError("Hosted PUBLIC_URL requires HTTPS.")
        if len(self.session_secret) < 32:
            raise ValueError("Set DIODEBUG_SESSION_SECRET to at least 32 random characters.")
        if self.proxy_ips.strip() == "*":
            raise ValueError("Trust explicit proxy IPs or CIDRs, not all sources.")
        if self.bind_host not in ("", "127.0.0.1", "0.0.0.0", "::1", "::"):
            raise ValueError("Bind host must be an explicit listening address.")
        if not 1 <= self.session_hours <= 168 or not 1 <= self.max_queued <= 20 or self.max_reviews < 1:
            raise ValueError("Invalid account limits.")
        if not 60 <= self.review_wall_seconds <= 14400 or not 1 <= self.review_max_calls <= 1000:
            raise ValueError("Invalid review budgets.")
        if not 10 <= self.timeout <= 1200 or not 1024 <= self.max_output <= 65536 or self.max_user_bytes < 25 * 1024 * 1024:
            raise ValueError("Invalid request or storage limits.")

    @property
    def listen_host(self):
        return self.bind_host or ("0.0.0.0" if self.hosted else "127.0.0.1")

    @property
    def allowed_hosts(self):
        return [urlsplit(self.public_url).hostname] + ([] if self.hosted else ["localhost", "127.0.0.1", "testserver"])

    def model_for(self, backend):
        if backend not in self.enabled_backends:
            raise ValueError("Provider is disabled.")
        return self.gemini_model if backend == "gemini" else self.model

    def models_for(self, backend):
        default = self.model_for(backend)
        extra = self.openrouter_models if backend == 'openrouter' else self.gemini_models if backend == 'gemini' else ()
        return tuple(dict.fromkeys(m for m in (default, *extra) if m))

    def provider_label(self, backend, model=None):
        provider = {"openrouter": "OpenRouter", "gemini": "Google AI Studio"}[backend]
        model = model or self.model_for(backend)
        title = model.rsplit("/", 1)[-1].replace("-", " ").title() if model else "No model configured"
        if backend == 'gemini':
            return title
        return f"{provider} · {title}"

    def review_settings(self, backend, model=None):
        model = model or self.model_for(backend)
        if model not in self.models_for(backend):
            raise ValueError('Provider/model is not approved by the administrator.')
        from .gemini_config import model_pricing
        prices = model_pricing(self, model) if backend == 'gemini' else None
        return {"backend": backend, "model": model, "reasoning": self.reasoning,
                "timeout": self.timeout, "max_output": self.max_output, "search_usd": (prices[2] if prices else self.gemini_search_usd) if backend == "gemini" else self.search_usd,
                "review_wall_seconds": self.review_wall_seconds, "review_max_calls": self.review_max_calls,
                "engine_version":self.engine_version,"review_tool_calls":self.review_tool_calls}

    @classmethod
    def load(cls):
        load_dotenv(ROOT / ".env", override=False)
        def env(name, default=""):
            return os.getenv("DIODEBUG_" + name, default)
        def beta_limit(name, default):
            try:
                return int(env(name, default))
            except ValueError:
                return 0

        settings = cls(
            data_dir=Path(env("DATA_DIR", str(ROOT / "data"))).resolve(),
            api_key=os.getenv("OPENROUTER_API_KEY", ""), gemini_key=os.getenv("GEMINI_API_KEY", ""),
            model=env("OPENROUTER_MODEL", "google/gemini-3.8-flash"), gemini_model=env("GEMINI_MODEL", "gemini-3.8-flash"),
            gemini_models=tuple(x.strip() for x in env("GEMINI_MODELS", ','.join(DEFAULT_GEMINI_MODELS)).split(',') if x.strip()),
            openrouter_models=tuple(x.strip() for x in env("OPENROUTER_MODELS", ','.join(DEFAULT_OPENROUTER_MODELS)).split(',') if x.strip()),
            backend=env("BACKEND", "openrouter"),
            enabled_backends=tuple(x.strip() for x in env("ENABLED_BACKENDS", "openrouter").split(",") if x.strip()),
            reasoning=env("REASONING", "medium"), engine_version=env('ENGINE_VERSION','specialist-v2'),
            review_tool_calls=int(env('REVIEW_TOOL_CALLS','24')), timeout=int(env("CALL_TIMEOUT", "600")),
            max_output=int(env("MAX_OUTPUT_TOKENS", "32768")), search_usd=float(env("SEARCH_USD", "0.007")),
            port=int(os.getenv("PORT", env("PORT", "8000"))), hosted=env("HOSTED", "0") == "1",
            public_url=env("PUBLIC_URL", "http://localhost:8000").rstrip("/"), session_secret=env("SESSION_SECRET") or secrets.token_urlsafe(32),
            session_hours=int(env("SESSION_HOURS", "12")), max_queued=int(env("MAX_QUEUED", "2")),
            max_reviews=int(env("MAX_REVIEWS", "20")), max_user_bytes=int(env("MAX_USER_MIB", "512"))*1024*1024,
            review_wall_seconds=int(env("REVIEW_WALL_SECONDS", "7200")), review_max_calls=int(env("REVIEW_MAX_CALLS", "400")),
            gemini_input_usd=float(env("GEMINI_INPUT_USD_PER_MILLION", "-1")),
            gemini_output_usd=float(env("GEMINI_OUTPUT_USD_PER_MILLION", "-1")),
            gemini_search_usd=float(env("GEMINI_SEARCH_USD", "-1")), proxy_ips=env("PROXY_IPS", "127.0.0.1"),
            bind_host=env("BIND_HOST"),
            resend_key=env('RESEND_API_KEY'), email_from=env('EMAIL_FROM'), core_url=env('CORE_URL'),
            beta_max_components=beta_limit('BETA_MAX_COMPONENTS', '150'),
            beta_max_pins=beta_limit('BETA_MAX_PINS', '1500'),
            beta_budget_micro=beta_limit('BETA_BUDGET_MICRO_USD', '0'),
            beta_review_micro=beta_limit('BETA_REVIEW_MICRO_USD', '0'),
        )
        if env('FREE_BETA', '0') == '1':
            errors = settings.beta_configuration_errors()
            if not errors:
                return replace(settings, free_beta=True)
            logging.getLogger(__name__).warning(
                'Free beta disabled; private login remains available. Check: %s', ', '.join(errors))
        return settings
