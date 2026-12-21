from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from zoneinfo import ZoneInfo

CURRENCY = "SEK"
STOCKHOLM_TZ = ZoneInfo("Europe/Stockholm")


def source_state_key(source_id: str) -> str:
    return f"state/sources/{source_id}.json"


def format_local_time(ts: int) -> str:
    """Format a Unix timestamp in Europe/Stockholm (CET/CEST), DST-aware."""
    return (
        datetime.fromtimestamp(ts, tz=UTC)
        .astimezone(STOCKHOLM_TZ)
        .strftime("%Y-%m-%d %H:%M %Z")
    )


def format_sek(amount: Decimal) -> str:
    """Quantize a SEK total to two decimals using standard half-up rounding."""
    return str(amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


@dataclass(frozen=True)
class SourceOrg:
    id: str
    name: str
    domain: str
    url: str

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SourceOrg:
        return cls(
            id=str(data["id"]),
            name=str(data["name"]),
            domain=str(data["domain"]),
            url=str(data["url"]),
        )


@dataclass
class SourceState:
    source_id: str
    balance: str | None = None
    last_success_at: int | None = None
    last_error: str | None = None
    circuit_open: bool = False
    org: SourceOrg | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SourceState:
        raw_org = data.get("org")
        org = SourceOrg.from_dict(raw_org) if isinstance(raw_org, dict) else None
        return cls(
            source_id=data["source_id"],
            balance=data.get("balance"),
            last_success_at=data.get("last_success_at"),
            last_error=data.get("last_error"),
            circuit_open=data.get("circuit_open", False),
            org=org,
        )

    def display_name(self, fallback_org: SourceOrg | None = None) -> str:
        org = self.org or fallback_org
        return org.name if org is not None else self.source_id.title()

    def to_simplefin_account(
        self,
        sfin_url: str,
        *,
        fallback_org: SourceOrg | None = None,
    ) -> dict[str, Any] | None:
        if self.balance is None or self.last_success_at is None:
            return None
        org = self.org or fallback_org
        if org is None:
            raise ValueError(f"Missing org metadata for source {self.source_id!r}")
        return {
            "org": {
                "domain": org.domain,
                "name": org.name,
                "sfin-url": sfin_url,
                "url": org.url,
                "id": org.id,
            },
            "id": f"{org.id}-total",
            "name": f"{org.name} Total",
            "currency": CURRENCY,
            "balance": self.balance,
            "available-balance": self.balance,
            "balance-date": self.last_success_at,
            "transactions": [],
        }
