from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from simplefin_bridge.models import SourceOrg


@dataclass(frozen=True)
class SourceSpec:
    """Static, dependency-free metadata for a registered source provider."""

    id: str
    org: SourceOrg
    mock_balance: Decimal
    module: str
    supports_headed: bool = False


# Single source of truth for registered providers.
# Each provider module must export:
#   - build_source(secret_file: Path, *, headed: bool = False) -> Source
#   - prompt_secret() -> dict[str, Any]
SOURCE_SPECS: dict[str, SourceSpec] = {
    "avanza": SourceSpec(
        id="avanza",
        org=SourceOrg(
            id="avanza",
            name="Avanza",
            domain="avanza.se",
            url="https://www.avanza.se",
        ),
        mock_balance=Decimal("250432.50"),
        module="simplefin_bridge.sources.avanza",
        supports_headed=True,
    ),
    "coinbase": SourceSpec(
        id="coinbase",
        org=SourceOrg(
            id="coinbase",
            name="Coinbase",
            domain="coinbase.com",
            url="https://www.coinbase.com",
        ),
        mock_balance=Decimal("42180.75"),
        module="simplefin_bridge.sources.coinbase",
    ),
}

KNOWN_SOURCES: tuple[str, ...] = tuple(SOURCE_SPECS)
