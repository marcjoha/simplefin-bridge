from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time
from typing import Any
from urllib.parse import urlsplit

from simplefin_bridge.storage import StateStore

AUTH_STATE_KEY = "state/auth.json"
SETUP_TOKEN_TTL_SECONDS = 15 * 60
MAX_CREDENTIAL_LEN = 128


def _sha256(value: str) -> str:
    # Unsalted SHA-256 is safe here: tokens and passwords are 192–256 bits of random entropy
    # from secrets.*, never human-chosen passwords.
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _load_auth(store: StateStore) -> dict[str, Any]:
    data = store.read_json(AUTH_STATE_KEY)
    if data is None:
        return {"pending_claim": None, "credentials": {}}
    return {
        "pending_claim": data.get("pending_claim"),
        "credentials": dict(data.get("credentials", {})),
    }


def create_setup_token(
    store: StateStore,
    public_base_url: str,
    *,
    now: int | None = None,
) -> str:
    """Mint a single-use Base64 SimpleFIN Setup Token (replaces any unclaimed pending token)."""
    base = public_base_url.rstrip("/")
    parsed = urlsplit(base)
    if not parsed.scheme or not parsed.netloc:
        raise ValueError(f"Invalid public_base_url: {public_base_url!r}")

    ts = int(time.time()) if now is None else now
    raw_token = secrets.token_urlsafe(32)
    auth = _load_auth(store)
    auth["pending_claim"] = {
        "token_hash": _sha256(raw_token),
        "expires_at": ts + SETUP_TOKEN_TTL_SECONDS,
    }
    store.write_json(AUTH_STATE_KEY, auth)

    # SimpleFIN Setup Token is the one-time claim URL encoded as Base64.
    claim_url = f"{base}/claim/{raw_token}"
    return base64.b64encode(claim_url.encode("utf-8")).decode("ascii")


def claim_setup_token(
    store: StateStore,
    raw_token: str,
    public_base_url: str,
    *,
    now: int | None = None,
) -> str | None:
    """Claim the pending setup token once and return a SimpleFIN Access URL, or None."""
    if not (1 <= len(raw_token) <= MAX_CREDENTIAL_LEN):
        return None

    ts = int(time.time()) if now is None else now
    auth = _load_auth(store)
    pending = auth["pending_claim"]
    if not isinstance(pending, dict) or ts >= int(pending["expires_at"]):
        return None
    if not hmac.compare_digest(_sha256(raw_token), str(pending["token_hash"])):
        return None

    username = secrets.token_hex(16)
    password = secrets.token_hex(24)
    auth["pending_claim"] = None
    auth["credentials"][username] = _sha256(password)
    store.write_json(AUTH_STATE_KEY, auth)

    # SimpleFIN Access URL embeds Basic Auth credentials for polling /simplefin/accounts.
    base = urlsplit(public_base_url.rstrip("/"))
    return f"{base.scheme}://{username}:{password}@{base.netloc}{base.path}/simplefin"


def verify_basic_auth(store: StateStore, username: str, password: str) -> bool:
    """Verify HTTP Basic Auth credentials against stored SHA-256 hash."""
    if not (
        1 <= len(username) <= MAX_CREDENTIAL_LEN and 1 <= len(password) <= MAX_CREDENTIAL_LEN
    ):
        return False

    auth = _load_auth(store)
    stored_hash = auth["credentials"].get(username)
    if not isinstance(stored_hash, str):
        return False
    return hmac.compare_digest(_sha256(password), stored_hash)


def revoke_all_credentials(store: StateStore) -> int:
    """Delete all SimpleFIN access credentials. Returns number revoked."""
    auth = _load_auth(store)
    revoked_count = len(auth["credentials"])
    if revoked_count:
        auth["credentials"] = {}
        store.write_json(AUTH_STATE_KEY, auth)
    return revoked_count


def active_credential_count(store: StateStore) -> int:
    return len(_load_auth(store)["credentials"])
