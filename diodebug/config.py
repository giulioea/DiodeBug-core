import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent

# Stable OpenRouter models with native PDF, tool and structured-output support.
# Catalog capability checks still run when preparing a review.
DEFAULT_OPENROUTER_MODELS = (
    "google/gemini-3.8-flash",
    "google/gemini-2.5-flash-lite",
    "google/gemini-3.5-flash-lite",
)
DEFAULT_GEMINI_MODELS = tuple(
    model.removeprefix("google/") for model in DEFAULT_OPENROUTER_MODELS
) + ("gemini-4-hydrogen",)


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
    max_review_bytes: int = 512 * 1024 * 1024
    review_wall_seconds: int = 7200
    review_max_calls: int = 400
    gemini_input_usd: float = -1
    gemini_output_usd: float = -1
    gemini_search_usd: float = -1
    brave_search_key: str = ""

    def __post_init__(self):
        if (
            self.engine_version not in ("legacy", "specialist-v2")
            or not 1 <= self.review_tool_calls <= 48
        ):
            raise ValueError("Invalid review engine or evidence tool budget.")
        if self.reasoning not in ("low", "medium", "high"):
            raise ValueError("Invalid reasoning level.")
        if not self.enabled_backends or not set(self.enabled_backends) <= {
            "openrouter",
            "gemini",
        }:
            raise ValueError("Enable only supported API backends.")
        if self.backend not in self.enabled_backends:
            raise ValueError("The default backend must be enabled.")
        if (
            not 60 <= self.review_wall_seconds <= 14400
            or not 1 <= self.review_max_calls <= 1000
        ):
            raise ValueError("Invalid review budgets.")
        if (
            not 10 <= self.timeout <= 1200
            or not 1024 <= self.max_output <= 65536
            or self.max_review_bytes < 25 * 1024 * 1024
        ):
            raise ValueError("Invalid request or storage limits.")

    def model_for(self, backend):
        if backend not in self.enabled_backends:
            raise ValueError("Provider is disabled.")
        return self.gemini_model if backend == "gemini" else self.model

    def models_for(self, backend):
        default = self.model_for(backend)
        extra = (
            self.openrouter_models
            if backend == "openrouter"
            else self.gemini_models
            if backend == "gemini"
            else ()
        )
        return tuple(dict.fromkeys(m for m in (default, *extra) if m))

    def review_settings(self, backend, model=None):
        model = model or self.model_for(backend)
        if model not in self.models_for(backend):
            raise ValueError("The selected model is not configured for this provider.")
        from .gemini_config import model_pricing

        prices = model_pricing(self, model) if backend == "gemini" else None
        return {
            "backend": backend,
            "model": model,
            "reasoning": self.reasoning,
            "timeout": self.timeout,
            "max_output": self.max_output,
            "search_usd": (prices[2] if prices else self.gemini_search_usd)
            if backend == "gemini"
            else self.search_usd,
            "review_wall_seconds": self.review_wall_seconds,
            "review_max_calls": self.review_max_calls,
            "engine_version": self.engine_version,
            "review_tool_calls": self.review_tool_calls,
        }

    @classmethod
    def load(cls):
        load_dotenv(Path.cwd() / ".env", override=False)

        def env(name, default=""):
            return os.getenv("DIODEBUG_" + name, default)

        return cls(
            data_dir=Path(env("DATA_DIR", str(ROOT / "data"))).resolve(),
            api_key=os.getenv("OPENROUTER_API_KEY", ""),
            gemini_key=os.getenv("GEMINI_API_KEY", ""),
            model=env("OPENROUTER_MODEL", "google/gemini-3.8-flash"),
            gemini_model=env("GEMINI_MODEL", "gemini-3.8-flash"),
            gemini_models=tuple(
                x.strip()
                for x in env("GEMINI_MODELS", ",".join(DEFAULT_GEMINI_MODELS)).split(
                    ","
                )
                if x.strip()
            ),
            openrouter_models=tuple(
                x.strip()
                for x in env(
                    "OPENROUTER_MODELS", ",".join(DEFAULT_OPENROUTER_MODELS)
                ).split(",")
                if x.strip()
            ),
            backend=env("BACKEND", "openrouter"),
            enabled_backends=tuple(
                x.strip()
                for x in env("ENABLED_BACKENDS", "openrouter").split(",")
                if x.strip()
            ),
            reasoning=env("REASONING", "medium"),
            engine_version=env("ENGINE_VERSION", "specialist-v2"),
            review_tool_calls=int(env("REVIEW_TOOL_CALLS", "24")),
            timeout=int(env("CALL_TIMEOUT", "600")),
            max_output=int(env("MAX_OUTPUT_TOKENS", "32768")),
            search_usd=float(env("SEARCH_USD", "0.007")),
            max_review_bytes=int(env("MAX_REVIEW_MIB", "512")) * 1024 * 1024,
            review_wall_seconds=int(env("REVIEW_WALL_SECONDS", "7200")),
            review_max_calls=int(env("REVIEW_MAX_CALLS", "400")),
            gemini_input_usd=float(env("GEMINI_INPUT_USD_PER_MILLION", "-1")),
            gemini_output_usd=float(env("GEMINI_OUTPUT_USD_PER_MILLION", "-1")),
            gemini_search_usd=float(env("GEMINI_SEARCH_USD", "-1")),
            brave_search_key=os.getenv("BRAVE_SEARCH_API_KEY", "").strip(),
        )
