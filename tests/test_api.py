from __future__ import annotations

import base64
import io
import json
import os
import subprocess
import sys
from dataclasses import asdict, replace
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import FastAPI
from fastapi.testclient import TestClient

from simplefin_bridge.api import create_app
from simplefin_bridge.auth import (
    AUTH_STATE_KEY,
    create_setup_token,
    revoke_all_credentials,
)
from simplefin_bridge.cli import main as cli_main
from simplefin_bridge.config import KNOWN_SOURCES, Config
from simplefin_bridge.models import (
    BalanceTransaction,
    SourceOrg,
    SourceState,
    format_local_time,
    source_state_key,
)
from simplefin_bridge.sources import SOURCE_SPECS, build_sources
from simplefin_bridge.storage import LocalFileStateStore
from simplefin_bridge.sync import sync_source

BASE_URL = "https://bridge.example"
NOW = 1_700_000_000


def _make_config(tmp_path: Path) -> Config:
    return Config(local_state_dir=tmp_path, secrets_dir=tmp_path / "secrets")


def _app(store: LocalFileStateStore, cfg: Config, *, now: int = NOW) -> FastAPI:
    return create_app(store=store, config=cfg, clock=lambda: now)


def _sync_mock(store: LocalFileStateStore, cfg: Config, *, now: int = NOW) -> None:
    for source in build_sources(cfg):
        sync_source(store, source, now=now)


def _basic_auth_header(username: str, password: str) -> dict[str, str]:
    raw = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
    return {"Authorization": f"Basic {raw}"}


def _claim_headers(client: TestClient, store: LocalFileStateStore) -> dict[str, str]:
    token = create_setup_token(store, BASE_URL)
    claim_path = urlsplit(base64.b64decode(token).decode("utf-8")).path
    parsed = urlsplit(client.post(claim_path).text)
    return _basic_auth_header(parsed.username or "", parsed.password or "")


def test_full_simplefin_claim_and_accounts_flow(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    store = LocalFileStateStore(tmp_path)
    _sync_mock(store, cfg)

    app = _app(store, cfg)
    client = TestClient(app, base_url=BASE_URL)

    assert client.get("/healthz").json() == {"status": "ok"}
    assert client.get("/simplefin/info").json() == {"versions": ["1.0"]}

    # Mint one-time Setup Token; minting a second replaces the unclaimed first
    first_token = create_setup_token(store, BASE_URL)
    first_path = urlsplit(base64.b64decode(first_token).decode("utf-8")).path
    setup_token = create_setup_token(store, BASE_URL)
    claim_path = urlsplit(base64.b64decode(setup_token).decode("utf-8")).path
    assert claim_path.startswith("/claim/")
    assert client.post(first_path).status_code == 403

    # Claim once -> 200 Access URL and pending_claim cleared in state/auth.json
    claim_resp = client.post(claim_path)
    assert claim_resp.status_code == 200
    assert claim_resp.headers["cache-control"] == "no-store"
    assert store.read_json(AUTH_STATE_KEY)["pending_claim"] is None
    access_url = claim_resp.text
    parsed = urlsplit(access_url)
    assert parsed.scheme == "https"
    assert parsed.hostname == "bridge.example"
    assert parsed.path == "/simplefin"
    assert parsed.username and parsed.password

    # Second claim of same token -> 403
    assert client.post(claim_path).status_code == 403
    # Unknown token -> 403
    assert client.post("/claim/nonexistent-token").status_code == 403

    # Missing, malformed, or wrong (valid-format) Basic Auth -> 403
    assert client.get("/simplefin/accounts").status_code == 403
    bad_headers = _basic_auth_header(parsed.username, "wrong")
    assert client.get("/simplefin/accounts", headers=bad_headers).status_code == 403
    wrong_hex_headers = _basic_auth_header(parsed.username, "0" * 48)
    assert client.get("/simplefin/accounts", headers=wrong_hex_headers).status_code == 403

    # Valid Basic Auth -> SimpleFIN v1.0 AccountSet (extra/non-int optional query params ignored)
    headers = _basic_auth_header(parsed.username, parsed.password)
    resp = client.get("/simplefin/accounts?balances-only=1&start-date=invalid", headers=headers)
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"
    payload = resp.json()
    assert payload["errors"] == []
    assert len(payload["accounts"]) == len(KNOWN_SOURCES)
    by_id = {a["id"]: a for a in payload["accounts"]}
    for sid, spec in SOURCE_SPECS.items():
        account = by_id[f"{sid}-total"]
        assert account["currency"] == "SEK"
        assert account["balance"] == f"{spec.mock_balance:.2f}"
        assert account["org"]["sfin-url"] == "https://bridge.example/simplefin"
        assert account["org"]["name"] == spec.org.name
        assert account["transactions"] == []

    # Account ID query filter
    first_id = f"{KNOWN_SOURCES[0]}-total"
    filtered = client.get(f"/simplefin/accounts?account={first_id}", headers=headers).json()
    assert [a["id"] for a in filtered["accounts"]] == [first_id]

    # Revoking credentials deletes them and immediately rejects with 403
    assert revoke_all_credentials(store) == 1
    assert store.read_json(AUTH_STATE_KEY)["credentials"] == {}
    assert client.get("/simplefin/accounts", headers=headers).status_code == 403


def test_expired_setup_token_rejected(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    store = LocalFileStateStore(tmp_path)
    client = TestClient(_app(store, cfg), base_url=BASE_URL)

    setup_token = create_setup_token(store, BASE_URL, now=1_000)
    claim_path = urlsplit(base64.b64decode(setup_token).decode("utf-8")).path
    assert client.post(claim_path).status_code == 403


def test_accounts_surfaces_circuit_breaker_error_with_cached_balance(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    store = LocalFileStateStore(tmp_path)
    _sync_mock(store, cfg)

    sid = KNOWN_SOURCES[0]
    spec = SOURCE_SPECS[sid]
    state = SourceState.from_dict(store.read_json(source_state_key(sid)))
    state.circuit_open = True
    state.last_error = "Locator.click: Timeout 30000ms exceeded. Call log: ... /run/secrets/x"
    store.write_json(source_state_key(sid), asdict(state))

    client = TestClient(_app(store, cfg), base_url=BASE_URL)
    payload = client.get("/simplefin/accounts", headers=_claim_headers(client, store)).json()
    assert payload["errors"] == [
        f"{spec.org.name}: login failed, sync paused (check credentials); "
        "last good balance from 2023-11-14 23:13 CET."
    ]
    assert any(
        a["id"] == f"{sid}-total" and a["balance"] == f"{spec.mock_balance:.2f}"
        for a in payload["accounts"]
    )


def test_accounts_uses_persisted_org_name_and_supports_legacy_snapshots(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    store = LocalFileStateStore(tmp_path)
    first_sid, second_sid = KNOWN_SOURCES[0], KNOWN_SOURCES[1]

    # Legacy snapshot without persisted `org` still resolves via SOURCE_SPECS fallback
    store.write_json(
        source_state_key(first_sid),
        {
            "source_id": first_sid,
            "balance": "123.45",
            "last_success_at": 1_700_000_000,
            "last_error": None,
            "circuit_open": False,
        },
    )

    # Persisted `org.name` takes precedence for both account rendering and error labels
    custom_org = SourceOrg(
        id=second_sid,
        name="Custom Display Name",
        domain="custom.example",
        url="https://custom.example",
    )
    store.write_json(
        source_state_key(second_sid),
        asdict(
            SourceState(
                source_id=second_sid,
                balance="678.90",
                last_success_at=1_700_000_000,
                last_error="upstream 503",
                circuit_open=False,
                org=custom_org,
            )
        ),
    )

    client = TestClient(_app(store, cfg), base_url=BASE_URL)
    payload = client.get("/simplefin/accounts", headers=_claim_headers(client, store)).json()
    by_id = {a["id"]: a for a in payload["accounts"]}
    assert by_id[f"{first_sid}-total"]["org"]["name"] == SOURCE_SPECS[first_sid].org.name
    assert by_id[f"{second_sid}-total"]["org"]["name"] == "Custom Display Name"
    assert payload["errors"] == [
        "Custom Display Name: temporary sync error; last good balance from 2023-11-14 23:13 CET."
    ]


def test_cli_mock_workflow(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("STATE_BACKEND", "local")
    monkeypatch.setenv("LOCAL_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("SOURCE_MODE", "mock")
    monkeypatch.setenv("ENABLED_SOURCES", ",".join(KNOWN_SOURCES))

    assert cli_main(["sync"]) == 0
    assert cli_main(["create-token", "--base-url", BASE_URL]) == 0
    token_out = capsys.readouterr().out.strip().splitlines()[-1]
    assert base64.b64decode(token_out).decode("utf-8").startswith(f"{BASE_URL}/claim/")

    assert cli_main(["status"]) == 0
    status_data = json.loads(capsys.readouterr().out)
    assert set(status_data["sources"].keys()) == set(KNOWN_SOURCES)
    assert status_data["active_credentials"] == 0

    assert cli_main(["reset-circuit", "--source", KNOWN_SOURCES[0]]) == 0
    assert cli_main(["set-baseline", "--source", KNOWN_SOURCES[0], "--balance", "500.25"]) == 0
    assert "500.25 SEK" in capsys.readouterr().out
    assert cli_main(["set-baseline", "--source", KNOWN_SOURCES[0], "--balance", "NaN"]) == 1
    assert "invalid balance" in capsys.readouterr().err
    assert cli_main(["revoke-tokens"]) == 0


def test_cli_list_sources_ignores_bad_enabled_sources(monkeypatch, capsys) -> None:
    monkeypatch.setenv("ENABLED_SOURCES", "not-a-source")
    assert cli_main(["list-sources"]) == 0
    assert capsys.readouterr().out.strip() == ",".join(KNOWN_SOURCES)


def test_cli_prompt_secret_avanza_and_coinbase(tmp_path: Path, monkeypatch, capsys) -> None:
    # Avanza valid prompt via non-tty stdin
    monkeypatch.setattr(sys, "stdin", io.StringIO("myuser\nmypass\njbsw y3dp ehpk 3pxp\n"))
    assert cli_main(["prompt-secret", "--source", "avanza"]) == 0
    avanza_payload = json.loads(capsys.readouterr().out)
    assert avanza_payload == {
        "username": "myuser",
        "password": "mypass",
        "totp_secret": "JBSWY3DPEHPK3PXP",
    }

    # Avanza invalid TOTP exits non-zero and prints nothing to stdout
    monkeypatch.setattr(sys, "stdin", io.StringIO("myuser\nmypass\nnot-base32!\n"))
    assert cli_main(["prompt-secret", "--source", "avanza"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Base32" in captured.err

    # Coinbase valid key file
    ec_key = ec.generate_private_key(ec.SECP256R1())
    pem = ec_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    key_file = tmp_path / "cdp_api_key.json"
    key_file.write_text(
        json.dumps({"name": "organizations/o/apiKeys/k", "privateKey": pem}),
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(f"{key_file}\n"))
    assert cli_main(["prompt-secret", "--source", "coinbase"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["name"] == "organizations/o/apiKeys/k"
    assert "delete the local key file" in captured.err


def test_accounts_only_serves_enabled_sources(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    store = LocalFileStateStore(tmp_path)
    _sync_mock(store, cfg)

    # Second source removed from ENABLED_SOURCES; its state object stays in storage
    first_sid, second_sid = KNOWN_SOURCES[0], KNOWN_SOURCES[1]
    only_first = replace(cfg, enabled_sources=(first_sid,))
    client = TestClient(_app(store, only_first), base_url=BASE_URL)
    payload = client.get("/simplefin/accounts", headers=_claim_headers(client, store)).json()
    assert [a["id"] for a in payload["accounts"]] == [f"{first_sid}-total"]
    assert store.read_json(source_state_key(second_sid)) is not None


def test_accounts_shows_transient_error(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    store = LocalFileStateStore(tmp_path)
    _sync_mock(store, cfg)

    sid = KNOWN_SOURCES[1]
    spec = SOURCE_SPECS[sid]
    state = SourceState.from_dict(store.read_json(source_state_key(sid)))
    state.last_error = "Upstream error (HTTP 503)"
    store.write_json(source_state_key(sid), asdict(state))

    client = TestClient(_app(store, cfg), base_url=BASE_URL)
    payload = client.get("/simplefin/accounts", headers=_claim_headers(client, store)).json()
    assert payload["errors"] == [
        f"{spec.org.name}: temporary sync error; last good balance from 2023-11-14 23:13 CET.",
    ]


def test_accounts_flags_stale_snapshot_after_threshold(tmp_path: Path) -> None:
    cfg = replace(_make_config(tmp_path), enabled_sources=(KNOWN_SOURCES[0],))
    store = LocalFileStateStore(tmp_path)
    _sync_mock(store, cfg)
    name = SOURCE_SPECS[KNOWN_SOURCES[0]].org.name

    def errors_at(now: int) -> list[str]:
        client = TestClient(_app(store, cfg, now=now), base_url=BASE_URL)
        return client.get("/simplefin/accounts", headers=_claim_headers(client, store)).json()[
            "errors"
        ]

    threshold = cfg.stale_after_hours * 3600
    assert errors_at(NOW + threshold) == []
    assert errors_at(NOW + threshold + 1) == [
        f"{name}: sync overdue, balance may be outdated; "
        "last good balance from 2023-11-14 23:13 CET."
    ]


def test_accounts_reports_source_without_successful_sync(tmp_path: Path) -> None:
    cfg = replace(_make_config(tmp_path), enabled_sources=(KNOWN_SOURCES[0],))
    store = LocalFileStateStore(tmp_path)
    # e.g. after reset-circuit on a source that never synced
    store.write_json(
        source_state_key(KNOWN_SOURCES[0]), asdict(SourceState(source_id=KNOWN_SOURCES[0]))
    )

    client = TestClient(_app(store, cfg), base_url=BASE_URL)
    payload = client.get("/simplefin/accounts", headers=_claim_headers(client, store)).json()
    assert payload == {
        "errors": [f"{SOURCE_SPECS[KNOWN_SOURCES[0]].org.name}: no successful sync yet."],
        "accounts": [],
    }


def test_accounts_reports_enabled_source_missing_state_file(tmp_path: Path) -> None:
    first_sid, second_sid = KNOWN_SOURCES[0], KNOWN_SOURCES[1]
    cfg = replace(_make_config(tmp_path), enabled_sources=(first_sid, second_sid))
    store = LocalFileStateStore(tmp_path)
    # Only the first source has synced; the second has no state file in storage yet.
    _sync_mock(store, replace(cfg, enabled_sources=(first_sid,)))

    client = TestClient(_app(store, cfg), base_url=BASE_URL)
    payload = client.get("/simplefin/accounts", headers=_claim_headers(client, store)).json()
    assert [a["id"] for a in payload["accounts"]] == [f"{first_sid}-total"]
    assert payload["errors"] == [
        f"{SOURCE_SPECS[second_sid].org.name}: no successful sync yet."
    ]


def test_config_rejects_non_positive_stale_after_hours(monkeypatch) -> None:
    monkeypatch.setenv("STALE_AFTER_HOURS", "0")
    with pytest.raises(ValueError, match="STALE_AFTER_HOURS"):
        Config.from_env()


def test_api_and_cli_import_without_sync_only_dependencies() -> None:
    # The API image only installs requirements-api.txt; importing it must not pull source deps
    # or live provider modules.
    code = (
        "import sys\n"
        "for m in ('pyotp', 'jwt', 'httpx', 'cryptography', 'playwright'):\n"
        "    sys.modules[m] = None\n"
        "import simplefin_bridge.api\n"
        "import simplefin_bridge.cli\n"
        "for forbidden in (\n"
        "    'simplefin_bridge.sync',\n"
        "    'simplefin_bridge.sources.avanza',\n"
        "    'simplefin_bridge.sources.coinbase',\n"
        "):\n"
        "    assert forbidden not in sys.modules, f'unexpected import: {forbidden}'\n"
        "from simplefin_bridge.config import Config\n"
        "from simplefin_bridge.sources import build_sources\n"
        "build_sources(Config())\n"
    )
    src = Path(__file__).resolve().parents[1] / "src"
    result = subprocess.run(
        [sys.executable, "-c", code],
        env={**os.environ, "PYTHONPATH": str(src)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_build_sources_rejects_headed_for_unsupported_source(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HEADED", "1")
    cfg = Config(
        local_state_dir=tmp_path,
        secrets_dir=tmp_path / "secrets",
        source_mode="live",
        enabled_sources=("coinbase",),
    )
    with pytest.raises(ValueError, match="does not support headed mode"):
        build_sources(cfg)


def test_create_token_refuses_inside_cloud_run_job(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("STATE_BACKEND", "local")
    monkeypatch.setenv("LOCAL_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("CLOUD_RUN_JOB", "simplefin-bridge-sync")

    assert cli_main(["create-token", "--base-url", BASE_URL]) == 1
    assert "disabled in Cloud Run" in capsys.readouterr().err
    assert LocalFileStateStore(tmp_path).read_json(AUTH_STATE_KEY) is None


def test_reset_circuit_cli_rejects_unknown_source(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("STATE_BACKEND", "local")
    monkeypatch.setenv("LOCAL_STATE_DIR", str(tmp_path))

    with pytest.raises(SystemExit):
        cli_main(["reset-circuit", "--source", "unknown"])
    assert LocalFileStateStore(tmp_path).read_json(source_state_key("unknown")) is None


def test_format_local_time_uses_stockholm_dst() -> None:
    assert format_local_time(1_700_000_000) == "2023-11-14 23:13 CET"
    assert format_local_time(1_719_828_000) == "2024-07-01 12:00 CEST"


def test_config_rejects_unknown_sources(monkeypatch) -> None:
    assert set(SOURCE_SPECS) == set(KNOWN_SOURCES)

    monkeypatch.setenv("ENABLED_SOURCES", " avanza , coinbase ")
    assert Config.from_env().enabled_sources == ("avanza", "coinbase")

    monkeypatch.setenv("ENABLED_SOURCES", "avanza,../bad")
    with pytest.raises(ValueError, match="Unknown source"):
        Config.from_env()


def test_accounts_returns_and_filters_balance_delta_transactions(tmp_path: Path) -> None:
    sid = KNOWN_SOURCES[0]
    cfg = replace(_make_config(tmp_path), enabled_sources=(sid,))
    store = LocalFileStateStore(tmp_path)
    txs = [
        BalanceTransaction(
            id=f"{sid}-adj-1000",
            posted=NOW - 200,
            amount="100.00",
            description="Balance Adjustment",
            payee="Balance Adjustment",
            memo="Balance 900.00 -> 1000.00 SEK",
        ),
        BalanceTransaction(
            id=f"{sid}-adj-2000",
            posted=NOW - 100,
            amount="-25.50",
            description="Balance Adjustment",
            payee="Balance Adjustment",
            memo="Balance 1000.00 -> 974.50 SEK",
        ),
    ]
    store.write_json(
        source_state_key(sid),
        asdict(
            SourceState(
                source_id=sid,
                balance="974.50",
                last_success_at=NOW,
                org=SOURCE_SPECS[sid].org,
                transactions=txs,
            )
        ),
    )

    client = TestClient(_app(store, cfg), base_url=BASE_URL)
    headers = _claim_headers(client, store)

    # Full response includes both transactions in SimpleFIN v1.0 format
    all_txs = client.get("/simplefin/accounts", headers=headers).json()["accounts"][0][
        "transactions"
    ]
    assert all_txs == [
        {
            "id": f"{sid}-adj-1000",
            "posted": NOW - 200,
            "amount": "100.00",
            "description": "Balance Adjustment",
            "payee": "Balance Adjustment",
            "transacted_at": NOW - 200,
            "memo": "Balance 900.00 -> 1000.00 SEK",
        },
        {
            "id": f"{sid}-adj-2000",
            "posted": NOW - 100,
            "amount": "-25.50",
            "description": "Balance Adjustment",
            "payee": "Balance Adjustment",
            "transacted_at": NOW - 100,
            "memo": "Balance 1000.00 -> 974.50 SEK",
        },
    ]

    # start-date is inclusive, end-date is exclusive
    filtered = client.get(
        f"/simplefin/accounts?start-date={NOW - 200}&end-date={NOW - 100}", headers=headers
    ).json()["accounts"][0]["transactions"]
    assert [t["id"] for t in filtered] == [f"{sid}-adj-1000"]

    # balances-only suppresses transactions
    bal_only = client.get("/simplefin/accounts?balances-only=1", headers=headers).json()[
        "accounts"
    ][0]["transactions"]
    assert bal_only == []
