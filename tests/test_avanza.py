from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pyotp
import pytest

from simplefin_bridge.sources.avanza import (
    AvanzaSource,
    _scrub_secrets,
    generate_totp_safe,
    normalize_totp_secret,
    parse_avanza_sek,
)
from simplefin_bridge.sources.base import SourceAuthError, SourceError


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1 234 567,89\xa0krkronor", Decimal("1234567.89")),
        ("250\u202f432,50 kr", Decimal("250432.50")),
        ("0 kr", Decimal("0")),
        ("\u221212,50 kr", Decimal("-12.50")),
        ("99,50 kronor", Decimal("99.50")),
    ],
)
def test_parse_avanza_sek_valid(raw: str, expected: Decimal) -> None:
    assert parse_avanza_sek(raw) == expected


@pytest.mark.parametrize("raw", ["", "   ", "kr", "not-a-number"])
def test_parse_avanza_sek_invalid(raw: str) -> None:
    with pytest.raises(SourceError):
        parse_avanza_sek(raw)


def test_generate_totp_safe_no_sleep_when_plenty_of_time() -> None:
    secret = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
    slept: list[float] = []
    now = 1_700_000_010.0  # 20s remaining in 30s window

    code = generate_totp_safe(
        secret, min_remaining_seconds=3, clock=lambda: now, sleeper=slept.append
    )
    assert slept == []
    assert code == pyotp.TOTP(secret).at(int(now))


def test_generate_totp_safe_waits_past_boundary() -> None:
    secret = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
    current = [1_700_000_009.0]  # 1700000009 % 30 == 29 -> 1s remaining
    slept: list[float] = []

    def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        current[0] += seconds

    code = generate_totp_safe(
        secret,
        min_remaining_seconds=3,
        clock=lambda: current[0],
        sleeper=fake_sleep,
    )
    assert len(slept) == 1
    assert slept[0] == pytest.approx(1.5)
    assert code == pyotp.TOTP(secret).at(int(current[0]))


def test_avanza_secret_validation(tmp_path: Path) -> None:
    missing_source = AvanzaSource(secret_file=tmp_path / "missing.json")
    with pytest.raises(SourceAuthError, match="not found"):
        missing_source.fetch_total()

    incomplete = tmp_path / "creds.json"
    incomplete.write_text(
        json.dumps({"username": "u", "password": "secret-password"}),
        encoding="utf-8",
    )
    source = AvanzaSource(secret_file=incomplete)
    with pytest.raises(SourceAuthError) as exc_info:
        source.fetch_total()
    assert "totp_secret" in str(exc_info.value)
    assert "secret-password" not in str(exc_info.value)

    invalid_b32 = tmp_path / "bad_totp.json"
    invalid_b32.write_text(
        json.dumps({"username": "u", "password": "pw", "totp_secret": "not-base32-1890!"}),
        encoding="utf-8",
    )
    with pytest.raises(SourceAuthError, match="Base32"):
        AvanzaSource(secret_file=invalid_b32).fetch_total()


def test_normalize_totp_secret_accepts_unpadded_and_scrubs_secrets() -> None:
    unpadded = "jbsw y3dp ehpk 3pxp mnbv"  # 20 chars (4 mod 8 -> valid unpadded Base32)
    normalized = normalize_totp_secret(unpadded)
    assert normalized == "JBSWY3DPEHPK3PXPMNBV"
    code = generate_totp_safe(normalized, clock=lambda: 1_700_000_010.0)
    assert len(code) == 6 and code.isdigit()

    msg = "Call log: fill('my-user'), fill('my-pass'), fill('123456'), seed=SECRETSEED"
    scrubbed = _scrub_secrets(msg, ("my-pass", "SECRETSEED", "my-user", "123456"))
    for s in ("my-user", "my-pass", "123456", "SECRETSEED"):
        assert s not in scrubbed
    assert scrubbed.count("[REDACTED]") == 4
