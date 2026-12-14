"""Settings come from environment variables only.

A `.env` file is loaded *into* the environment if one is found (searching the
current directory and its parents), but it never overrides variables that are
already set. Nothing here has a default key or model name on purpose.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


class ConfigError(Exception):
    """Raised when required settings are missing or invalid."""


def load_env_file(start: Path | None = None) -> Path | None:
    """Load the nearest `.env` (cwd, then parents) without overriding real env vars."""
    explicit = os.environ.get("GEMINI_ENV_FILE")
    if explicit:
        path = Path(explicit)
        if path.is_file():
            load_dotenv(path, override=False)
            return path
        return None
    here = (start or Path.cwd()).resolve()
    for directory in (here, *here.parents):
        candidate = directory / ".env"
        if candidate.is_file():
            load_dotenv(candidate, override=False)
            return candidate
    return None


def _int_env(name: str, default: int, minimum: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}.") from exc
    if value < minimum:
        raise ConfigError(f"{name} must be >= {minimum}, got {value}.")
    return value


@dataclass(frozen=True)
class Settings:
    api_key: str
    model: str
    timeout_seconds: int = 90
    max_retries: int = 3
    max_input_chars: int = 60_000

    def __repr__(self) -> str:  # never leak the key into logs or tracebacks
        return (
            f"Settings(api_key='***', model={self.model!r}, "
            f"timeout_seconds={self.timeout_seconds}, max_retries={self.max_retries}, "
            f"max_input_chars={self.max_input_chars})"
        )

    @classmethod
    def from_env(cls) -> Settings:
        api_key = os.environ.get("GEMINI_API_KEY", "").strip()
        model = os.environ.get("GEMINI_MODEL", "").strip()
        missing = [n for n, v in (("GEMINI_API_KEY", api_key), ("GEMINI_MODEL", model)) if not v]
        if missing:
            raise ConfigError(
                "Missing environment variable(s): "
                + ", ".join(missing)
                + ". Set them in your shell or in a .env file (see .env.example)."
            )
        return cls(
            api_key=api_key,
            model=model,
            timeout_seconds=_int_env("GEMINI_TIMEOUT_SECONDS", 90, 5),
            max_retries=_int_env("GEMINI_MAX_RETRIES", 3, 0),
            max_input_chars=_int_env("GEMINI_MAX_INPUT_CHARS", 60_000, 1_000),
        )
