from __future__ import annotations

import io
import json
import logging
import sys
import time
from decimal import Decimal
from pathlib import Path

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519

from simplefin_bridge.sources.base import SourceAuthError, SourceError
from simplefin_bridge.sources.coinbase import (
    MAX_ACCOUNT_PAGES,
    CoinbaseSource,
    build_cdp_jwt,
    compute_fiat_total,
    load_ec_private_key,
    prompt_secret,
)


def _make_ec_keypair() -> tuple[str, object]:
    private_key = ec.generate_private_key(ec.SECP256R1())
    pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    return pem, private_key.public_key()


def _write_cdp_key(secret_file: Path, private_key_pem: str) -> None:
    secret_file.write_text(
        json.dumps({"name": "organizations/o/apiKeys/k", "privateKey": private_key_pem}),
        encoding="utf-8",
    )


def test_build_cdp_jwt_strips_query_params_and_signs_es256() -> None:
    pem, public_key = _make_ec_keypair()
    api_key = "organizations/test-org/apiKeys/test-key"
    url = "https://api.coinbase.com/v2/accounts?starting_after=cursor123&limit=25"

    before = int(time.time())
    token = build_cdp_jwt(api_key, load_ec_private_key(pem), "GET", url)
    after = int(time.time())
    header = jwt.get_unverified_header(token)
    claims = jwt.decode(token, public_key, algorithms=["ES256"])

    assert header["kid"] == api_key
    assert "nonce" in header
    assert claims["sub"] == api_key
    assert claims["iss"] == "cdp"
    assert before - 5 <= claims["nbf"] <= after - 5
    assert claims["uri"] == "GET api.coinbase.com/v2/accounts"


def test_compute_fiat_total_precision() -> None:
    accounts = [
        {"name": "BTC Wallet", "balance": {"amount": "0.5", "currency": "BTC"}},
        {"name": "ETH Wallet", "balance": {"amount": "2.0", "currency": "ETH"}},
        {"name": "Empty", "balance": {"amount": "0", "currency": "SOL"}},
    ]
    # Rates are 1 SEK = X asset (matches Coinbase /v2/exchange-rates?currency=SEK)
    rates = {"BTC": "0.000001", "ETH": "0.00005"}
    total, skipped = compute_fiat_total(accounts, rates)
    # 0.5 / 0.000001 = 500000, 2.0 / 0.00005 = 40000 -> 540000
    assert total == Decimal("540000")
    assert skipped == []


def test_compute_fiat_total_skips_assets_without_rate() -> None:
    accounts = [
        {"balance": {"amount": "0.5", "currency": "BTC"}},
        {"balance": {"amount": "1000", "currency": "DELISTED"}},
        {"balance": {"amount": "5", "currency": "ZERO"}},
        {"balance": {"amount": "2", "currency": "NANRATE"}},
        {"balance": {"amount": "3", "currency": "BADRATE"}},
    ]
    rates = {"BTC": "0.000001", "ZERO": "0", "NANRATE": "NaN", "BADRATE": "not-a-number"}
    total, skipped = compute_fiat_total(accounts, rates)
    assert total == Decimal("500000")
    assert skipped == ["BADRATE", "DELISTED", "NANRATE", "ZERO"]


def test_coinbase_rejects_non_ecdsa_key(tmp_path: Path) -> None:
    ed_pem = (
        ed25519.Ed25519PrivateKey.generate()
        .private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        .decode("utf-8")
    )
    secret_file = tmp_path / "credentials.json"
    _write_cdp_key(secret_file, ed_pem)

    calls: list[httpx.Request] = []
    client = httpx.Client(
        transport=httpx.MockTransport(lambda r: calls.append(r) or httpx.Response(200))
    )
    source = CoinbaseSource(secret_file=secret_file, http_client=client)
    with pytest.raises(SourceAuthError, match="ECDSA"):
        source.fetch_total()
    assert calls == []  # fails before any network call

    # CDP's raw base64 Ed25519 secret (not PEM) gets the same hint
    _write_cdp_key(secret_file, "bm90LWEtcGVtLWtleQ==")
    with pytest.raises(SourceAuthError, match="ECDSA"):
        source.fetch_total()

    # Non-P-256 EC key (SECP384R1) is rejected as SourceAuthError
    p384_pem = (
        ec.generate_private_key(ec.SECP384R1())
        .private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        .decode("utf-8")
    )
    _write_cdp_key(secret_file, p384_pem)
    with pytest.raises(SourceAuthError, match="P-256"):
        source.fetch_total()

    # Missing CDP fields are an auth (credential) error
    secret_file.write_text(json.dumps({"api_key": "k", "private_key": "x"}), encoding="utf-8")
    with pytest.raises(SourceAuthError, match="name, privateKey"):
        source.fetch_total()


def test_coinbase_source_paginates_and_logs_skipped_assets(tmp_path: Path, caplog) -> None:
    pem, public_key = _make_ec_keypair()
    secret_file = tmp_path / "credentials.json"
    _write_cdp_key(secret_file, pem)

    seen_nonces: set[str] = set()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/accounts":
            auth = request.headers["Authorization"]
            assert auth.startswith("Bearer ")
            token = auth.split(" ", 1)[1]
            header = jwt.get_unverified_header(token)
            claims = jwt.decode(token, public_key, algorithms=["ES256"])
            assert claims["uri"] == "GET api.coinbase.com/v2/accounts"
            seen_nonces.add(header["nonce"])

            if request.url.params.get("starting_after") == "page2":
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {"name": "ETH", "balance": {"amount": "1.0", "currency": "ETH"}},
                            {"name": "Dust", "balance": {"amount": "5.0", "currency": "DUST"}},
                        ],
                        "pagination": {"next_uri": None},
                    },
                )
            return httpx.Response(
                200,
                json={
                    "data": [{"name": "BTC", "balance": {"amount": "0.1", "currency": "BTC"}}],
                    "pagination": {"next_uri": "/v2/accounts?starting_after=page2"},
                },
            )

        if request.url.path == "/v2/exchange-rates":
            assert request.url.params.get("currency") == "SEK"
            return httpx.Response(
                200,
                json={"data": {"rates": {"BTC": "0.000001", "ETH": "0.00005"}}},
            )

        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    source = CoinbaseSource(secret_file=secret_file, http_client=client)
    with caplog.at_level(logging.WARNING, logger="simplefin-bridge.coinbase"):
        total = source.fetch_total()

    # Two pages should each have received a fresh JWT nonce
    assert len(seen_nonces) == 2
    assert total == Decimal("120000")
    assert "DUST" in caplog.text


@pytest.mark.parametrize(
    ("status_code", "expected_exc"),
    [
        (401, SourceAuthError),
        (403, SourceAuthError),
        (429, SourceError),
        (503, SourceError),
    ],
)
def test_coinbase_error_classification(
    tmp_path: Path, status_code: int, expected_exc: type[Exception]
) -> None:
    pem, _ = _make_ec_keypair()
    secret_file = tmp_path / "credentials.json"
    _write_cdp_key(secret_file, pem)

    client = httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(status_code)))
    source = CoinbaseSource(secret_file=secret_file, http_client=client)
    with pytest.raises(expected_exc):
        source.fetch_total()


def test_coinbase_rejects_bad_next_uri_page_cap_and_invalid_json(tmp_path: Path) -> None:
    pem, _ = _make_ec_keypair()
    secret_file = tmp_path / "credentials.json"
    _write_cdp_key(secret_file, pem)

    # Malicious / malformed next_uri without /v2/accounts prefix
    bad_uri_client = httpx.Client(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                json={"data": [], "pagination": {"next_uri": "@evil.example/v2/accounts"}},
            )
        )
    )
    with pytest.raises(SourceError, match="next_uri"):
        CoinbaseSource(secret_file=secret_file, http_client=bad_uri_client).fetch_total()

    # Infinite pagination loop capped at MAX_ACCOUNT_PAGES
    calls = 0

    def loop_handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            json={"data": [], "pagination": {"next_uri": "/v2/accounts?starting_after=loop"}},
        )

    loop_client = httpx.Client(transport=httpx.MockTransport(loop_handler))
    with pytest.raises(SourceError, match="pagination exceeded"):
        CoinbaseSource(secret_file=secret_file, http_client=loop_client).fetch_total()
    assert calls == MAX_ACCOUNT_PAGES

    # Invalid JSON body maps to SourceError
    bad_json_client = httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, text="<html>error</html>"))
    )
    with pytest.raises(SourceError, match="invalid JSON"):
        CoinbaseSource(secret_file=secret_file, http_client=bad_json_client).fetch_total()


def test_coinbase_prompt_secret_file_and_paste_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pem, _ = _make_ec_keypair()

    # File path mode
    key_file = tmp_path / "cdp_api_key.json"
    _write_cdp_key(key_file, pem)
    monkeypatch.setattr(sys, "stdin", io.StringIO(f"{key_file}\n"))
    assert prompt_secret() == {"name": "organizations/o/apiKeys/k", "privateKey": pem}

    # Direct multi-line PEM paste mode
    api_name = "organizations/org1/apiKeys/key1"
    monkeypatch.setattr(sys, "stdin", io.StringIO(f"\n{api_name}\n{pem}"))
    assert prompt_secret() == {"name": api_name, "privateKey": pem}

    # Single-line \n-escaped PEM paste mode (e.g. copied from JSON)
    escaped_pem = pem.replace("\n", "\\n")
    monkeypatch.setattr(sys, "stdin", io.StringIO(f"\n{api_name}\n\"{escaped_pem}\"\n"))
    assert prompt_secret() == {"name": api_name, "privateKey": pem}

    # Rejects missing API key name
    monkeypatch.setattr(sys, "stdin", io.StringIO("\n\n"))
    with pytest.raises(SourceError, match="API key name"):
        prompt_secret()

    # Rejects invalid non-PEM key (e.g. Ed25519 base64) without hanging
    monkeypatch.setattr(sys, "stdin", io.StringIO(f"\n{api_name}\nbm90LWEtcGVtLWtleQ==\n\n"))
    with pytest.raises(SourceAuthError, match="ECDSA"):
        prompt_secret()
