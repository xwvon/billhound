"""Phase 3 tests: Bank sync adapters, CSV presets, and durable multi-turn workflows."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from billhound.bank_sync import (
    CursorStore,
    MockBankAdapter,
    normalize_teller_transactions,
)
from billhound.detector import detect_subscriptions, load_transactions_csv
from billhound.sender import DryRunSender, dispatch_approved
from billhound.store import StateStore
from billhound.workflows import WorkflowEngine, export_inngest_event, parse_retention_offer

EXAMPLES_DIR = Path(__file__).resolve().parents[1] / "examples"


class TestBankSyncAndWorkflows(unittest.TestCase):
    def test_chase_csv_preset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "chase.csv"
            csv_path.write_text(
                "Transaction Date,Post Date,Description,Category,Type,Amount\n"
                "09/01/2026,09/02/2026,CLOUDSTORAGE PRO,Bills,Sale,-9.99\n"
                "10/01/2026,10/02/2026,CLOUDSTORAGE PRO,Bills,Sale,-9.99\n"
                "11/01/2026,11/02/2026,CLOUDSTORAGE PRO,Bills,Sale,-12.99\n",
                encoding="utf-8",
            )
            txs = load_transactions_csv(csv_path, preset="chase")
            subs = detect_subscriptions(txs)
            self.assertEqual(len(subs), 1)
            self.assertEqual(subs[0].merchant, "CLOUDSTORAGE PRO")
            self.assertIn("price_hike", subs[0].flags)

    def test_mock_plaid_sync_and_cursor(self) -> None:
        adapter = MockBankAdapter(EXAMPLES_DIR / "sample_plaid_sync.json")
        res = adapter.sync()
        # Refund (-2.0) should be excluded, leaving 5 outflows
        self.assertEqual(len(res.transactions), 5)
        subs = {s.merchant: s for s in detect_subscriptions(res.transactions)}
        self.assertIn("FiberNet ISP", subs)
        self.assertIn("MusicWave Plus", subs)
        self.assertIn("price_hike", subs["FiberNet ISP"].flags)
        self.assertIn("price_hike", subs["MusicWave Plus"].flags)

        with tempfile.TemporaryDirectory() as tmp:
            cursors = CursorStore(Path(tmp))
            self.assertIsNone(cursors.get("mock"))
            cursors.set("mock", res.next_cursor)
            self.assertEqual(cursors.get("mock"), "plaid-cursor-2026-11-28")

    def test_teller_normalization(self) -> None:
        records = [
            {
                "id": "txn_1",
                "date": "2026-10-01",
                "description": "GymClub Monthly",
                "amount": "-45.00",
                "type": "card_payment",
                "details": {"category": "health", "counterparty": {"name": "GymClub"}},
            },
            {
                "id": "txn_2",
                "date": "2026-11-01",
                "description": "GymClub Monthly",
                "amount": "-55.00",
                "type": "card_payment",
                "details": {"category": "health", "counterparty": {"name": "GymClub"}},
            },
        ]
        txs = normalize_teller_transactions(records)
        subs = detect_subscriptions(txs)
        self.assertEqual(len(subs), 1)
        self.assertIn("price_hike", subs[0].flags)

    def test_parse_retention_offers(self) -> None:
        dollar_offer = parse_retention_offer("We can offer $65.00/mo for 12 months.", 84.99, "USD")
        self.assertIsNotNone(dollar_offer)
        assert dollar_offer is not None
        self.assertFalse(dollar_offer.rejected)
        self.assertEqual(dollar_offer.offered_amount, 65.0)
        self.assertAlmostEqual(dollar_offer.annual_savings, 239.88, places=2)

        pct_offer = parse_retention_offer("We can apply 20% off for 6 months.", 100.0, "USD")
        self.assertIsNotNone(pct_offer)
        assert pct_offer is not None
        self.assertEqual(pct_offer.offered_amount, 80.0)
        self.assertEqual(pct_offer.annual_savings, 120.0)

        rej = parse_retention_offer("Sorry, we are unable to offer any discounts right now.", 84.99, "USD")
        self.assertIsNotNone(rej)
        assert rej is not None
        self.assertTrue(rej.rejected)

    def test_durable_thread_offer_and_timers(self) -> None:
        res = MockBankAdapter(EXAMPLES_DIR / "sample_plaid_sync.json").sync()
        subs = {s.merchant: s for s in detect_subscriptions(res.transactions)}

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp))
            engine = WorkflowEngine(store)

            # 1. Start thread & approve/send initial message
            thread, draft = engine.start_thread(subs["FiberNet ISP"], use_llm=False)
            self.assertEqual(thread.state, "awaiting_send_approval")
            store.update_status(draft.action_id, "approved")
            dispatch_approved(store, DryRunSender(), action_id=draft.action_id)
            t0 = datetime(2026, 11, 28, 10, 0, tzinfo=timezone.utc)
            thread = engine.mark_outbound_sent(thread.thread_id, follow_up_hours=72, now=t0)
            self.assertEqual(thread.state, "sent_awaiting_reply")

            # 2. Tick before 72h -> nothing queued
            self.assertEqual(engine.tick_timers(now=t0 + timedelta(hours=24)), [])

            # 3. Tick after 72h -> follow-up #1 queued
            queued = engine.tick_timers(now=t0 + timedelta(hours=73))
            self.assertEqual(len(queued), 1)
            self.assertIn("Follow-up #1", queued[0].subject)

            # 4. Ingest a provider offer -> pauses for human decision
            thread, offer, _ = engine.ingest_reply(
                thread.thread_id,
                sender="retention@fibernet.com",
                subject="Re: Loyalty discount",
                body="Good news! We can lock in $65.00/mo for 12 months.",
            )
            self.assertEqual(thread.state, "offer_received_needs_approval")
            self.assertIsNotNone(offer)
            assert offer is not None
            self.assertEqual(offer.offered_amount, 65.0)

            # 5. Human accepts offer -> queues confirmation email
            thread, accept_draft = engine.decide_offer(thread.thread_id, "accept")
            self.assertEqual(thread.state, "accepted")
            self.assertEqual(accept_draft.status, "pending_approval")

            evt = export_inngest_event("offer.accepted", {"thread_id": thread.thread_id})
            self.assertEqual(evt["name"], "billhound/offer.accepted")


if __name__ == "__main__":
    unittest.main()
