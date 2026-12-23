from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from simplefin_bridge.models import (
    ADJUSTMENT_PAYEE,
    TRANSACTION_RETENTION_SECONDS,
    SourceOrg,
    SourceState,
    format_adjustment_memo,
    source_state_key,
)
from simplefin_bridge.sources.base import Source, SourceAuthError, SourceError
from simplefin_bridge.storage import LocalFileStateStore
from simplefin_bridge.sync import reset_circuit, set_baseline, sync_source


class StubSource(Source):
    def __init__(
        self,
        source_id: str,
        balance: str = "100.00",
        fail: bool = False,
        org: SourceOrg | None = None,
    ) -> None:
        self.source_id = source_id
        self.org = org or SourceOrg(
            id=source_id,
            name=f"{source_id.title()} Bank",
            domain=f"{source_id}.example",
            url=f"https://{source_id}.example",
        )
        self.balance = balance
        self.fail = fail
        self.error: Exception = SourceError("Upstream timeout")
        self.calls = 0

    def fetch_total(self) -> Decimal:
        self.calls += 1
        if self.fail:
            raise self.error
        return Decimal(self.balance)


def test_transient_errors_preserve_balance_and_do_not_open_circuit(tmp_path: Path) -> None:
    store = LocalFileStateStore(tmp_path)
    source = StubSource("demo", balance="999.00")

    assert sync_source(store, source, now=1_000) == "ok"

    # Repeated transient errors keep cached balance intact and leave circuit closed
    source.fail = True
    assert sync_source(store, source, now=20_000) == "failed"
    assert sync_source(store, source, now=40_000) == "failed"

    saved = SourceState.from_dict(store.read_json(source_state_key("demo")))
    assert saved.circuit_open is False
    assert saved.last_error == "Upstream timeout"
    assert saved.balance == "999.00"
    assert saved.last_success_at == 1_000
    assert saved.org == source.org

    # Next scheduled run recovers automatically without manual reset
    source.fail = False
    source.balance = "1050.00"
    assert sync_source(store, source, now=60_000) == "ok"
    recovered = SourceState.from_dict(store.read_json(source_state_key("demo")))
    assert recovered.last_error is None
    assert recovered.balance == "1050.00"
    assert recovered.last_success_at == 60_000


def test_auth_error_opens_circuit_immediately_until_reset(tmp_path: Path) -> None:
    store = LocalFileStateStore(tmp_path)
    source = StubSource("demo", balance="999.00")
    assert sync_source(store, source, now=1_000) == "ok"

    source.fail = True
    source.error = SourceAuthError("Invalid credentials")
    assert sync_source(store, source, now=20_000) == "failed_circuit_opened"

    # Subsequent attempts are blocked and cached balance is preserved
    assert sync_source(store, source, now=40_000) == "skipped_circuit_open"
    assert source.calls == 2

    saved = SourceState.from_dict(store.read_json(source_state_key("demo")))
    assert saved.circuit_open is True
    assert saved.balance == "999.00"

    # Reset clears circuit so the next run syncs immediately
    reset_circuit(store, "demo")
    source.fail = False
    source.balance = "1050.00"
    assert sync_source(store, source, now=40_600) == "ok"
    assert source.calls == 3

    saved_after = SourceState.from_dict(store.read_json(source_state_key("demo")))
    assert saved_after.circuit_open is False
    assert saved_after.balance == "1050.00"


def test_sync_records_balance_delta_transactions_and_prunes_old(tmp_path: Path) -> None:
    store = LocalFileStateStore(tmp_path)
    source = StubSource("demo", balance="1000.00")

    # Initial baseline sync emits no transaction
    assert sync_source(store, source, now=1_000_000) == "ok"
    state = SourceState.from_dict(store.read_json(source_state_key("demo")))
    assert state.transactions == []

    # Unchanged balance emits no transaction
    assert sync_source(store, source, now=1_086_400) == "ok"
    state = SourceState.from_dict(store.read_json(source_state_key("demo")))
    assert state.transactions == []

    # Positive delta emits transaction (1 day after previous sync -> omits multi-day span)
    source.balance = "1250.50"
    assert sync_source(store, source, now=1_172_800) == "ok"
    state = SourceState.from_dict(store.read_json(source_state_key("demo")))
    assert len(state.transactions) == 1
    tx1 = state.transactions[0]
    assert tx1.id == "demo-adj-1172800"
    assert tx1.posted == 1_172_800
    assert tx1.amount == "250.50"
    assert tx1.description == ADJUSTMENT_PAYEE
    assert tx1.payee == ADJUSTMENT_PAYEE
    assert tx1.memo == "+25,05% · Total: 1 250,50 kr"

    # Negative delta on next day omits multi-day span
    source.balance = "1200.25"
    assert sync_source(store, source, now=1_259_200) == "ok"
    state = SourceState.from_dict(store.read_json(source_state_key("demo")))
    assert [t.amount for t in state.transactions] == ["250.50", "-50.25"]
    assert state.transactions[1].memo == "-4,02% · Total: 1 200,25 kr"

    # Weekend/unchanged days in between still count toward multi-day span (3d)
    assert sync_source(store, source, now=1_259_200 + 86_400) == "ok"
    assert sync_source(store, source, now=1_259_200 + 2 * 86_400) == "ok"
    source.balance = "1212.25"
    assert sync_source(store, source, now=1_259_200 + 3 * 86_400) == "ok"
    state = SourceState.from_dict(store.read_json(source_state_key("demo")))
    assert state.transactions[-1].memo == "+1,00% (3d) · Total: 1 212,25 kr"

    # Sync after retention window prunes expired transactions
    source.balance = "1312.25"
    later = 1_172_800 + TRANSACTION_RETENTION_SECONDS + 1
    assert sync_source(store, source, now=later) == "ok"
    state = SourceState.from_dict(store.read_json(source_state_key("demo")))
    assert [t.posted for t in state.transactions] == [
        1_259_200,
        1_259_200 + 3 * 86_400,
        later,
    ]
    assert [t.amount for t in state.transactions] == ["-50.25", "12.00", "100.00"]


def test_set_baseline_seeds_first_sync_delta_and_preserves_existing_state(tmp_path: Path) -> None:
    store = LocalFileStateStore(tmp_path)
    source = StubSource("demo", balance="1250.50")

    # Seeding before first sync does not publish an account yet (last_success_at is None)
    assert set_baseline(store, "demo", Decimal("1000")) == "1000.00"
    seeded = SourceState.from_dict(store.read_json(source_state_key("demo")))
    assert seeded.balance == "1000.00"
    assert seeded.last_success_at is None

    # First real sync emits the catch-up delta from the seeded baseline
    assert sync_source(store, source, now=1_000_000) == "ok"
    synced = SourceState.from_dict(store.read_json(source_state_key("demo")))
    assert synced.balance == "1250.50"
    assert len(synced.transactions) == 1
    assert synced.transactions[0].amount == "250.50"
    assert synced.transactions[0].memo == "+25,05% · Total: 1 250,50 kr"

    # Re-seeding later preserves last_success_at and prior transactions
    assert set_baseline(store, "demo", Decimal("1200.00")) == "1200.00"
    reseeded = SourceState.from_dict(store.read_json(source_state_key("demo")))
    assert reseeded.balance == "1200.00"
    assert reseeded.last_success_at == 1_000_000
    assert len(reseeded.transactions) == 1


def test_format_adjustment_memo_handles_zero_baseline_and_dst() -> None:
    # Zero baseline omits percentage to avoid division by zero
    assert (
        format_adjustment_memo(
            Decimal("0.00"), Decimal("9251835.78"), prev_ts=None, now_ts=1_798_000_000
        )
        == "Total: 9 251 835,78 kr"
    )
    # 25-hour autumn DST day in Stockholm (2026-10-25 01:00 CEST -> 2026-10-26 01:00 CET) is 1 day
    assert (
        format_adjustment_memo(
            Decimal("100000.00"),
            Decimal("100500.00"),
            prev_ts=1_792_882_800,
            now_ts=1_792_972_800,
        )
        == "+0,50% · Total: 100 500,00 kr"
    )
