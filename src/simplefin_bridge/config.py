from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from simplefin_bridge.sources.registry import KNOWN_SOURCES


@dataclass(frozen=True)
class Config:
    state_backend: str = "local"
    local_state_dir: Path = Path(".local-state")
    gcs_bucket: str = ""
    source_mode: str = "mock"
    enabled_sources: tuple[str, ...] = KNOWN_SOURCES
    secrets_dir: Path = Path("/run/secrets")
    log_level: str = "INFO"
    stale_after_hours: int = 13

    def __post_init__(self) -> None:
        unknown = [s for s in self.enabled_sources if s not in KNOWN_SOURCES]
        if unknown:
            raise ValueError(
                f"Unknown source(s) in ENABLED_SOURCES: {', '.join(unknown)} "
                f"(known: {', '.join(KNOWN_SOURCES)})"
            )
        if self.stale_after_hours < 1:
            raise ValueError("STALE_AFTER_HOURS must be a positive integer")

    def secret_file(self, source_id: str) -> Path:
        return self.secrets_dir / source_id / "credentials.json"

    @classmethod
    def from_env(cls) -> Config:
        raw_sources = os.getenv("ENABLED_SOURCES", ",".join(KNOWN_SOURCES))
        return cls(
            state_backend=os.getenv("STATE_BACKEND", "local").strip().lower(),
            local_state_dir=Path(os.getenv("LOCAL_STATE_DIR", ".local-state")),
            gcs_bucket=os.getenv("GCS_BUCKET", "").strip(),
            source_mode=os.getenv("SOURCE_MODE", "mock").strip().lower(),
            enabled_sources=tuple(s.strip() for s in raw_sources.split(",") if s.strip()),
            secrets_dir=Path(os.getenv("SECRETS_DIR", "/run/secrets")),
            log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper(),
            stale_after_hours=int(os.getenv("STALE_AFTER_HOURS", "13")),
        )
