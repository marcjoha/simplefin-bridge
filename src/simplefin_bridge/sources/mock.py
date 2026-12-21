from __future__ import annotations

from decimal import Decimal

from simplefin_bridge.sources.base import Source
from simplefin_bridge.sources.registry import SOURCE_SPECS

_DEFAULT_MOCK_BALANCE = Decimal("10000.00")


class MockSource(Source):
    """Offline mock source for local development and automated tests."""

    def __init__(self, source_id: str) -> None:
        self.source_id = source_id
        spec = SOURCE_SPECS.get(source_id)
        self.org = spec.org if spec is not None else None
        self._balance = spec.mock_balance if spec is not None else _DEFAULT_MOCK_BALANCE

    def fetch_total(self) -> Decimal:
        return self._balance
