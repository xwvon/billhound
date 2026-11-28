"""Phase 3a: Bank sync adapters (Plaid, Teller, and offline Mock/JSON)."""

from __future__ import annotations

import base64
import json
import os
import ssl
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Protocol

from .detector import normalize_merchant
from .models import Transaction


@dataclass(frozen=True)
class SyncResult:
    provider: str
    transactions: list[Transaction]
    next_cursor: str | None = None
    has_more: bool = False


class BankSyncAdapter(Protocol):
    provider_name: str

    def sync(self, cursor: str | None = None) -> SyncResult: ...


class CursorStore:
    """Persists incremental bank sync cursors per provider."""

    def __init__(self, state_dir: Path) -> None:
        self.path = state_dir / "sync_cursors.json"
        state_dir.mkdir(parents=True, exist_ok=True)

    def get(self, provider: str) -> str | None:
        if not self.path.exists():
            return None
        data = json.loads(self.path.read_text(encoding="utf-8"))
        return data.get(provider)

    def set(self, provider: str, cursor: str | None) -> None:
        data: dict[str, Any] = {}
        if self.path.exists():
            data = json.loads(self.path.read_text(encoding="utf-8"))
        data[provider] = cursor
        self.path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def normalize_plaid_transactions(added: list[dict[str, Any]], source: str = "plaid") -> list[Transaction]:
    """Normalize Plaid /transactions/sync 'added' records into BillHound Transactions."""
    transactions: list[Transaction] = []
    for item in added:
        # In Plaid, positive amounts are outflows (charges); negative amounts are refunds/credits.
        amount = float(item.get("amount", 0))
        if amount <= 0:
            continue
        raw_date = str(item.get("date") or item.get("authorized_date") or "").strip()
        raw_merchant = str(item.get("merchant_name") or item.get("name") or "").strip()
        if not raw_date or not raw_merchant:
            continue
        pfc = item.get("personal_finance_category") or {}
        category = str(pfc.get("primary") or (item.get("category") or [""])[0] or "")
        transactions.append(
            Transaction(
                date=date.fromisoformat(raw_date[:10]),
                merchant=normalize_merchant(raw_merchant),
                amount=round(amount, 2),
                currency=str(item.get("iso_currency_code") or "USD").upper(),
                category=category,
                raw_description=raw_merchant,
                source=source,
            )
        )
    return sorted(transactions, key=lambda t: t.date)


def normalize_teller_transactions(records: list[dict[str, Any]], source: str = "teller") -> list[Transaction]:
    """Normalize Teller /accounts/{id}/transactions records into BillHound Transactions."""
    transactions: list[Transaction] = []
    for item in records:
        raw_amount = float(item.get("amount", 0))
        # Teller represents debits as negative strings (e.g. "-19.99") or with type "card_payment"
        if raw_amount >= 0 and item.get("type") not in {"debit", "card_payment", "ach"}:
            continue
        amount = abs(raw_amount)
        if amount == 0:
            continue
        raw_date = str(item.get("date") or "").strip()
        details = item.get("details") or {}
        counterparty = details.get("counterparty") or {}
        raw_merchant = str(counterparty.get("name") or item.get("description") or "").strip()
        if not raw_date or not raw_merchant:
            continue
        transactions.append(
            Transaction(
                date=date.fromisoformat(raw_date[:10]),
                merchant=normalize_merchant(raw_merchant),
                amount=round(amount, 2),
                currency=str(item.get("currency") or "USD").upper(),
                category=str(details.get("category") or ""),
                raw_description=str(item.get("description") or raw_merchant),
                source=source,
            )
        )
    return sorted(transactions, key=lambda t: t.date)


class PlaidAdapter:
    """Live Plaid /transactions/sync adapter (sandbox, development, or production)."""

    provider_name = "plaid"
    ENV_URLS = {
        "sandbox": "https://sandbox.plaid.com",
        "development": "https://development.plaid.com",
        "production": "https://production.plaid.com",
    }

    def __init__(
        self,
        client_id: str | None = None,
        secret: str | None = None,
        access_token: str | None = None,
        env: str | None = None,
    ) -> None:
        self.client_id = client_id or os.getenv("PLAID_CLIENT_ID", "")
        self.secret = secret or os.getenv("PLAID_SECRET", "")
        self.access_token = access_token or os.getenv("PLAID_ACCESS_TOKEN", "")
        self.env = (env or os.getenv("PLAID_ENV", "sandbox")).lower()
        if self.env not in self.ENV_URLS:
            raise ValueError(f"Unsupported PLAID_ENV '{self.env}'.")

    def sync(self, cursor: str | None = None) -> SyncResult:
        if not self.client_id or not self.secret or not self.access_token:
            raise ValueError(
                "Plaid credentials missing. Set PLAID_CLIENT_ID, PLAID_SECRET, and PLAID_ACCESS_TOKEN."
            )

        body: dict[str, Any] = {
            "client_id": self.client_id,
            "secret": self.secret,
            "access_token": self.access_token,
            "count": 250,
        }
        if cursor:
            body["cursor"] = cursor

        req = urllib.request.Request(
            f"{self.ENV_URLS[self.env]}/transactions/sync",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Plaid API error ({exc.code}): {detail}") from exc

        txs = normalize_plaid_transactions(payload.get("added", []), source=f"plaid:{self.env}")
        return SyncResult(
            provider=self.provider_name,
            transactions=txs,
            next_cursor=payload.get("next_cursor"),
            has_more=bool(payload.get("has_more", False)),
        )


class TellerAdapter:
    """Live Teller API adapter with optional mTLS certificate support."""

    provider_name = "teller"

    def __init__(
        self,
        access_token: str | None = None,
        account_id: str | None = None,
        cert_path: str | None = None,
        key_path: str | None = None,
        base_url: str = "https://api.teller.io",
    ) -> None:
        self.access_token = access_token or os.getenv("TELLER_ACCESS_TOKEN", "")
        self.account_id = account_id or os.getenv("TELLER_ACCOUNT_ID", "")
        self.cert_path = cert_path or os.getenv("TELLER_CERT_PATH")
        self.key_path = key_path or os.getenv("TELLER_KEY_PATH")
        self.base_url = base_url.rstrip("/")

    def sync(self, cursor: str | None = None) -> SyncResult:
        if not self.access_token or not self.account_id:
            raise ValueError(
                "Teller credentials missing. Set TELLER_ACCESS_TOKEN and TELLER_ACCOUNT_ID."
            )

        url = f"{self.base_url}/accounts/{self.account_id}/transactions"
        if cursor:
            url += f"?from_id={cursor}"

        auth = base64.b64encode(f"{self.access_token}:".encode("utf-8")).decode("ascii")
        req = urllib.request.Request(
            url,
            headers={"Authorization": f"Basic {auth}", "Accept": "application/json"},
            method="GET",
        )
        context = ssl.create_default_context()
        if self.cert_path and self.key_path:
            context.load_cert_chain(certfile=self.cert_path, keyfile=self.key_path)

        try:
            with urllib.request.urlopen(req, context=context, timeout=25) as resp:
                records = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Teller API error ({exc.code}): {detail}") from exc

        txs = normalize_teller_transactions(records, source="teller")
        next_cursor = records[0].get("id") if records else cursor
        return SyncResult(
            provider=self.provider_name,
            transactions=txs,
            next_cursor=next_cursor,
            has_more=False,
        )


class MockBankAdapter:
    """Offline bank sync adapter backed by a Plaid-formatted JSON fixture."""

    provider_name = "mock"

    def __init__(self, fixture_path: Path) -> None:
        self.fixture_path = fixture_path

    def sync(self, cursor: str | None = None) -> SyncResult:
        payload = json.loads(self.fixture_path.read_text(encoding="utf-8"))
        txs = normalize_plaid_transactions(payload.get("added", []), source="mock:plaid")
        return SyncResult(
            provider=self.provider_name,
            transactions=txs,
            next_cursor=payload.get("next_cursor") or "mock-cursor-v1",
            has_more=False,
        )
