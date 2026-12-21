from __future__ import annotations

import contextlib
import logging
import secrets
import sys
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from simplefin_bridge.models import CURRENCY, format_sek
from simplefin_bridge.sources.base import (
    Source,
    SourceAuthError,
    SourceError,
    load_json_secret,
    prompt_text,
)
from simplefin_bridge.sources.registry import SOURCE_SPECS

log = logging.getLogger("simplefin-bridge.coinbase")

API_BASE_URL = "https://api.coinbase.com"
MAX_ACCOUNT_PAGES = 20

_KEY_TYPE_HINT = (
    "create the CDP API key with signature algorithm ECDSA (not the default Ed25519)"
)


def load_ec_private_key(private_key_pem: str) -> ec.EllipticCurvePrivateKey:
    """Load the CDP PEM private key and require ECDSA, which /v2 endpoints need for ES256."""
    try:
        private_key = serialization.load_pem_private_key(
            private_key_pem.encode("utf-8"),
            password=None,
        )
    except (ValueError, TypeError) as exc:
        raise SourceAuthError(f"Invalid Coinbase private key; {_KEY_TYPE_HINT}") from exc
    if not isinstance(private_key, ec.EllipticCurvePrivateKey) or not isinstance(
        private_key.curve, ec.SECP256R1
    ):
        raise SourceAuthError(f"Coinbase key is not ECDSA P-256; {_KEY_TYPE_HINT}")
    return private_key


def build_cdp_jwt(
    api_key: str,
    private_key: ec.EllipticCurvePrivateKey,
    method: str,
    url: str,
) -> str:
    """Build an ES256 Coinbase CDP JWT bound to 'METHOD host/path' (without query params)."""
    parsed = urlsplit(url)
    uri_claim = f"{method.upper()} {parsed.netloc}{parsed.path}"
    now = int(time.time())
    payload = {
        "sub": api_key,
        "iss": "cdp",
        "nbf": now - 5,
        "exp": now + 120,
        "uri": uri_claim,
    }
    return jwt.encode(
        payload,
        private_key,
        algorithm="ES256",
        headers={"kid": api_key, "nonce": secrets.token_hex(16)},
    )


def compute_fiat_total(
    accounts: list[dict[str, Any]], rates: dict[str, str]
) -> tuple[Decimal, list[str]]:
    """Convert positive asset balances to SEK.

    Coinbase /v2/exchange-rates?currency=SEK returns ``1 SEK = X asset``, so each asset's SEK
    value is ``amount / rate``. Returns the total and the sorted asset codes skipped for lacking
    a usable rate (missing or zero, e.g. delisted tokens), so one odd asset cannot fail the sync.
    """
    total = Decimal("0")
    skipped: set[str] = set()
    for account in accounts:
        balance_obj = account["balance"]
        amount = Decimal(str(balance_obj["amount"]))
        if amount <= 0:
            continue
        currency = str(balance_obj["currency"])

        try:
            rate = Decimal(str(rates.get(currency, "")))
            usable = rate.is_finite() and rate > 0
        except InvalidOperation:
            usable = False
        if not usable:
            skipped.add(currency)
            continue

        total += amount / rate

    return total, sorted(skipped)


def _get_json(
    client: httpx.Client,
    url: str,
    *,
    label: str,
    headers: dict[str, str] | None = None,
    params: dict[str, str] | None = None,
    auth_errors: bool = False,
) -> dict[str, Any]:
    try:
        response = client.get(url, headers=headers, params=params)
    except httpx.HTTPError as exc:
        raise SourceError(f"Coinbase {label} network error: {exc}") from exc

    if auth_errors and response.status_code in (401, 403):
        raise SourceAuthError(f"Coinbase authentication failed (HTTP {response.status_code})")
    if response.status_code >= 400:
        raise SourceError(f"Coinbase {label} failed (HTTP {response.status_code})")

    try:
        return response.json()
    except ValueError as exc:
        raise SourceError(f"Coinbase {label} returned invalid JSON") from exc


class CoinbaseSource(Source):
    source_id = "coinbase"
    org = SOURCE_SPECS["coinbase"].org

    def __init__(self, secret_file: Path, *, http_client: httpx.Client | None = None) -> None:
        self._secret_file = secret_file
        self._http_client = http_client

    def _load_credentials(self) -> tuple[str, ec.EllipticCurvePrivateKey]:
        # The CDP key download (cdp_api_key.json), uploaded verbatim by set-secrets.sh.
        data = load_json_secret(self._secret_file, ("name", "privateKey"))
        return str(data["name"]), load_ec_private_key(str(data["privateKey"]))

    def _fetch_paginated_accounts(
        self,
        client: httpx.Client,
        api_key: str,
        private_key: ec.EllipticCurvePrivateKey,
    ) -> list[dict[str, Any]]:
        all_accounts: list[dict[str, Any]] = []
        next_url: str | None = f"{API_BASE_URL}/v2/accounts?limit=100"
        pages = 0

        while next_url:
            pages += 1
            if pages > MAX_ACCOUNT_PAGES:
                raise SourceError(f"Coinbase pagination exceeded {MAX_ACCOUNT_PAGES} pages")
            token = build_cdp_jwt(api_key, private_key, "GET", next_url)
            body = _get_json(
                client,
                next_url,
                label="accounts",
                headers={"Authorization": f"Bearer {token}"},
                auth_errors=True,
            )
            all_accounts.extend(body["data"])
            next_uri = (body.get("pagination") or {}).get("next_uri")
            if next_uri:
                # Guard against a malformed next_uri (e.g. '@evil.example/...') redirecting the
                # Bearer JWT to another host.
                if not isinstance(next_uri, str) or not next_uri.startswith("/v2/accounts"):
                    raise SourceError("Coinbase returned unexpected pagination next_uri")
                next_url = f"{API_BASE_URL}{next_uri}"
            else:
                next_url = None

        return all_accounts

    def _fetch_exchange_rates(self, client: httpx.Client) -> dict[str, str]:
        body = _get_json(
            client,
            f"{API_BASE_URL}/v2/exchange-rates",
            label="exchange-rate",
            params={"currency": CURRENCY},
        )
        return body["data"]["rates"]

    def fetch_total(self) -> Decimal:
        api_key, private_key = self._load_credentials()
        client_cm = (
            contextlib.nullcontext(self._http_client)
            if self._http_client is not None
            else httpx.Client(timeout=15.0)
        )
        with client_cm as client:
            accounts = self._fetch_paginated_accounts(client, api_key, private_key)
            rates = self._fetch_exchange_rates(client)

        total, skipped = compute_fiat_total(accounts, rates)
        if skipped:
            log.warning(
                "Excluded Coinbase assets without a %s rate: %s", CURRENCY, ", ".join(skipped)
            )
        log.info("Fetched Coinbase total balance (%s %s)", format_sek(total), CURRENCY)
        return total


def build_source(secret_file: Path, *, headed: bool = False) -> Source:
    del headed
    return CoinbaseSource(secret_file=secret_file)


def _read_pem_secret(prompt: str) -> str:
    """Read a multi-line or \\n-escaped PEM private key from stdin (echo disabled on a TTY)."""
    sys.stderr.write(prompt)
    sys.stderr.flush()

    lines: list[str] = []
    termios_mod = None
    fd = -1
    old_attrs = None
    if sys.stdin.isatty():
        try:
            import termios

            fd = sys.stdin.fileno()
            old_attrs = termios.tcgetattr(fd)
            new_attrs = termios.tcgetattr(fd)
            new_attrs[3] &= ~termios.ECHO
            termios.tcsetattr(fd, termios.TCSADRAIN, new_attrs)
            termios_mod = termios
        except Exception:
            old_attrs = None

    try:
        while True:
            raw_line = sys.stdin.readline()
            if not raw_line:
                break
            line = raw_line.rstrip("\r\n")
            if not line:
                if lines:
                    break
                continue
            lines.append(line)
            if "-----END " in line and "-----" in line.split("-----END ", 1)[1]:
                break
    finally:
        if termios_mod is not None and old_attrs is not None:
            termios_mod.tcsetattr(fd, termios_mod.TCSADRAIN, old_attrs)
            sys.stderr.write("\n")
            sys.stderr.flush()

    raw = "\n".join(lines).strip()
    if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
        raw = raw[1:-1]
    if "\\n" in raw:
        raw = raw.replace("\\n", "\n")
    if raw and not raw.endswith("\n"):
        raw += "\n"
    return raw


def prompt_secret() -> dict[str, Any]:
    """Interactively prompt for and validate a Coinbase CDP ECDSA key (JSON file or pasted text)."""
    raw_path = prompt_text(
        "Path to Coinbase cdp_api_key.json (leave blank to enter key name and PEM): "
    ).strip()
    if raw_path:
        expanded = Path(raw_path).expanduser()
        data = load_json_secret(expanded, ("name", "privateKey"))
        load_ec_private_key(str(data["privateKey"]))
        print(
            f'Remember to delete the local key file after upload: rm "{expanded}"',
            file=sys.stderr,
        )
        return data

    api_key_name = prompt_text("Coinbase API key name (organizations/.../apiKeys/...): ").strip()
    if not api_key_name:
        raise SourceError("Coinbase API key name is required.")
    private_key_pem = _read_pem_secret(
        "Paste Coinbase EC private key PEM (input hidden; press Enter after END line):\n"
    )
    if not private_key_pem:
        raise SourceError("Coinbase private key is required.")
    load_ec_private_key(private_key_pem)
    return {"name": api_key_name, "privateKey": private_key_pem}
