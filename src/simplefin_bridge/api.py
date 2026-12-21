from __future__ import annotations

import base64
import binascii
import time
from collections.abc import Callable
from typing import Annotated, Any

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import PlainTextResponse

from simplefin_bridge.auth import claim_setup_token, verify_basic_auth
from simplefin_bridge.config import Config
from simplefin_bridge.models import SourceOrg, SourceState, format_local_time
from simplefin_bridge.sources.registry import SOURCE_SPECS
from simplefin_bridge.storage import StateStore, build_store, read_source_state


def _client_errors(
    state: SourceState,
    fallback_org: SourceOrg | None,
    *,
    now: int,
    stale_after_seconds: int,
) -> list[str]:
    """Short, fixed client-facing messages; raw error text stays in GCS state and job logs."""
    name = state.display_name(fallback_org)
    last_good = (
        f"last good balance from {format_local_time(state.last_success_at)}"
        if state.last_success_at is not None
        else "no successful sync yet"
    )
    if state.circuit_open:
        return [f"{name}: login failed, sync paused (check credentials); {last_good}."]
    if state.last_error:
        return [f"{name}: temporary sync error; {last_good}."]
    if state.last_success_at is None:
        return [f"{name}: no successful sync yet."]
    # Catches jobs that die before writing state (startup failure, timeout kill, OOM).
    if now - state.last_success_at > stale_after_seconds:
        return [f"{name}: sync overdue, balance may be outdated; {last_good}."]
    return []


def _parse_optional_int(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _parse_basic_auth(auth_header: str | None) -> tuple[str, str] | None:
    if not auth_header:
        return None
    parts = auth_header.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "basic":
        return None
    try:
        decoded = base64.b64decode(parts[1].strip()).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return None
    if ":" not in decoded:
        return None
    username, password = decoded.split(":", 1)
    return username, password


def create_app(
    store: StateStore | None = None,
    config: Config | None = None,
    *,
    clock: Callable[[], float] = time.time,
) -> FastAPI:
    cfg = config or Config.from_env()
    state_store = store or build_store(cfg)
    stale_after_seconds = cfg.stale_after_hours * 3600

    # Disable OpenAPI/Swagger endpoints to minimize attack surface on the public Cloud Run service.
    app = FastAPI(
        title="simplefin-bridge",
        version="0.1.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/simplefin/info")
    def simplefin_info() -> dict[str, list[str]]:
        return {"versions": ["1.0"]}

    @app.post("/claim/{token}")
    def claim_token(token: str, request: Request) -> PlainTextResponse:
        base_url = str(request.base_url).rstrip("/")
        access_url = claim_setup_token(state_store, token, base_url)
        # SimpleFIN v1.0 specifies HTTP 403 (not 401) for invalid/expired/claimed tokens.
        if access_url is None:
            raise HTTPException(status_code=403, detail="Invalid, expired, or claimed setup token")
        return PlainTextResponse(
            content=access_url,
            status_code=200,
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/simplefin/accounts")
    def simplefin_accounts(
        request: Request,
        response: Response,
        account: Annotated[list[str] | None, Query()] = None,
        start_date: Annotated[str | None, Query(alias="start-date")] = None,
        end_date: Annotated[str | None, Query(alias="end-date")] = None,
        balances_only: Annotated[str | None, Query(alias="balances-only")] = None,
    ) -> dict[str, Any]:
        # SimpleFIN v1.0 specifies HTTP 403 (not 401) for invalid or revoked Basic Auth credentials.
        parsed = _parse_basic_auth(request.headers.get("authorization"))
        if parsed is None or not verify_basic_auth(state_store, parsed[0], parsed[1]):
            raise HTTPException(status_code=403, detail="Invalid or revoked credentials")

        response.headers["Cache-Control"] = "no-store"
        sfin_url = f"{str(request.base_url).rstrip('/')}/simplefin"
        requested_ids = set(account) if account else None
        parsed_start = _parse_optional_int(start_date)
        parsed_end = _parse_optional_int(end_date)
        is_balances_only = (balances_only or "").strip().lower() in {"1", "true", "yes"}

        errors: list[str] = []
        accounts_payload: list[dict[str, Any]] = []

        # Only enabled sources are served; state of removed sources stays in storage untouched.
        states_by_id = {
            source_id: read_source_state(state_store, source_id)
            for source_id in cfg.enabled_sources
        }
        if not any(states_by_id.values()):
            errors.append("No source balance snapshots available yet; run initial sync.")
        else:
            now = int(clock())
            for source_id, loaded in states_by_id.items():
                source_state = loaded or SourceState(source_id=source_id)
                spec = SOURCE_SPECS.get(source_state.source_id)
                fallback_org = spec.org if spec is not None else None
                errors.extend(
                    _client_errors(
                        source_state,
                        fallback_org,
                        now=now,
                        stale_after_seconds=stale_after_seconds,
                    )
                )
                account_obj = source_state.to_simplefin_account(
                    sfin_url,
                    fallback_org=fallback_org,
                    start_date=parsed_start,
                    end_date=parsed_end,
                    balances_only=is_balances_only,
                )
                if account_obj is None:
                    continue
                if requested_ids is not None and account_obj["id"] not in requested_ids:
                    continue
                accounts_payload.append(account_obj)

        return {"errors": errors, "accounts": accounts_payload}

    return app
