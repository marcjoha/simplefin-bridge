from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from simplefin_bridge.models import SourceOrg, SourceState, source_state_key
from simplefin_bridge.sources.base import Source, SourceAuthError, SourceError
from simplefin_bridge.storage import LocalFileStateStore
from simplefin_bridge.sync import reset_circuit, sync_source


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
