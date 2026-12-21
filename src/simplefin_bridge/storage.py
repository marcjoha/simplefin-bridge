from __future__ import annotations

import json
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from simplefin_bridge.config import Config
from simplefin_bridge.models import SourceState, source_state_key


class StateStore(ABC):
    @abstractmethod
    def read_json(self, key: str) -> dict[str, Any] | None:
        """Read a JSON object, or None if missing."""

    @abstractmethod
    def write_json(self, key: str, data: dict[str, Any]) -> None:
        """Write JSON data."""


class LocalFileStateStore(StateStore):
    """Local filesystem StateStore for dev and tests."""

    def __init__(self, root_dir: Path) -> None:
        self._root = root_dir.resolve()

    def _resolve(self, key: str) -> Path:
        target = (self._root / key).resolve()
        if not target.is_relative_to(self._root):
            raise ValueError(f"Invalid storage key outside root: {key}")
        return target

    def read_json(self, key: str) -> dict[str, Any] | None:
        path = self._resolve(key)
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def write_json(self, key: str, data: dict[str, Any]) -> None:
        path = self._resolve(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")


class GCSStateStore(StateStore):
    """Google Cloud Storage StateStore."""

    def __init__(self, bucket_name: str, *, bucket: Any | None = None) -> None:
        if bucket is not None:
            self._bucket = bucket
        else:
            # Lazy import so local-backend tests and dev don't require google-cloud-storage.
            from google.cloud import storage

            # project=None skips default project lookup (named bucket access doesn't need it),
            # so local ADC calls like create-token work without GOOGLE_CLOUD_PROJECT set.
            client = storage.Client(project=None)
            self._bucket = client.bucket(bucket_name)

    def read_json(self, key: str) -> dict[str, Any] | None:
        from google.api_core.exceptions import NotFound

        blob = self._bucket.blob(key)
        try:
            raw = blob.download_as_text(encoding="utf-8")
        except NotFound:
            return None
        return json.loads(raw)

    def write_json(self, key: str, data: dict[str, Any]) -> None:
        blob = self._bucket.blob(key)
        blob.upload_from_string(json.dumps(data, indent=2), content_type="application/json")


def read_source_state(store: StateStore, source_id: str) -> SourceState | None:
    data = store.read_json(source_state_key(source_id))
    return None if data is None else SourceState.from_dict(data)


def build_store(config: Config) -> StateStore:
    if config.state_backend == "local":
        return LocalFileStateStore(config.local_state_dir)
    if config.state_backend == "gcs":
        if not config.gcs_bucket:
            raise ValueError("GCS_BUCKET must be set when STATE_BACKEND=gcs")
        return GCSStateStore(config.gcs_bucket)
    raise ValueError(f"Unsupported STATE_BACKEND: {config.state_backend!r}")
