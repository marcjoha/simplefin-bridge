from __future__ import annotations

import logging
import time
from dataclasses import asdict

from simplefin_bridge.models import SourceState, format_sek, source_state_key
from simplefin_bridge.sources.base import Source, SourceAuthError, SourceError
from simplefin_bridge.storage import StateStore, read_source_state

log = logging.getLogger("simplefin-bridge.sync")


def sync_source(
    store: StateStore,
    source: Source,
    *,
    now: int | None = None,
) -> str:
    """Run a single-attempt sync guarded by the auth-only circuit breaker."""
    ts = int(time.time()) if now is None else now
    sid = source.source_id
    key = source_state_key(sid)
    state = read_source_state(store, sid) or SourceState(source_id=sid)
    if source.org is not None:
        state.org = source.org

    if state.circuit_open:
        log.warning(
            "Circuit breaker is open for %s; run reset-circuit after verifying credentials", sid
        )
        return "skipped_circuit_open"

    try:
        total_sek = source.fetch_total()
    except SourceAuthError as exc:
        # Open immediately on auth errors: retrying bad credentials risks account lockout.
        state.last_error = str(exc)
        state.circuit_open = True
        store.write_json(key, asdict(state))
        log.error("Circuit breaker OPENED for %s (auth error): %s", sid, exc)
        return "failed_circuit_opened"
    except Exception as exc:
        state.last_error = (
            str(exc) if isinstance(exc, SourceError) else f"Unexpected {type(exc).__name__}: {exc}"
        )
        store.write_json(key, asdict(state))
        log.error("Sync failed for %s: %s", sid, state.last_error)
        return "failed"

    state.balance = format_sek(total_sek)
    state.last_success_at = ts
    state.last_error = None
    store.write_json(key, asdict(state))

    log.info("Synced %s (%s SEK)", sid, state.balance)
    return "ok"


def reset_circuit(store: StateStore, source_id: str) -> None:
    """Clear an open circuit breaker so the next run syncs."""
    state = read_source_state(store, source_id) or SourceState(source_id=source_id)
    state.circuit_open = False
    state.last_error = None
    store.write_json(source_state_key(source_id), asdict(state))
