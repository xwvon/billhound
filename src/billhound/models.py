"""Core data models for BillHound."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from typing import Any


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class Transaction:
    date: date
    merchant: str
    amount: float
    currency: str = "USD"
    category: str = ""
    raw_description: str = ""
    source: str = "csv"


@dataclass
class Subscription:
    merchant: str
    cadence: str  # "monthly", "annual", "weekly", "irregular"
    current_amount: float
    previous_amount: float | None
    currency: str
    occurrences: int
    first_seen: str
    last_seen: str
    price_change_pct: float = 0.0
    flags: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class EmailNotice:
    notice_id: str
    merchant: str
    notice_type: str  # "price_increase", "renewal_notice", "trial_ending", "receipt"
    subject: str
    sender: str
    received_at: str
    currency: str = "USD"
    current_amount: float | None = None
    previous_amount: float | None = None
    effective_date: str | None = None
    snippet: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EmailNotice:
        return cls(**data)


@dataclass
class ActionDraft:
    action_id: str
    merchant: str
    action_type: str  # "negotiate" or "cancel"
    status: str  # "pending_approval", "approved", "rejected", "sent"
    subject: str
    body: str
    target_email: str
    current_amount: float
    previous_amount: float | None
    currency: str
    thread_id: str | None = None
    provider_message_id: str | None = None
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ActionDraft:
        return cls(**data)


@dataclass
class AuditEntry:
    timestamp: str
    event: str
    action_id: str | None
    merchant: str | None
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
