"""Phase 4 tests: Portal cancellation playbooks, 2FA/CAPTCHA handoffs, and end-to-end CLI."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from billhound.cli import main as cli_main
from billhound.portal import PortalRunner
from billhound.store import StateStore

EXAMPLES_DIR = Path(__file__).resolve().parents[1] / "examples"


class TestPortalAndCLI(unittest.TestCase):
    def test_portal_pause_resume_lifecycle(self) -> None:
        playbook = EXAMPLES_DIR / "playbooks" / "streamflix_cancel.json"
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp))
            runner = PortalRunner(store)

            # 1. Start session -> pauses at sign_in gate
            session, ho1 = runner.start_session(playbook)
            self.assertEqual(session.status, "waiting_for_human")
            self.assertIsNotNone(ho1)
            assert ho1 is not None
            self.assertEqual(ho1.kind, "sign_in")
            self.assertTrue(Path(ho1.screenshot_path or "").exists())

            # 2. Resolve sign_in -> advances and pauses at final_confirm gate
            session, ho2 = runner.resolve_handoff(ho1.handoff_id, note="Signed in with 2FA")
            self.assertEqual(session.status, "waiting_for_human")
            self.assertIsNotNone(ho2)
            assert ho2 is not None
            self.assertEqual(ho2.kind, "final_confirm")

            # 3. Resolve final_confirm -> completes session
            session, ho3 = runner.resolve_handoff(ho2.handoff_id, note="Approved final cancel")
            self.assertIsNone(ho3)
            self.assertEqual(session.status, "completed")
            self.assertGreaterEqual(len(session.artifacts), 3)

            events = [e.event for e in store.read_audit_log()]
            self.assertIn("portal_handoff_requested", events)
            self.assertIn("portal_handoff_resolved", events)
            self.assertIn("portal_session_completed", events)

    def test_portal_handoff_cancel(self) -> None:
        playbook = EXAMPLES_DIR / "playbooks" / "streamflix_cancel.json"
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp))
            runner = PortalRunner(store)
            _, ho1 = runner.start_session(playbook)
            assert ho1 is not None
            session, next_ho = runner.resolve_handoff(ho1.handoff_id, note="Changed mind", cancel=True)
            self.assertIsNone(next_ho)
            self.assertEqual(session.status, "cancelled")

    def test_cli_end_to_end_across_all_phases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            def run_cli(*args: str) -> tuple[int, str]:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cli_main(["--state-dir", tmp, *args])
                return rc, buf.getvalue()

            # Phase 1: scan
            rc, out = run_cli("scan", str(EXAMPLES_DIR / "sample_transactions.csv"))
            self.assertEqual(rc, 0)
            self.assertIn("FiberNet ISP", out)

            # Phase 2: ingest-email with --draft
            rc, out = run_cli("ingest-email", str(EXAMPLES_DIR / "emails"), "--draft", "--no-llm")
            self.assertEqual(rc, 0)
            self.assertIn("price_increase", out)

            # Phase 3: sync-bank (mock) + thread start -> approve -> send -> reply -> decide
            rc, out = run_cli("sync-bank", "--provider", "mock", "--fixture", str(EXAMPLES_DIR / "sample_plaid_sync.json"))
            self.assertEqual(rc, 0)
            self.assertIn("MusicWave Plus", out)

            rc, _ = run_cli(
                "thread", "start", str(EXAMPLES_DIR / "sample_transactions.csv"),
                "--merchant", "FiberNet", "--no-llm",
            )
            self.assertEqual(rc, 0)

            rc, threads_json = run_cli("thread", "list", "--json")
            self.assertEqual(rc, 0)
            threads = json.loads(threads_json)
            thread_id = threads[0]["thread_id"]
            action_id = threads[0]["messages"][0]["action_id"]

            self.assertEqual(run_cli("approve", action_id)[0], 0)
            rc, send_out = run_cli("send", "--provider", "dry-run", "--action-id", action_id)
            self.assertEqual(rc, 0)
            self.assertIn("DRY-RUN", send_out)

            rc, reply_out = run_cli(
                "thread", "reply", thread_id,
                "--body", "We can reduce your rate to $65.00/mo for 12 months.",
            )
            self.assertEqual(rc, 0)
            self.assertIn("offer_received_needs_approval", reply_out)

            rc, dec_out = run_cli("thread", "decide", thread_id, "--decision", "accept")
            self.assertEqual(rc, 0)
            self.assertIn("state=accepted", dec_out)

            # Phase 4: portal run + handoffs + resolve
            rc, _ = run_cli("portal", "run", str(EXAMPLES_DIR / "playbooks" / "streamflix_cancel.json"))
            self.assertEqual(rc, 0)
            rc, ho_json = run_cli("portal", "handoffs", "--status", "waiting", "--json")
            self.assertEqual(rc, 0)
            ho_id = json.loads(ho_json)[0]["handoff_id"]
            rc, res_out = run_cli("portal", "resolve", ho_id, "--note", "Logged in")
            self.assertEqual(rc, 0)
            self.assertIn("NEXT HANDOFF REQUIRED", res_out)

            # Audit log
            rc, audit_out = run_cli("audit", "--limit", "50")
            self.assertEqual(rc, 0)
            self.assertIn("bank_synced", audit_out)
            self.assertIn("draft_sent", audit_out)
            self.assertIn("portal_handoff_resolved", audit_out)


if __name__ == "__main__":
    unittest.main()
