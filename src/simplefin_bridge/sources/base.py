from __future__ import annotations

import getpass
import json
import sys
from abc import ABC, abstractmethod
from decimal import Decimal
from pathlib import Path
from typing import Any

from simplefin_bridge.models import SourceOrg


class SourceError(Exception):
    """Source sync failure (treated as transient by the circuit breaker)."""


class SourceAuthError(SourceError):
    """Authentication or credential error; opens the circuit breaker immediately."""


class Source(ABC):
    source_id: str
    org: SourceOrg | None = None

    @abstractmethod
    def fetch_total(self) -> Decimal:
        """Fetch the current total balance in SEK from the upstream source."""


def load_json_secret(path: Path, required_keys: tuple[str, ...] = ()) -> dict[str, Any]:
    """Read and validate a mounted Secret Manager JSON file without exposing secret values."""
    if not path.is_file():
        raise SourceAuthError(f"Secret file not found at {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SourceAuthError(f"Failed to read valid JSON secret from {path}: {exc}") from exc

    if not isinstance(data, dict):
        raise SourceAuthError(f"Secret file {path} must contain a JSON object")

    missing = [key for key in required_keys if not data.get(key)]
    if missing:
        raise SourceAuthError(f"Secret file {path} is missing required keys: {', '.join(missing)}")
    return data


def prompt_text(prompt: str) -> str:
    """Prompt on stderr and read one line from stdin (keeps stdout clean for piped JSON)."""
    sys.stderr.write(prompt)
    sys.stderr.flush()
    return sys.stdin.readline().rstrip("\r\n")


def prompt_secret_text(prompt: str) -> str:
    """Prompt on stderr with masked input (falls back to stdin when non-interactive)."""
    if sys.stdin.isatty():
        return getpass.getpass(prompt, stream=sys.stderr)
    return prompt_text(prompt)
