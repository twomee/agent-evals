"""Configuration read from environment variables. Missing settings fail loudly, never default."""

import os


class MissingSettingError(RuntimeError):
    """A required environment variable is not set."""


def require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise MissingSettingError(f"{name} environment variable is not set")
    return value
