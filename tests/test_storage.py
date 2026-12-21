from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from simplefin_bridge.storage import GCSStateStore, LocalFileStateStore


def test_local_store_roundtrip(tmp_path: Path) -> None:
    store = LocalFileStateStore(tmp_path)
    assert store.read_json("state/sources/demo.json") is None

    store.write_json("state/sources/demo.json", {"v": 1})
    assert store.read_json("state/sources/demo.json") == {"v": 1}

    store.write_json("state/sources/demo.json", {"v": 2})
    assert store.read_json("state/sources/demo.json") == {"v": 2}


def test_local_store_rejects_path_traversal(tmp_path: Path) -> None:
    store = LocalFileStateStore(tmp_path)
    with pytest.raises(ValueError):
        store.read_json("../outside.json")


def test_gcs_store_read_and_write() -> None:
    from google.api_core.exceptions import NotFound

    bucket = MagicMock()
    blob = MagicMock()
    blob.download_as_text.return_value = json.dumps({"ok": True})
    bucket.blob.return_value = blob

    store = GCSStateStore("my-bucket", bucket=bucket)
    assert store.read_json("state/sources/demo.json") == {"ok": True}
    bucket.blob.assert_called_with("state/sources/demo.json")

    store.write_json("state/sources/demo.json", {"ok": False})
    _, kwargs = blob.upload_from_string.call_args
    assert kwargs == {"content_type": "application/json"}

    blob.download_as_text.side_effect = NotFound("missing")
    assert store.read_json("state/sources/missing.json") is None


def test_gcs_store_skips_default_project_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    import google.cloud.storage as gcs

    mock_client = MagicMock()
    captured: list[dict[str, object]] = []

    def fake_client(**kwargs: object) -> MagicMock:
        captured.append(kwargs)
        return mock_client

    monkeypatch.setattr(gcs, "Client", fake_client)
    GCSStateStore("my-bucket")
    assert captured == [{"project": None}]
    mock_client.bucket.assert_called_once_with("my-bucket")
