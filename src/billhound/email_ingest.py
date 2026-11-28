"""Phase 2: Email & IMAP receipt/price-change notice ingestion."""

from __future__ import annotations

import email
import imaplib
import os
import re
import uuid
from email.message import Message
from email.utils import parseaddr
from pathlib import Path

from .models import EmailNotice, Subscription, utc_now_iso

PRICE_CHANGE_RE = re.compile(
    r"(?:from|was)\s*(?P<curr1>USD|EUR|GBP|\$|€|£)?\s*(?P<old>\d+(?:\.\d{2})?)"
    r"\s*(?:to|will\s+increase\s+to|increasing\s+to)\s*"
    r"(?P<curr2>USD|EUR|GBP|\$|€|£)?\s*(?P<new>\d+(?:\.\d{2})?)",
    re.IGNORECASE,
)

SINGLE_AMOUNT_RE = re.compile(
    r"(?P<curr>USD|EUR|GBP|\$|€|£)\s*(?P<amount>\d+(?:\.\d{2})?)",
    re.IGNORECASE,
)

DATE_RE = re.compile(
    r"\b(?P<date>\d{4}-\d{2}-\d{2}|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2},?\s+\d{4})\b",
    re.IGNORECASE,
)

CURRENCY_MAP = {
    "$": "USD",
    "USD": "USD",
    "€": "EUR",
    "EUR": "EUR",
    "£": "GBP",
    "GBP": "GBP",
}


def _normalize_currency(sym: str | None) -> str:
    if not sym:
        return "USD"
    return CURRENCY_MAP.get(sym.upper(), "USD")


def _extract_body_text(msg: Message) -> str:
    if msg.is_multipart():
        parts: list[str] = []
        for part in msg.walk():
            ctype = part.get_content_type()
            disp = str(part.get("Content-Disposition") or "")
            if ctype == "text/plain" and "attachment" not in disp.lower():
                payload = part.get_payload(decode=True)
                if payload is not None:
                    charset = part.get_content_charset() or "utf-8"
                    parts.append(payload.decode(charset, errors="replace"))
        if parts:
            return "\n".join(parts)
    payload = msg.get_payload(decode=True)
    if payload is not None:
        charset = msg.get_content_charset() or "utf-8"
        return payload.decode(charset, errors="replace")
    return str(msg.get_payload() or "")


def _infer_merchant_from_sender(sender_header: str, subject: str) -> str:
    display_name, addr = parseaddr(sender_header)
    if display_name:
        cleaned = re.sub(r"\b(billing|support|team|notifications|no-?reply)\b", "", display_name, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" -|")
        if cleaned:
            return cleaned
    if "@" in addr:
        domain = addr.split("@", 1)[1].split(".")[0]
        if domain and domain.lower() not in {"gmail", "outlook", "yahoo", "mail"}:
            return domain.capitalize()
    return subject.split(":")[0].strip()[:40] or "Unknown Provider"


def _classify_notice(text: str) -> str:
    low = text.lower()
    if any(k in low for k in ("price increase", "rate increase", "price change", "updating our pricing", "will increase")):
        return "price_increase"
    if any(k in low for k in ("trial ends", "trial is ending", "free trial", "trial expires")):
        return "trial_ending"
    if any(k in low for k in ("upcoming renewal", "auto-renew", "automatically renew", "renewal notice")):
        return "renewal_notice"
    return "receipt"


def parse_email_bytes(raw_bytes: bytes) -> EmailNotice:
    """Parse raw RFC822 email bytes into a structured EmailNotice."""
    msg = email.message_from_bytes(raw_bytes)
    subject = str(msg.get("Subject") or "(no subject)").strip()
    sender = str(msg.get("From") or "").strip()
    received_at = str(msg.get("Date") or utc_now_iso()).strip()
    body = _extract_body_text(msg).strip()
    combined = f"{subject}\n{body}"

    merchant = _infer_merchant_from_sender(sender, subject)
    notice_type = _classify_notice(combined)

    previous_amount: float | None = None
    current_amount: float | None = None
    currency = "USD"

    m_change = PRICE_CHANGE_RE.search(combined)
    if m_change:
        previous_amount = round(float(m_change.group("old")), 2)
        current_amount = round(float(m_change.group("new")), 2)
        currency = _normalize_currency(m_change.group("curr2") or m_change.group("curr1"))
        if current_amount > previous_amount:
            notice_type = "price_increase"
    else:
        m_single = SINGLE_AMOUNT_RE.search(combined)
        if m_single:
            current_amount = round(float(m_single.group("amount")), 2)
            currency = _normalize_currency(m_single.group("curr"))

    m_date = DATE_RE.search(combined)
    effective_date = m_date.group("date") if m_date else None

    snippet = " ".join(body.split())[:220]
    return EmailNotice(
        notice_id=uuid.uuid4().hex[:10],
        merchant=merchant,
        notice_type=notice_type,
        subject=subject,
        sender=sender,
        received_at=received_at,
        currency=currency,
        current_amount=current_amount,
        previous_amount=previous_amount,
        effective_date=effective_date,
        snippet=snippet,
    )


def ingest_eml_path(path: Path) -> list[EmailNotice]:
    """Ingest a single .eml file or all .eml files in a directory."""
    files = sorted(path.glob("*.eml")) if path.is_dir() else [path]
    notices: list[EmailNotice] = []
    for f in files:
        if f.is_file():
            notices.append(parse_email_bytes(f.read_bytes()))
    return notices


def ingest_imap_mailbox(
    host: str | None = None,
    username: str | None = None,
    password: str | None = None,
    folder: str = "INBOX",
    search_criteria: str = '(OR (OR SUBJECT "price" SUBJECT "renewal") (OR SUBJECT "trial" SUBJECT "receipt"))',
    limit: int = 20,
    port: int = 993,
) -> list[EmailNotice]:
    """Fetch matching billing/renewal/price-change messages from an IMAP mailbox (e.g., Gmail/Fastmail)."""
    imap_host = host or os.getenv("BILLHOUND_IMAP_HOST", "imap.gmail.com")
    imap_user = username or os.getenv("BILLHOUND_IMAP_USER")
    imap_pass = password or os.getenv("BILLHOUND_IMAP_PASSWORD")
    if not imap_user or not imap_pass:
        raise ValueError(
            "IMAP credentials missing. Set BILLHOUND_IMAP_USER and BILLHOUND_IMAP_PASSWORD (use an app password for Gmail)."
        )

    notices: list[EmailNotice] = []
    with imaplib.IMAP4_SSL(imap_host, port) as conn:
        conn.login(imap_user, imap_pass)
        conn.select(folder, readonly=True)
        status, data = conn.search(None, search_criteria)
        if status != "OK" or not data or not data[0]:
            return []
        msg_ids = data[0].split()[-limit:]
        for msg_id in reversed(msg_ids):
            f_status, msg_data = conn.fetch(msg_id, "(RFC822)")
            if f_status != "OK" or not msg_data:
                continue
            for item in msg_data:
                if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], bytes):
                    notices.append(parse_email_bytes(item[1]))
                    break
    return notices


def notice_to_subscription(notice: EmailNotice) -> Subscription:
    """Convert an actionable EmailNotice into a Subscription record for drafting."""
    current = notice.current_amount or 0.0
    previous = notice.previous_amount
    pct = 0.0
    flags: list[str] = []
    if previous and previous > 0 and current > previous:
        pct = round(((current - previous) / previous) * 100.0, 2)
        flags.append("price_hike")
    if notice.notice_type == "trial_ending":
        flags.append("trial_ending")
    elif notice.notice_type == "renewal_notice":
        flags.append("upcoming_renewal")

    seen = notice.effective_date or notice.received_at[:10]
    return Subscription(
        merchant=notice.merchant,
        cadence="monthly",
        current_amount=current,
        previous_amount=previous,
        currency=notice.currency,
        occurrences=1,
        first_seen=seen,
        last_seen=seen,
        price_change_pct=pct,
        flags=flags,
    )
