from __future__ import annotations

import logging
import time
from dataclasses import asdict
from decimal import Decimal

from simplefin_bridge.models import (
    ADJUSTMENT_PAYEE,
    TRANSACTION_RETENTION_SECONDS,
    BalanceTransaction,
    SourceState,
    format_adjustment_memo,
    format_sek,
    source_state_key,
)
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

    new_balance = format_sek(total_sek)
    prev_balance = state.balance
    if prev_balance is not None:
        prev_dec = Decimal(prev_balance)
        new_dec = Decimal(new_balance)
        delta = new_dec - prev_dec
        if delta != Decimal("0.00"):
            tx_id = f"{sid}-adj-{ts}"
            if any(t.id == tx_id for t in state.transactions):
                tx_id = f"{tx_id}-{len(state.transactions)}"
            prev_ts = state.transactions[-1].posted if state.transactions else state.last_success_at
            state.transactions.append(
                BalanceTransaction(
                    id=tx_id,
                    posted=ts,
                    amount=format_sek(delta),
                    description=ADJUSTMENT_PAYEE,
                    payee=ADJUSTMENT_PAYEE,
                    memo=format_adjustment_memo(
                        prev_dec, new_dec, prev_ts=prev_ts, now_ts=ts
                    ),
                )
            )
    cutoff = ts - TRANSACTION_RETENTION_SECONDS
    state.transactions = [t for t in state.transactions if t.posted >= cutoff]

    state.balance = new_balance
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


def set_baseline(store: StateStore, source_id: str, balance: Decimal) -> str:
    """Set the stored balance baseline so the next sync emits a delta from this amount."""
    if not balance.is_finite():
        raise ValueError("Balance must be a finite decimal number.")
    formatted = format_sek(balance)
    state = read_source_state(store, source_id) or SourceState(source_id=source_id)
    state.balance = formatted
    store.write_json(source_state_key(source_id), asdict(state))
    return formatted
