"""Phase 2 tests: Email ingestion and HITL-enforced outbound sending."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from billhound.detector import detect_subscriptions, load_transactions
from billhound.email_ingest import ingest_eml_path, notice_to_subscription
from billhound.negotiator import draft_action
from billhound.sender import DryRunSender, dispatch_approved
from billhound.store import StateStore

EXAMPLES_DIR = Path(__file__).resolve().parents[1] / "examples"


class TestEmailAndSender(unittest.TestCase):
    def test_ingest_eml_notices(self) -> None:
        notices = ingest_eml_path(EXAMPLES_DIR / "emails")
        by_type = {n.notice_type: n for n in notices}

        self.assertIn("price_increase", by_type)
        hike = by_type["price_increase"]
        self.assertEqual(hike.merchant, "StreamFlix")
        self.assertEqual(hike.previous_amount, 15.49)
        self.assertEqual(hike.current_amount, 19.99)
        self.assertEqual(hike.effective_date, "2026-12-12")

        sub = notice_to_subscription(hike)
        self.assertIn("price_hike", sub.flags)
        self.assertGreater(sub.price_change_pct, 25.0)

        self.assertIn("trial_ending", by_type)
        trial = by_type["trial_ending"]
        self.assertEqual(trial.merchant, "DesignCloud")
        self.assertEqual(trial.current_amount, 29.0)
        self.assertEqual(trial.effective_date, "2026-12-01")

    def test_sender_enforces_hitl_approval(self) -> None:
        txs = load_transactions(EXAMPLES_DIR / "sample_transactions.csv")
        subs = {s.merchant: s for s in detect_subscriptions(txs)}
        draft = draft_action(subs["StreamFlix"], action_type="negotiate", use_llm=False)

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp))
            store.add_draft(draft)
            sender = DryRunSender()

            # Unapproved draft MUST be refused
            with self.assertRaises(PermissionError):
                dispatch_approved(store, sender, action_id=draft.action_id)

            # Batch dispatch skips pending drafts
            self.assertEqual(dispatch_approved(store, sender), [])

            # Once explicitly approved, dispatch succeeds and marks sent
            store.update_status(draft.action_id, "approved")
            results = dispatch_approved(store, sender, action_id=draft.action_id)
            self.assertEqual(len(results), 1)
            self.assertTrue(results[0].dry_run)

            updated = store.get_draft(draft.action_id)
            self.assertEqual(updated.status, "sent")
            self.assertIsNotNone(updated.provider_message_id)

            events = [e.event for e in store.read_audit_log()]
            self.assertIn("draft_sent", events)


if __name__ == "__main__":
    unittest.main()
