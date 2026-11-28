"""Phase 3b: Durable multi-turn negotiation threads with timers and offer parsing."""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .models import ActionDraft, Subscription, utc_now_iso
from .negotiator import draft_action
from .store import StateStore

DOLLAR_OFFER_RE = re.compile(
    r"(?P<curr>USD|EUR|GBP|\$|€|£)\s*(?P<amount>\d+(?:\.\d{2})?)\s*(?:/\s*mo|per\s+month|monthly|a\s+month)",
    re.IGNORECASE,
)
PCT_OFFER_RE = re.compile(r"(?P<pct>\d{1,2})\s*%\s*(?:off|discount|reduction)", re.IGNORECASE)
TERM_MONTHS_RE = re.compile(r"(?:for|next)\s+(?P<months>\d{1,2})\s+months?", re.IGNORECASE)


@dataclass
class ThreadMessage:
    direction: str  # "outbound" or "inbound"
    sender: str
    subject: str
    body: str
    timestamp: str = field(default_factory=utc_now_iso)
    action_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ThreadMessage:
        return cls(**data)


@dataclass
class ParsedOffer:
    offered_amount: float | None
    discount_pct: float | None
    term_months: int | None
    annual_savings: float
    summary: str
    rejected: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ParsedOffer:
        return cls(**data)


@dataclass
class NegotiationThread:
    thread_id: str
    merchant: str
    target_email: str
    currency: str
    current_amount: float
    previous_amount: float | None
    target_amount: float | None
    state: str
    # States: awaiting_send_approval, sent_awaiting_reply, offer_received_needs_approval,
    #         counter_awaiting_approval, accepted, escalated_to_cancel, closed
    messages: list[ThreadMessage] = field(default_factory=list)
    offers: list[ParsedOffer] = field(default_factory=list)
    next_follow_up_at: str | None = None
    follow_up_count: int = 0
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["messages"] = [m.to_dict() for m in self.messages]
        data["offers"] = [o.to_dict() for o in self.offers]
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> NegotiationThread:
        copy = dict(data)
        copy["messages"] = [ThreadMessage.from_dict(m) for m in data.get("messages", [])]
        copy["offers"] = [ParsedOffer.from_dict(o) for o in data.get("offers", [])]
        return cls(**copy)


def parse_retention_offer(body: str, current_amount: float, currency: str = "USD") -> ParsedOffer | None:
    """Extract a structured retention offer or explicit rejection from a support reply."""
    low = body.lower()
    term_match = TERM_MONTHS_RE.search(body)
    term_months = int(term_match.group("months")) if term_match else None

    m_dollar = DOLLAR_OFFER_RE.search(body)
    if m_dollar:
        offered = round(float(m_dollar.group("amount")), 2)
        if offered < current_amount:
            months = term_months or 12
            monthly_diff = round(current_amount - offered, 2)
            savings = round(monthly_diff * min(months, 12), 2)
            discount_pct = round(((current_amount - offered) / current_amount) * 100.0, 1) if current_amount > 0 else None
            term_str = f" for {term_months} months" if term_months else ""
            return ParsedOffer(
                offered_amount=offered,
                discount_pct=discount_pct,
                term_months=term_months,
                annual_savings=savings,
                summary=f"{currency} {offered:.2f}/mo{term_str} (saves {currency} {savings:.2f}/yr)",
                rejected=False,
            )

    m_pct = PCT_OFFER_RE.search(body)
    if m_pct:
        pct = float(m_pct.group("pct"))
        offered = round(current_amount * (1.0 - pct / 100.0), 2)
        months = term_months or 12
        savings = round((current_amount - offered) * min(months, 12), 2)
        term_str = f" for {term_months} months" if term_months else ""
        return ParsedOffer(
            offered_amount=offered,
            discount_pct=pct,
            term_months=term_months,
            annual_savings=savings,
            summary=f"{pct:.0f}% off -> {currency} {offered:.2f}/mo{term_str} (saves {currency} {savings:.2f}/yr)",
            rejected=False,
        )

    rejection_phrases = (
        "unable to offer",
        "cannot offer",
        "can't offer",
        "no discounts available",
        "cannot apply a discount",
        "unable to reduce",
    )
    if any(p in low for p in rejection_phrases):
        return ParsedOffer(
            offered_amount=None,
            discount_pct=None,
            term_months=None,
            annual_savings=0.0,
            summary="Provider declined discount request",
            rejected=True,
        )

    return None


def export_inngest_event(event_name: str, data: dict[str, Any]) -> dict[str, Any]:
    """Build a Temporal/Inngest-compatible durable workflow event payload."""
    return {
        "name": f"billhound/{event_name}",
        "data": data,
        "ts": int(datetime.now(timezone.utc).timestamp() * 1000),
    }


class WorkflowEngine:
    """Durable local state machine for multi-turn bill negotiations."""

    def __init__(self, store: StateStore) -> None:
        self.store = store
        self.threads_path = store.state_dir / "threads.json"

    def _load(self) -> list[NegotiationThread]:
        if not self.threads_path.exists():
            return []
        raw = json.loads(self.threads_path.read_text(encoding="utf-8"))
        return [NegotiationThread.from_dict(item) for item in raw]

    def _save(self, threads: list[NegotiationThread]) -> None:
        self.threads_path.write_text(
            json.dumps([t.to_dict() for t in threads], indent=2),
            encoding="utf-8",
        )

    def list_threads(self, state: str | None = None) -> list[NegotiationThread]:
        threads = self._load()
        if state is None:
            return threads
        return [t for t in threads if t.state == state]

    def get_thread(self, thread_id: str) -> NegotiationThread:
        for t in self._load():
            if t.thread_id == thread_id:
                return t
        raise KeyError(f"Negotiation thread not found: {thread_id}")

    def start_thread(
        self,
        sub: Subscription,
        action_type: str = "negotiate",
        customer_name: str = "Account Holder",
        target_amount: float | None = None,
        use_llm: bool = True,
    ) -> tuple[NegotiationThread, ActionDraft]:
        thread_id = f"thr_{uuid.uuid4().hex[:8]}"
        draft = draft_action(
            sub=sub,
            action_type=action_type,
            customer_name=customer_name,
            use_llm=use_llm,
        )
        draft.thread_id = thread_id
        self.store.add_draft(draft)

        thread = NegotiationThread(
            thread_id=thread_id,
            merchant=sub.merchant,
            target_email=draft.target_email,
            currency=sub.currency,
            current_amount=sub.current_amount,
            previous_amount=sub.previous_amount,
            target_amount=target_amount if target_amount is not None else sub.previous_amount,
            state="awaiting_send_approval",
            messages=[
                ThreadMessage(
                    direction="outbound",
                    sender=customer_name,
                    subject=draft.subject,
                    body=draft.body,
                    action_id=draft.action_id,
                )
            ],
        )
        threads = self._load()
        threads.append(thread)
        self._save(threads)
        self.store.log_event(
            event="thread_started",
            action_id=draft.action_id,
            merchant=sub.merchant,
            detail=f"Started durable negotiation thread {thread_id} ({action_type})",
        )
        return thread, draft

    def mark_outbound_sent(
        self,
        thread_id: str,
        follow_up_hours: int = 72,
        now: datetime | None = None,
    ) -> NegotiationThread:
        ts = now or datetime.now(timezone.utc)
        threads = self._load()
        for t in threads:
            if t.thread_id == thread_id:
                t.state = "sent_awaiting_reply"
                t.next_follow_up_at = (ts + timedelta(hours=follow_up_hours)).isoformat()
                t.updated_at = ts.isoformat()
                self._save(threads)
                self.store.log_event(
                    event="thread_awaiting_reply",
                    merchant=t.merchant,
                    detail=f"Thread {thread_id} awaiting reply; follow-up timer set for {t.next_follow_up_at}",
                )
                return t
        raise KeyError(f"Negotiation thread not found: {thread_id}")

    def ingest_reply(
        self,
        thread_id: str,
        sender: str,
        subject: str,
        body: str,
        customer_name: str = "Account Holder",
    ) -> tuple[NegotiationThread, ParsedOffer | None, ActionDraft | None]:
        threads = self._load()
        for t in threads:
            if t.thread_id != thread_id:
                continue

            t.messages.append(
                ThreadMessage(
                    direction="inbound",
                    sender=sender,
                    subject=subject,
                    body=body,
                )
            )
            t.next_follow_up_at = None
            t.updated_at = utc_now_iso()

            offer = parse_retention_offer(body, t.current_amount, t.currency)
            queued_draft: ActionDraft | None = None

            if offer and not offer.rejected:
                t.offers.append(offer)
                t.state = "offer_received_needs_approval"
                self.store.log_event(
                    event="offer_received",
                    merchant=t.merchant,
                    detail=f"Thread {thread_id} received offer: {offer.summary}",
                )
            elif offer and offer.rejected:
                t.offers.append(offer)
                t.state = "counter_awaiting_approval"
                queued_draft = ActionDraft(
                    action_id=uuid.uuid4().hex[:10],
                    merchant=t.merchant,
                    action_type="cancel",
                    status="pending_approval",
                    subject=f"Re: {subject} - Escalation to retention / cancellation",
                    body=(
                        f"Hello {t.merchant} Support,\n\n"
                        f"Thank you for checking. Since a retention discount isn't available "
                        f"on my current {t.currency} {t.current_amount:.2f} plan, please transfer "
                        f"this request to your retention department or confirm cancellation at the "
                        f"end of the current billing cycle.\n\n"
                        f"Thank you,\n{customer_name}"
                    ),
                    target_email=t.target_email,
                    current_amount=t.current_amount,
                    previous_amount=t.previous_amount,
                    currency=t.currency,
                    thread_id=t.thread_id,
                )
                self.store.add_draft(queued_draft)
                self.store.log_event(
                    event="offer_rejected_escalation_drafted",
                    action_id=queued_draft.action_id,
                    merchant=t.merchant,
                    detail=f"Thread {thread_id} discount declined; queued escalation draft {queued_draft.action_id}",
                )
            else:
                t.state = "offer_received_needs_approval"
                self.store.log_event(
                    event="reply_needs_review",
                    merchant=t.merchant,
                    detail=f"Thread {thread_id} received reply requiring human review",
                )

            self._save(threads)
            return t, offer, queued_draft

        raise KeyError(f"Negotiation thread not found: {thread_id}")

    def decide_offer(
        self,
        thread_id: str,
        decision: str,
        customer_name: str = "Account Holder",
        counter_amount: float | None = None,
    ) -> tuple[NegotiationThread, ActionDraft]:
        if decision not in {"accept", "counter", "cancel"}:
            raise ValueError("Decision must be 'accept', 'counter', or 'cancel'.")

        threads = self._load()
        for t in threads:
            if t.thread_id != thread_id:
                continue

            latest_offer = t.offers[-1] if t.offers else None
            if decision == "accept":
                summary = latest_offer.summary if latest_offer else "the proposed retention rate"
                draft = ActionDraft(
                    action_id=uuid.uuid4().hex[:10],
                    merchant=t.merchant,
                    action_type="negotiate",
                    status="pending_approval",
                    subject=f"Accepting retention offer for {t.merchant}",
                    body=(
                        f"Hello {t.merchant} Support,\n\n"
                        f"Thank you—I would like to accept {summary}. "
                        f"Please apply this rate to my account and confirm the effective date.\n\n"
                        f"Best,\n{customer_name}"
                    ),
                    target_email=t.target_email,
                    current_amount=t.current_amount,
                    previous_amount=t.previous_amount,
                    currency=t.currency,
                    thread_id=t.thread_id,
                )
                t.state = "accepted"
            elif decision == "counter":
                ask = counter_amount or t.target_amount or round(t.current_amount * 0.8, 2)
                draft = ActionDraft(
                    action_id=uuid.uuid4().hex[:10],
                    merchant=t.merchant,
                    action_type="negotiate",
                    status="pending_approval",
                    subject=f"Counter-proposal for {t.merchant} renewal",
                    body=(
                        f"Hello {t.merchant} Support,\n\n"
                        f"Thank you for the offer. Competitor plans are currently closer to "
                        f"{t.currency} {ask:.2f}/month. If you can match {t.currency} {ask:.2f}/month, "
                        f"I'm happy to stay on for another year.\n\n"
                        f"Best,\n{customer_name}"
                    ),
                    target_email=t.target_email,
                    current_amount=t.current_amount,
                    previous_amount=t.previous_amount,
                    currency=t.currency,
                    thread_id=t.thread_id,
                )
                t.state = "counter_awaiting_approval"
            else:
                draft = ActionDraft(
                    action_id=uuid.uuid4().hex[:10],
                    merchant=t.merchant,
                    action_type="cancel",
                    status="pending_approval",
                    subject=f"Cancel my {t.merchant} subscription",
                    body=(
                        f"Hello {t.merchant} Support,\n\n"
                        f"Thank you for the offer, but I have decided to cancel my subscription "
                        f"effective at the end of my current billing period. Please confirm in writing.\n\n"
                        f"Thank you,\n{customer_name}"
                    ),
                    target_email=t.target_email,
                    current_amount=t.current_amount,
                    previous_amount=t.previous_amount,
                    currency=t.currency,
                    thread_id=t.thread_id,
                )
                t.state = "escalated_to_cancel"

            self.store.add_draft(draft)
            t.messages.append(
                ThreadMessage(
                    direction="outbound",
                    sender=customer_name,
                    subject=draft.subject,
                    body=draft.body,
                    action_id=draft.action_id,
                )
            )
            t.updated_at = utc_now_iso()
            self._save(threads)
            self.store.log_event(
                event=f"offer_{decision}",
                action_id=draft.action_id,
                merchant=t.merchant,
                detail=f"Human chose '{decision}' on thread {thread_id}; queued draft {draft.action_id}",
            )
            return t, draft

        raise KeyError(f"Negotiation thread not found: {thread_id}")

    def tick_timers(
        self,
        now: datetime | None = None,
        customer_name: str = "Account Holder",
        max_follow_ups: int = 2,
    ) -> list[ActionDraft]:
        """Advance durable timers: queue follow-ups or cancellation escalations for overdue replies."""
        ts = now or datetime.now(timezone.utc)
        threads = self._load()
        queued: list[ActionDraft] = []
        changed = False

        for t in threads:
            if t.state != "sent_awaiting_reply" or not t.next_follow_up_at:
                continue
            due = datetime.fromisoformat(t.next_follow_up_at)
            if due > ts:
                continue

            changed = True
            if t.follow_up_count < max_follow_ups:
                t.follow_up_count += 1
                draft = ActionDraft(
                    action_id=uuid.uuid4().hex[:10],
                    merchant=t.merchant,
                    action_type="negotiate",
                    status="pending_approval",
                    subject=f"Follow-up #{t.follow_up_count}: {t.merchant} billing inquiry",
                    body=(
                        f"Hello {t.merchant} Support,\n\n"
                        f"Following up on my earlier note regarding my {t.currency} "
                        f"{t.current_amount:.2f} subscription. Could you let me know what "
                        f"loyalty or retention options are available before my next billing date?\n\n"
                        f"Thank you,\n{customer_name}"
                    ),
                    target_email=t.target_email,
                    current_amount=t.current_amount,
                    previous_amount=t.previous_amount,
                    currency=t.currency,
                    thread_id=t.thread_id,
                )
                t.state = "awaiting_send_approval"
                t.next_follow_up_at = None
            else:
                draft = ActionDraft(
                    action_id=uuid.uuid4().hex[:10],
                    merchant=t.merchant,
                    action_type="cancel",
                    status="pending_approval",
                    subject=f"Final notice: cancel my {t.merchant} subscription",
                    body=(
                        f"Hello {t.merchant} Support,\n\n"
                        f"Since I haven't received a response to my prior billing inquiries, "
                        f"please cancel my subscription effective immediately at the end of "
                        f"the current billing cycle and send written confirmation.\n\n"
                        f"Thank you,\n{customer_name}"
                    ),
                    target_email=t.target_email,
                    current_amount=t.current_amount,
                    previous_amount=t.previous_amount,
                    currency=t.currency,
                    thread_id=t.thread_id,
                )
                t.state = "escalated_to_cancel"
                t.next_follow_up_at = None

            self.store.add_draft(draft)
            t.updated_at = ts.isoformat()
            queued.append(draft)
            self.store.log_event(
                event="timer_triggered",
                action_id=draft.action_id,
                merchant=t.merchant,
                detail=f"Durable timer fired for thread {t.thread_id}; queued {draft.action_type} draft {draft.action_id}",
            )

        if changed:
            self._save(threads)
        return queued
