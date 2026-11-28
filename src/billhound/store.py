"""Local JSON state store for approval queue and immutable audit log."""

from __future__ import annotations

import json
from pathlib import Path

from .models import ActionDraft, AuditEntry, utc_now_iso


class StateStore:
    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.queue_path = self.state_dir / "queue.json"
        self.audit_path = self.state_dir / "audit.jsonl"

    def _load_queue(self) -> list[ActionDraft]:
        if not self.queue_path.exists():
            return []
        raw = json.loads(self.queue_path.read_text(encoding="utf-8"))
        return [ActionDraft.from_dict(item) for item in raw]

    def _save_queue(self, drafts: list[ActionDraft]) -> None:
        self.queue_path.write_text(
            json.dumps([d.to_dict() for d in drafts], indent=2),
            encoding="utf-8",
        )

    def log_event(
        self,
        event: str,
        detail: str,
        action_id: str | None = None,
        merchant: str | None = None,
    ) -> AuditEntry:
        entry = AuditEntry(
            timestamp=utc_now_iso(),
            event=event,
            action_id=action_id,
            merchant=merchant,
            detail=detail,
        )
        with self.audit_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry.to_dict()) + "\n")
        return entry

    def read_audit_log(self, limit: int = 50) -> list[AuditEntry]:
        if not self.audit_path.exists():
            return []
        lines = self.audit_path.read_text(encoding="utf-8").splitlines()
        entries = [AuditEntry(**json.loads(line)) for line in lines if line.strip()]
        return entries[-limit:]

    def add_draft(self, draft: ActionDraft) -> ActionDraft:
        drafts = self._load_queue()
        drafts.append(draft)
        self._save_queue(drafts)
        self.log_event(
            event="draft_created",
            action_id=draft.action_id,
            merchant=draft.merchant,
            detail=f"Created {draft.action_type} draft for {draft.merchant} ({draft.currency} {draft.current_amount:.2f})",
        )
        return draft

    def get_draft(self, action_id: str) -> ActionDraft:
        for d in self._load_queue():
            if d.action_id == action_id:
                return d
        raise KeyError(f"Action not found: {action_id}")

    def list_drafts(self, status: str | None = None) -> list[ActionDraft]:
        drafts = self._load_queue()
        if status is None:
            return drafts
        return [d for d in drafts if d.status == status]

    def update_status(self, action_id: str, new_status: str, note: str = "") -> ActionDraft:
        if new_status not in {"approved", "rejected", "sent"}:
            raise ValueError(f"Invalid status transition: {new_status}")
        drafts = self._load_queue()
        for draft in drafts:
            if draft.action_id == action_id:
                draft.status = new_status
                draft.updated_at = utc_now_iso()
                self._save_queue(drafts)
                self.log_event(
                    event=f"draft_{new_status}",
                    action_id=draft.action_id,
                    merchant=draft.merchant,
                    detail=note or f"Marked action {action_id} as {new_status}",
                )
                return draft
        raise KeyError(f"Action not found: {action_id}")

    def mark_sent(
        self,
        action_id: str,
        provider: str,
        provider_message_id: str,
        dry_run: bool = False,
    ) -> ActionDraft:
        drafts = self._load_queue()
        for draft in drafts:
            if draft.action_id == action_id:
                if draft.status != "approved":
                    raise PermissionError(
                        f"Cannot mark {action_id} sent from status '{draft.status}'."
                    )
                draft.status = "sent"
                draft.provider_message_id = provider_message_id
                draft.updated_at = utc_now_iso()
                self._save_queue(drafts)
                mode = "dry-run" if dry_run else "live"
                self.log_event(
                    event="draft_sent",
                    action_id=draft.action_id,
                    merchant=draft.merchant,
                    detail=f"Sent via {provider} ({mode}) to {draft.target_email} [msg_id={provider_message_id}]",
                )
                return draft
        raise KeyError(f"Action not found: {action_id}")
