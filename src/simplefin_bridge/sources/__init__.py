from __future__ import annotations

import importlib
import os
from typing import TYPE_CHECKING, Any

from simplefin_bridge.sources.base import Source
from simplefin_bridge.sources.mock import MockSource
from simplefin_bridge.sources.registry import KNOWN_SOURCES, SOURCE_SPECS, SourceSpec

if TYPE_CHECKING:
    from simplefin_bridge.config import Config

__all__ = [
    "KNOWN_SOURCES",
    "SOURCE_SPECS",
    "SourceSpec",
    "build_sources",
    "prompt_source_secret",
]


def _load_live_source(spec: SourceSpec, config: Config, *, headed: bool) -> Source:
    if headed and not spec.supports_headed:
        raise ValueError(f"Source {spec.id!r} does not support headed mode")
    # Live source modules are imported lazily so mock mode, the API, and tests don't require
    # sync-only dependencies (Playwright, PyJWT, httpx, cryptography).
    module = importlib.import_module(spec.module)
    return module.build_source(config.secret_file(spec.id), headed=headed)


def build_sources(config: Config, *, only_source: str | None = None) -> list[Source]:
    # Config already restricts enabled_sources to KNOWN_SOURCES.
    if only_source is not None:
        if only_source not in config.enabled_sources:
            raise ValueError(f"Source {only_source!r} is not enabled")
        source_ids: tuple[str, ...] = (only_source,)
    else:
        source_ids = config.enabled_sources

    if config.source_mode == "mock":
        return [MockSource(sid) for sid in source_ids]
    if config.source_mode == "live":
        headed = os.getenv("HEADED") == "1"
        return [_load_live_source(SOURCE_SPECS[sid], config, headed=headed) for sid in source_ids]
    raise ValueError(f"Unsupported SOURCE_MODE: {config.source_mode!r}")


def prompt_source_secret(source_id: str) -> dict[str, Any]:
    """Run a provider's interactive credential prompt and validator."""
    spec = SOURCE_SPECS.get(source_id)
    if spec is None:
        raise ValueError(f"Unknown source: {source_id!r} (known: {', '.join(KNOWN_SOURCES)})")
    module = importlib.import_module(spec.module)
    return module.prompt_secret()
