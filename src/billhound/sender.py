"""Phase 2: Outbound email dispatchers (DryRun, SMTP, Resend) enforcing HITL approval."""

from __future__ import annotations

import json
import os
import smtplib
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Protocol

from .models import ActionDraft
from .store import StateStore


@dataclass(frozen=True)
class SendResult:
    action_id: str
    provider: str
    provider_message_id: str
    recipient: str
    dry_run: bool = False


class OutboundSender(Protocol):
    provider_name: str

    def send(self, draft: ActionDraft) -> SendResult: ...


class DryRunSender:
    """Safe default sender that simulates dispatch without touching external servers."""

    provider_name = "dry-run"

    def send(self, draft: ActionDraft) -> SendResult:
        return SendResult(
            action_id=draft.action_id,
            provider=self.provider_name,
            provider_message_id=f"dryrun-{uuid.uuid4().hex[:12]}",
            recipient=draft.target_email,
            dry_run=True,
        )


class SMTPSender:
    """Send approved drafts over standard SMTP (STARTTLS or SSL)."""

    provider_name = "smtp"

    def __init__(
        self,
        host: str | None = None,
        port: int | None = None,
        username: str | None = None,
        password: str | None = None,
        from_address: str | None = None,
        use_ssl: bool | None = None,
    ) -> None:
        self.host = host or os.getenv("BILLHOUND_SMTP_HOST", "")
        self.port = port or int(os.getenv("BILLHOUND_SMTP_PORT", "587"))
        self.username = username or os.getenv("BILLHOUND_SMTP_USER", "")
        self.password = password or os.getenv("BILLHOUND_SMTP_PASSWORD", "")
        self.from_address = from_address or os.getenv("BILLHOUND_FROM_EMAIL", self.username)
        self.use_ssl = use_ssl if use_ssl is not None else (self.port == 465)

    def send(self, draft: ActionDraft) -> SendResult:
        if not self.host or not self.from_address:
            raise ValueError("SMTP configuration missing. Set BILLHOUND_SMTP_HOST and BILLHOUND_FROM_EMAIL.")

        msg = EmailMessage()
        msg["From"] = self.from_address
        msg["To"] = draft.target_email
        msg["Subject"] = draft.subject
        msg_id = f"<billhound-{draft.action_id}-{uuid.uuid4().hex[:8]}@local>"
        msg["Message-ID"] = msg_id
        msg.set_content(draft.body)

        if self.use_ssl:
            with smtplib.SMTP_SSL(self.host, self.port, timeout=20) as server:
                if self.username and self.password:
                    server.login(self.username, self.password)
                server.send_message(msg)
        else:
            with smtplib.SMTP(self.host, self.port, timeout=20) as server:
                server.starttls()
                if self.username and self.password:
                    server.login(self.username, self.password)
                server.send_message(msg)

        return SendResult(
            action_id=draft.action_id,
            provider=self.provider_name,
            provider_message_id=msg_id,
            recipient=draft.target_email,
            dry_run=False,
        )


class ResendSender:
    """Send approved drafts using the Resend HTTP API."""

    provider_name = "resend"

    def __init__(
        self,
        api_key: str | None = None,
        from_address: str | None = None,
        api_url: str = "https://api.resend.com/emails",
    ) -> None:
        self.api_key = api_key or os.getenv("RESEND_API_KEY", "")
        self.from_address = from_address or os.getenv("BILLHOUND_FROM_EMAIL", "")
        self.api_url = api_url

    def send(self, draft: ActionDraft) -> SendResult:
        if not self.api_key or not self.from_address:
            raise ValueError("Resend configuration missing. Set RESEND_API_KEY and BILLHOUND_FROM_EMAIL.")

        payload = json.dumps(
            {
                "from": self.from_address,
                "to": [draft.target_email],
                "subject": draft.subject,
                "text": draft.body,
            }
        ).encode("utf-8")

        req = urllib.request.Request(
            self.api_url,
            data=payload,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Resend API error ({exc.code}): {detail}") from exc

        return SendResult(
            action_id=draft.action_id,
            provider=self.provider_name,
            provider_message_id=str(data.get("id") or uuid.uuid4().hex[:12]),
            recipient=draft.target_email,
            dry_run=False,
        )


def build_sender(provider: str) -> OutboundSender:
    if provider == "dry-run":
        return DryRunSender()
    if provider == "smtp":
        return SMTPSender()
    if provider == "resend":
        return ResendSender()
    raise ValueError(f"Unknown sender provider '{provider}'. Choose dry-run, smtp, or resend.")


def dispatch_approved(
    store: StateStore,
    sender: OutboundSender,
    action_id: str | None = None,
) -> list[SendResult]:
    """Dispatch ONLY explicitly approved drafts, updating queue status and audit log."""
    if action_id is not None:
        all_drafts = store.list_drafts()
        match = next((d for d in all_drafts if d.action_id == action_id), None)
        if match is None:
            raise KeyError(f"Action not found: {action_id}")
        if match.status != "approved":
            raise PermissionError(
                f"Refusing to send action {action_id}: status is '{match.status}', must be 'approved'."
            )
        targets = [match]
    else:
        targets = store.list_drafts(status="approved")

    results: list[SendResult] = []
    for draft in targets:
        res = sender.send(draft)
        store.mark_sent(
            draft.action_id,
            provider=res.provider,
            provider_message_id=res.provider_message_id,
            dry_run=res.dry_run,
        )
        results.append(res)
    return results
