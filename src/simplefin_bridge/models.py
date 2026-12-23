from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from zoneinfo import ZoneInfo

CURRENCY = "SEK"
STOCKHOLM_TZ = ZoneInfo("Europe/Stockholm")
TRANSACTION_RETENTION_SECONDS = 90 * 86400
ADJUSTMENT_PAYEE = "Balance Adjustment (simplefin-bridge)"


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


def format_sek_display(amount: Decimal) -> str:
    """Format a SEK amount in Swedish locale style, e.g. '9 251 835,78 kr'."""
    quantized = amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    sign = "-" if quantized < 0 else ""
    whole, frac = f"{abs(quantized):.2f}".split(".")
    grouped = f"{int(whole):,}".replace(",", " ")
    return f"{sign}{grouped},{frac} kr"


def format_adjustment_memo(
    prev_balance: Decimal,
    new_balance: Decimal,
    *,
    prev_ts: int | None,
    now_ts: int,
) -> str:
    """Format a Swedish-locale note with % change, multi-day span, and new total."""
    total_str = f"Total: {format_sek_display(new_balance)}"
    if prev_balance <= 0:
        return total_str

    delta = new_balance - prev_balance
    pct = (abs(delta) / prev_balance * Decimal("100")).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    sign = "+" if delta >= 0 else "-"
    pct_str = f"{sign}{f'{pct:.2f}'.replace('.', ',')}%"

    span_str = ""
    if prev_ts is not None:
        prev_date = datetime.fromtimestamp(prev_ts, tz=UTC).astimezone(STOCKHOLM_TZ).date()
        now_date = datetime.fromtimestamp(now_ts, tz=UTC).astimezone(STOCKHOLM_TZ).date()
        days = (now_date - prev_date).days
        if days >= 2:
            span_str = f" ({days}d)"

    return f"{pct_str}{span_str} · {total_str}"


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


@dataclass(frozen=True)
class BalanceTransaction:
    id: str
    posted: int
    amount: str
    description: str
    payee: str = ADJUSTMENT_PAYEE
    memo: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BalanceTransaction:
        return cls(
            id=str(data["id"]),
            posted=int(data["posted"]),
            amount=str(data["amount"]),
            description=str(data["description"]),
            payee=str(data.get("payee", data["description"])),
            memo=str(data.get("memo", "")),
        )

    def to_simplefin(self) -> dict[str, Any]:
        tx: dict[str, Any] = {
            "id": self.id,
            "posted": self.posted,
            "amount": self.amount,
            "description": self.description,
            "payee": self.payee,
            "transacted_at": self.posted,
        }
        if self.memo:
            tx["memo"] = self.memo
        return tx


@dataclass
class SourceState:
    source_id: str
    balance: str | None = None
    last_success_at: int | None = None
    last_error: str | None = None
    circuit_open: bool = False
    org: SourceOrg | None = None
    transactions: list[BalanceTransaction] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SourceState:
        raw_org = data.get("org")
        org = SourceOrg.from_dict(raw_org) if isinstance(raw_org, dict) else None
        raw_txs = data.get("transactions") or []
        transactions = [BalanceTransaction.from_dict(t) for t in raw_txs]
        return cls(
            source_id=data["source_id"],
            balance=data.get("balance"),
            last_success_at=data.get("last_success_at"),
            last_error=data.get("last_error"),
            circuit_open=data.get("circuit_open", False),
            org=org,
            transactions=transactions,
        )

    def display_name(self, fallback_org: SourceOrg | None = None) -> str:
        org = self.org or fallback_org
        return org.name if org is not None else self.source_id.title()

    def to_simplefin_account(
        self,
        sfin_url: str,
        *,
        fallback_org: SourceOrg | None = None,
        start_date: int | None = None,
        end_date: int | None = None,
        balances_only: bool = False,
    ) -> dict[str, Any] | None:
        if self.balance is None or self.last_success_at is None:
            return None
        org = self.org or fallback_org
        if org is None:
            raise ValueError(f"Missing org metadata for source {self.source_id!r}")
        if balances_only:
            txs: list[dict[str, Any]] = []
        else:
            txs = [
                tx.to_simplefin()
                for tx in self.transactions
                if (start_date is None or tx.posted >= start_date)
                and (end_date is None or tx.posted < end_date)
            ]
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
            "transactions": txs,
        }
