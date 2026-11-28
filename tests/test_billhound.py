"""Unit tests for BillHound."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from billhound.detector import detect_subscriptions, load_transactions_csv, normalize_merchant
from billhound.negotiator import draft_action
from billhound.store import StateStore

SAMPLE_CSV = Path(__file__).resolve().parents[1] / "examples" / "sample_transactions.csv"


class TestBillHound(unittest.TestCase):
    def test_normalize_merchant(self) -> None:
        self.assertEqual(normalize_merchant("FiberNet ISP #4821"), "FiberNet ISP")
        self.assertEqual(normalize_merchant("StreamFlix *SUB"), "StreamFlix")

    def test_detect_subscriptions_and_price_hikes(self) -> None:
        txs = load_transactions_csv(SAMPLE_CSV)
        subs = {s.merchant: s for s in detect_subscriptions(txs)}

        self.assertIn("FiberNet ISP", subs)
        self.assertIn("StreamFlix", subs)
        self.assertIn("CloudNote Pro", subs)
        self.assertNotIn("Corner Coffee", subs)

        self.assertIn("price_hike", subs["FiberNet ISP"].flags)
        self.assertGreater(subs["FiberNet ISP"].price_change_pct, 30.0)
        self.assertIn("price_hike", subs["StreamFlix"].flags)
        self.assertIn("possible_duplicate", subs["CloudNote Pro"].flags)

    def test_draft_and_approval_workflow(self) -> None:
        txs = load_transactions_csv(SAMPLE_CSV)
        subs = {s.merchant: s for s in detect_subscriptions(txs)}
        draft = draft_action(subs["FiberNet ISP"], action_type="negotiate", use_llm=False)

        self.assertEqual(draft.status, "pending_approval")
        self.assertIn("FiberNet ISP", draft.subject)
        self.assertIn("65.00", draft.body)
        self.assertIn("84.99", draft.body)

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp))
            store.add_draft(draft)
            pending = store.list_drafts(status="pending_approval")
            self.assertEqual(len(pending), 1)

            approved = store.update_status(draft.action_id, "approved", note="Looks good")
            self.assertEqual(approved.status, "approved")
            self.assertEqual(len(store.list_drafts(status="pending_approval")), 0)

            audit_lines = store.audit_path.read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(audit_lines), 2)


if __name__ == "__main__":
    unittest.main()
