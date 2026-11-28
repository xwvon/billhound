"""Recurring subscription and price-hike detection with bank CSV presets."""

from __future__ import annotations

import csv
import json
import re
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from statistics import median

from .models import Subscription, Transaction

# Column-mapping presets for popular bank CSV exports
BANK_CSV_PRESETS: dict[str, dict[str, tuple[str, ...]]] = {
    "generic": {
        "date": ("date", "transaction date", "posted date"),
        "merchant": ("merchant", "description", "name", "payee"),
        "amount": ("amount", "debit", "total"),
        "currency": ("currency",),
        "category": ("category",),
    },
    "chase": {
        "date": ("Transaction Date", "Post Date"),
        "merchant": ("Description",),
        "amount": ("Amount",),
        "currency": ("Currency",),
        "category": ("Category",),
    },
    "amex": {
        "date": ("Date",),
        "merchant": ("Description",),
        "amount": ("Amount",),
        "currency": ("Currency",),
        "category": ("Category",),
    },
    "wise": {
        "date": ("Date",),
        "merchant": ("Merchant", "Payee Name", "Description"),
        "amount": ("Amount",),
        "currency": ("Currency",),
        "category": ("Category",),
    },
}


def normalize_merchant(name: str) -> str:
    """Normalize raw bank merchant strings into clean merchant names."""
    cleaned = name.strip()
    cleaned = re.sub(r"\s+#?\d{3,}$", "", cleaned)
    cleaned = re.sub(r"\s+\*.*$", "", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    return cleaned.strip()


def _parse_date(value: str) -> date:
    raw = value.strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return date.fromisoformat(raw[:10])


def _pick_column(row: dict[str, str], candidates: tuple[str, ...]) -> str:
    lower_map = {k.strip().lower(): (v or "") for k, v in row.items() if k is not None}
    for cand in candidates:
        if cand in row and row[cand]:
            return row[cand]
        low = cand.lower()
        if low in lower_map and lower_map[low]:
            return lower_map[low]
    return ""


def load_transactions_csv(path: Path, preset: str = "generic") -> list[Transaction]:
    """Load transactions from a CSV file using a bank column preset."""
    if preset not in BANK_CSV_PRESETS:
        raise ValueError(f"Unknown CSV preset '{preset}'. Choose from: {', '.join(sorted(BANK_CSV_PRESETS))}")
    mapping = BANK_CSV_PRESETS[preset]

    transactions: list[Transaction] = []
    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            raw_date = _pick_column(row, mapping["date"]).strip()
            raw_merchant = _pick_column(row, mapping["merchant"]).strip()
            raw_amount = (
                _pick_column(row, mapping["amount"])
                .strip()
                .replace("$", "")
                .replace(",", "")
            )
            if not raw_date or not raw_merchant or not raw_amount:
                continue
            amount = abs(float(raw_amount))
            if amount == 0:
                continue
            currency = (_pick_column(row, mapping["currency"]) or "USD").strip().upper()
            category = _pick_column(row, mapping["category"]).strip()
            transactions.append(
                Transaction(
                    date=_parse_date(raw_date),
                    merchant=normalize_merchant(raw_merchant),
                    amount=round(amount, 2),
                    currency=currency,
                    category=category,
                    raw_description=raw_merchant,
                    source=f"csv:{preset}",
                )
            )
    return sorted(transactions, key=lambda t: t.date)


def load_transactions_json(path: Path) -> list[Transaction]:
    """Load transactions from a JSON array of objects."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and "transactions" in raw:
        raw = raw["transactions"]
    transactions: list[Transaction] = []
    for item in raw:
        raw_date = str(item.get("date", "")).strip()
        raw_merchant = str(item.get("merchant") or item.get("name") or item.get("description") or "").strip()
        amount = abs(float(item.get("amount", 0)))
        if not raw_date or not raw_merchant or amount == 0:
            continue
        transactions.append(
            Transaction(
                date=_parse_date(raw_date),
                merchant=normalize_merchant(raw_merchant),
                amount=round(amount, 2),
                currency=str(item.get("currency") or item.get("iso_currency_code") or "USD").upper(),
                category=str(item.get("category") or ""),
                raw_description=raw_merchant,
                source=str(item.get("source") or "json"),
            )
        )
    return sorted(transactions, key=lambda t: t.date)


def load_transactions(path: Path, preset: str = "generic") -> list[Transaction]:
    """Auto-detect CSV or JSON transaction input."""
    if path.suffix.lower() == ".json":
        return load_transactions_json(path)
    return load_transactions_csv(path, preset=preset)


def _infer_cadence(day_gaps: list[int]) -> str:
    if not day_gaps:
        return "irregular"
    med = median(day_gaps)
    if 25 <= med <= 35:
        return "monthly"
    if 350 <= med <= 380:
        return "annual"
    if 6 <= med <= 8:
        return "weekly"
    return "irregular"


def detect_subscriptions(
    transactions: list[Transaction],
    price_hike_threshold_pct: float = 5.0,
) -> list[Subscription]:
    """Group transactions by merchant and detect recurring subscriptions and price hikes."""
    by_merchant: dict[str, list[Transaction]] = defaultdict(list)
    for tx in transactions:
        by_merchant[tx.merchant].append(tx)

    subscriptions: list[Subscription] = []
    for merchant, txs in sorted(by_merchant.items()):
        txs_sorted = sorted(txs, key=lambda t: t.date)
        if len(txs_sorted) < 2:
            continue

        gaps = [
            (txs_sorted[i].date - txs_sorted[i - 1].date).days
            for i in range(1, len(txs_sorted))
        ]
        cadence = _infer_cadence(gaps)
        if cadence == "irregular":
            continue

        current = txs_sorted[-1]
        previous = txs_sorted[-2]
        flags: list[str] = []

        price_change_pct = 0.0
        if previous.amount > 0:
            price_change_pct = round(
                ((current.amount - previous.amount) / previous.amount) * 100.0, 2
            )
            if price_change_pct >= price_hike_threshold_pct:
                flags.append("price_hike")

        # Check for duplicate same-day or near-duplicate charges (<= 2 days apart, same amount)
        for i in range(1, len(txs_sorted)):
            gap = (txs_sorted[i].date - txs_sorted[i - 1].date).days
            if gap <= 2 and txs_sorted[i].amount == txs_sorted[i - 1].amount:
                if "possible_duplicate" not in flags:
                    flags.append("possible_duplicate")

        subscriptions.append(
            Subscription(
                merchant=merchant,
                cadence=cadence,
                current_amount=current.amount,
                previous_amount=previous.amount,
                currency=current.currency,
                occurrences=len(txs_sorted),
                first_seen=txs_sorted[0].date.isoformat(),
                last_seen=current.date.isoformat(),
                price_change_pct=price_change_pct,
                flags=flags,
            )
        )

    return subscriptions
