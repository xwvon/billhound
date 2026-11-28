"""Command-line interface for BillHound (Phases 1-4)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .bank_sync import CursorStore, MockBankAdapter, PlaidAdapter, TellerAdapter
from .detector import BANK_CSV_PRESETS, detect_subscriptions, load_transactions
from .email_ingest import ingest_eml_path, ingest_imap_mailbox, notice_to_subscription
from .negotiator import draft_action
from .portal import PlaywrightDriver, PortalRunner, SimulatedBrowserDriver
from .sender import build_sender, dispatch_approved
from .store import StateStore
from .workflows import WorkflowEngine


def _print_subscriptions(subs: list, as_json: bool) -> None:
    if as_json:
        print(json.dumps([s.to_dict() for s in subs], indent=2))
        return
    if not subs:
        print("No recurring subscriptions detected.")
        return
    print(f"Detected {len(subs)} recurring subscription(s):\n")
    for sub in subs:
        flag_str = f"  [{', '.join(sub.flags)}]" if sub.flags else ""
        change = (
            f" ({sub.price_change_pct:+.1f}%)"
            if sub.previous_amount is not None and sub.price_change_pct != 0
            else ""
        )
        print(
            f"- {sub.merchant:22s} {sub.cadence:8s} "
            f"{sub.currency} {sub.current_amount:7.2f}{change}{flag_str}"
        )


def _cmd_scan(args: argparse.Namespace) -> int:
    txs = load_transactions(Path(args.input), preset=args.preset)
    subs = detect_subscriptions(txs, price_hike_threshold_pct=args.threshold)
    _print_subscriptions(subs, args.json)
    return 0


def _cmd_ingest_email(args: argparse.Namespace) -> int:
    store = StateStore(Path(args.state_dir))
    if args.imap:
        notices = ingest_imap_mailbox(
            host=args.imap_host,
            folder=args.folder,
            limit=args.limit,
        )
    elif args.path:
        notices = ingest_eml_path(Path(args.path))
    else:
        print("Provide either a path to .eml file(s) or --imap.", file=sys.stderr)
        return 2

    if args.draft:
        for notice in notices:
            if notice.notice_type in {"price_increase", "trial_ending", "renewal_notice"}:
                sub = notice_to_subscription(notice)
                action = "cancel" if notice.notice_type == "trial_ending" else "negotiate"
                draft = draft_action(
                    sub=sub,
                    action_type=action,
                    customer_name=args.name,
                    use_llm=not args.no_llm,
                )
                store.add_draft(draft)

    if args.json:
        print(json.dumps([n.to_dict() for n in notices], indent=2))
        return 0

    if not notices:
        print("No email notices found.")
        return 0

    print(f"Parsed {len(notices)} email notice(s):\n")
    for n in notices:
        amt = f"{n.currency} {n.current_amount:.2f}" if n.current_amount is not None else "n/a"
        prev = f" (was {n.currency} {n.previous_amount:.2f})" if n.previous_amount is not None else ""
        eff = f" | effective {n.effective_date}" if n.effective_date else ""
        print(f"- [{n.notice_type:14s}] {n.merchant:18s} {amt}{prev}{eff}")
    return 0


def _cmd_sync_bank(args: argparse.Namespace) -> int:
    state_dir = Path(args.state_dir)
    cursors = CursorStore(state_dir)
    cursor = None if args.reset_cursor else cursors.get(args.provider)

    if args.provider == "mock":
        if not args.fixture:
            print("--fixture is required when using --provider mock.", file=sys.stderr)
            return 2
        adapter = MockBankAdapter(Path(args.fixture))
    elif args.provider == "plaid":
        adapter = PlaidAdapter()
    elif args.provider == "teller":
        adapter = TellerAdapter()
    else:
        print(f"Unknown bank provider: {args.provider}", file=sys.stderr)
        return 2

    result = adapter.sync(cursor=cursor)
    if result.next_cursor:
        cursors.set(args.provider, result.next_cursor)

    store = StateStore(state_dir)
    store.log_event(
        event="bank_synced",
        detail=f"Synced {len(result.transactions)} transactions via {result.provider} (cursor={result.next_cursor})",
    )

    subs = detect_subscriptions(result.transactions, price_hike_threshold_pct=args.threshold)
    _print_subscriptions(subs, args.json)
    return 0


def _cmd_draft(args: argparse.Namespace) -> int:
    txs = load_transactions(Path(args.input), preset=args.preset)
    subs = detect_subscriptions(txs, price_hike_threshold_pct=args.threshold)
    store = StateStore(Path(args.state_dir))

    targets = subs
    if args.merchant:
        needle = args.merchant.lower()
        targets = [s for s in subs if needle in s.merchant.lower()]
    elif args.only_hikes:
        targets = [s for s in subs if "price_hike" in s.flags]

    if not targets:
        print("No matching subscriptions found to draft actions for.")
        return 0

    for sub in targets:
        draft = draft_action(
            sub=sub,
            action_type=args.action,
            customer_name=args.name,
            use_llm=not args.no_llm,
        )
        store.add_draft(draft)
        print(
            f"Queued [{draft.action_id}] {draft.action_type.upper()} -> "
            f"{draft.merchant} ({draft.target_email})"
        )
        print(f"  Subject: {draft.subject}\n")
    return 0


def _cmd_queue(args: argparse.Namespace) -> int:
    store = StateStore(Path(args.state_dir))
    drafts = store.list_drafts(status=args.status)
    if args.json:
        print(json.dumps([d.to_dict() for d in drafts], indent=2))
        return 0

    if not drafts:
        print("Approval queue is empty.")
        return 0

    for d in drafts:
        thr = f" [thread:{d.thread_id}]" if d.thread_id else ""
        print(
            f"[{d.action_id}] {d.status:16s} | {d.action_type:9s} | "
            f"{d.merchant} ({d.currency} {d.current_amount:.2f}) -> {d.target_email}{thr}"
        )
        if args.verbose:
            print(f"  Subject: {d.subject}")
            for line in d.body.splitlines():
                print(f"  | {line}")
            print()
    return 0


def _cmd_decide(args: argparse.Namespace, new_status: str) -> int:
    store = StateStore(Path(args.state_dir))
    try:
        draft = store.update_status(args.action_id, new_status, note=args.note or "")
    except KeyError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"Action {draft.action_id} ({draft.merchant}) marked as {draft.status}.")
    return 0


def _cmd_send(args: argparse.Namespace) -> int:
    store = StateStore(Path(args.state_dir))
    engine = WorkflowEngine(store)
    sender = build_sender(args.provider)
    try:
        results = dispatch_approved(store, sender, action_id=args.action_id)
    except (KeyError, PermissionError, ValueError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1

    if not results:
        print("No approved drafts ready to send.")
        return 0

    for r in results:
        draft = store.get_draft(r.action_id)
        if draft.thread_id:
            engine.mark_outbound_sent(draft.thread_id, follow_up_hours=args.follow_up_hours)
        mode = "DRY-RUN" if r.dry_run else "SENT"
        print(f"[{mode}] {r.action_id} -> {r.recipient} via {r.provider} (id={r.provider_message_id})")
    return 0


def _cmd_thread(args: argparse.Namespace) -> int:
    store = StateStore(Path(args.state_dir))
    engine = WorkflowEngine(store)

    if args.thread_cmd == "start":
        txs = load_transactions(Path(args.input), preset=args.preset)
        subs = detect_subscriptions(txs)
        needle = args.merchant.lower()
        sub = next((s for s in subs if needle in s.merchant.lower()), None)
        if sub is None:
            print(f"No recurring subscription matching '{args.merchant}'.", file=sys.stderr)
            return 1
        thread, draft = engine.start_thread(
            sub=sub,
            action_type=args.action,
            customer_name=args.name,
            target_amount=args.target_amount,
            use_llm=not args.no_llm,
        )
        print(f"Started thread [{thread.thread_id}] for {thread.merchant} (state={thread.state})")
        print(f"Queued initial draft [{draft.action_id}] for approval.")
        return 0

    if args.thread_cmd == "list":
        threads = engine.list_threads(state=args.state)
        if args.json:
            print(json.dumps([t.to_dict() for t in threads], indent=2))
            return 0
        if not threads:
            print("No negotiation threads found.")
            return 0
        for t in threads:
            offer_note = f" | latest offer: {t.offers[-1].summary}" if t.offers else ""
            print(f"[{t.thread_id}] {t.state:28s} | {t.merchant} ({t.currency} {t.current_amount:.2f}){offer_note}")
        return 0

    if args.thread_cmd == "reply":
        body = Path(args.body_file).read_text(encoding="utf-8") if args.body_file else args.body
        if not body:
            print("Provide --body or --body-file.", file=sys.stderr)
            return 2
        thread, offer, queued = engine.ingest_reply(
            thread_id=args.thread_id,
            sender=args.sender,
            subject=args.subject,
            body=body,
            customer_name=args.name,
        )
        print(f"Updated thread [{thread.thread_id}] -> state={thread.state}")
        if offer:
            print(f"  Parsed offer: {offer.summary}")
        if queued:
            print(f"  Queued follow-up draft [{queued.action_id}] for approval.")
        return 0

    if args.thread_cmd == "decide":
        thread, draft = engine.decide_offer(
            thread_id=args.thread_id,
            decision=args.decision,
            customer_name=args.name,
            counter_amount=args.counter_amount,
        )
        print(f"Thread [{thread.thread_id}] -> state={thread.state}; queued draft [{draft.action_id}].")
        return 0

    if args.thread_cmd == "tick":
        queued = engine.tick_timers(customer_name=args.name)
        print(f"Timer tick complete: queued {len(queued)} follow-up/escalation draft(s).")
        for d in queued:
            print(f"  - [{d.action_id}] {d.action_type.upper()} {d.merchant}: {d.subject}")
        return 0

    return 2


def _cmd_portal(args: argparse.Namespace) -> int:
    store = StateStore(Path(args.state_dir))
    runner = PortalRunner(store)

    if args.portal_cmd == "run":
        driver = (
            PlaywrightDriver(cdp_url=args.cdp_url, headless=not args.headed)
            if args.driver == "playwright"
            else SimulatedBrowserDriver()
        )
        session, handoff = runner.start_session(Path(args.playbook), driver=driver)
        print(f"Portal session [{session.session_id}] ({session.merchant}) -> status={session.status}")
        if handoff:
            print(f"  HUMAN HANDOFF REQUIRED [{handoff.handoff_id}] ({handoff.kind}):")
            print(f"  Instruction: {handoff.instruction}")
            print(f"  Resolve with: billhound portal resolve {handoff.handoff_id} --note \"Done\"")
        return 0

    if args.portal_cmd == "handoffs":
        items = runner.list_handoffs(status=args.status)
        if args.json:
            print(json.dumps([h.to_dict() for h in items], indent=2))
            return 0
        if not items:
            print("No portal handoffs found.")
            return 0
        for h in items:
            print(f"[{h.handoff_id}] {h.status:10s} | {h.kind:13s} | {h.merchant} | {h.instruction}")
        return 0

    if args.portal_cmd == "resolve":
        driver = (
            PlaywrightDriver(cdp_url=args.cdp_url, headless=not args.headed)
            if args.driver == "playwright"
            else SimulatedBrowserDriver()
        )
        session, next_handoff = runner.resolve_handoff(
            handoff_id=args.handoff_id,
            note=args.note,
            cancel=args.cancel,
            driver=driver,
        )
        print(f"Portal session [{session.session_id}] ({session.merchant}) -> status={session.status}")
        if next_handoff:
            print(f"  NEXT HANDOFF REQUIRED [{next_handoff.handoff_id}] ({next_handoff.kind}):")
            print(f"  Instruction: {next_handoff.instruction}")
        return 0

    return 2


def _cmd_audit(args: argparse.Namespace) -> int:
    store = StateStore(Path(args.state_dir))
    entries = store.read_audit_log(limit=args.limit)
    if args.json:
        print(json.dumps([e.to_dict() for e in entries], indent=2))
        return 0
    if not entries:
        print("Audit log is empty.")
        return 0
    for e in entries:
        merch = f" [{e.merchant}]" if e.merchant else ""
        print(f"{e.timestamp} | {e.event:30s}{merch} | {e.detail}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="billhound",
        description="Open-source agentic subscription & bill negotiator.",
    )
    parser.add_argument(
        "--state-dir",
        default=".billhound",
        help="Directory for approval queue, threads, handoffs, and audit log (default: .billhound)",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # Phase 1: scan & draft
    scan = subparsers.add_parser("scan", help="Scan a CSV or JSON file of transactions for subscriptions & price hikes")
    scan.add_argument("input", help="Path to transactions CSV or JSON")
    scan.add_argument("--preset", choices=sorted(BANK_CSV_PRESETS), default="generic", help="Bank CSV column preset")
    scan.add_argument("--threshold", type=float, default=5.0, help="Price hike threshold %% (default: 5.0)")
    scan.add_argument("--json", action="store_true", help="Output JSON")
    scan.set_defaults(func=_cmd_scan)

    draft = subparsers.add_parser("draft", help="Draft negotiation or cancellation emails into the approval queue")
    draft.add_argument("input", help="Path to transactions CSV or JSON")
    draft.add_argument("--preset", choices=sorted(BANK_CSV_PRESETS), default="generic")
    draft.add_argument("--action", choices=["negotiate", "cancel"], default="negotiate")
    draft.add_argument("--merchant", help="Filter to a specific merchant substring")
    draft.add_argument("--only-hikes", action="store_true", help="Only draft for subscriptions with price hikes")
    draft.add_argument("--threshold", type=float, default=5.0)
    draft.add_argument("--name", default="Account Holder")
    draft.add_argument("--no-llm", action="store_true")
    draft.set_defaults(func=_cmd_draft)

    queue = subparsers.add_parser("queue", help="List actions in the human-in-the-loop approval queue")
    queue.add_argument("--status", choices=["pending_approval", "approved", "rejected", "sent"])
    queue.add_argument("--verbose", "-v", action="store_true", help="Show full email body")
    queue.add_argument("--json", action="store_true")
    queue.set_defaults(func=_cmd_queue)

    approve = subparsers.add_parser("approve", help="Approve a queued action")
    approve.add_argument("action_id")
    approve.add_argument("--note", default="")
    approve.set_defaults(func=lambda a: _cmd_decide(a, "approved"))

    reject = subparsers.add_parser("reject", help="Reject a queued action")
    reject.add_argument("action_id")
    reject.add_argument("--note", default="")
    reject.set_defaults(func=lambda a: _cmd_decide(a, "rejected"))

    # Phase 2: email ingestion & outbound sending
    ingest = subparsers.add_parser("ingest-email", help="Ingest .eml receipts/notices or fetch via IMAP")
    ingest.add_argument("path", nargs="?", help="Path to a .eml file or directory of .eml files")
    ingest.add_argument("--imap", action="store_true", help="Fetch matching emails from IMAP mailbox")
    ingest.add_argument("--imap-host", help="Override BILLHOUND_IMAP_HOST")
    ingest.add_argument("--folder", default="INBOX")
    ingest.add_argument("--limit", type=int, default=20)
    ingest.add_argument("--draft", action="store_true", help="Automatically queue drafts for actionable notices")
    ingest.add_argument("--name", default="Account Holder")
    ingest.add_argument("--no-llm", action="store_true")
    ingest.add_argument("--json", action="store_true")
    ingest.set_defaults(func=_cmd_ingest_email)

    send = subparsers.add_parser("send", help="Send explicitly approved drafts via dry-run, SMTP, or Resend")
    send.add_argument("--provider", choices=["dry-run", "smtp", "resend"], default="dry-run")
    send.add_argument("--action-id", help="Send a single specific approved action ID")
    send.add_argument("--follow-up-hours", type=int, default=72, help="Durable follow-up timer for linked threads")
    send.set_defaults(func=_cmd_send)

    # Phase 3: bank sync & durable negotiation threads
    bank = subparsers.add_parser("sync-bank", help="Sync transactions from Plaid, Teller, or a local mock fixture")
    bank.add_argument("--provider", choices=["plaid", "teller", "mock"], default="mock")
    bank.add_argument("--fixture", help="Path to Plaid-shaped JSON fixture (for --provider mock)")
    bank.add_argument("--reset-cursor", action="store_true")
    bank.add_argument("--threshold", type=float, default=5.0)
    bank.add_argument("--json", action="store_true")
    bank.set_defaults(func=_cmd_sync_bank)

    thread = subparsers.add_parser("thread", help="Manage durable multi-turn negotiation threads")
    t_sub = thread.add_subparsers(dest="thread_cmd", required=True)

    t_start = t_sub.add_parser("start", help="Start a durable negotiation thread for a merchant")
    t_start.add_argument("input", help="Path to transactions CSV or JSON")
    t_start.add_argument("--merchant", required=True)
    t_start.add_argument("--preset", choices=sorted(BANK_CSV_PRESETS), default="generic")
    t_start.add_argument("--action", choices=["negotiate", "cancel"], default="negotiate")
    t_start.add_argument("--target-amount", type=float)
    t_start.add_argument("--name", default="Account Holder")
    t_start.add_argument("--no-llm", action="store_true")
    t_start.set_defaults(func=_cmd_thread)

    t_list = t_sub.add_parser("list", help="List durable negotiation threads")
    t_list.add_argument("--state")
    t_list.add_argument("--json", action="store_true")
    t_list.set_defaults(func=_cmd_thread)

    t_reply = t_sub.add_parser("reply", help="Ingest a provider reply into a negotiation thread")
    t_reply.add_argument("thread_id")
    t_reply.add_argument("--sender", default="support@provider.com")
    t_reply.add_argument("--subject", default="Re: Subscription inquiry")
    t_reply.add_argument("--body", default="")
    t_reply.add_argument("--body-file", help="Read reply body from a text file")
    t_reply.add_argument("--name", default="Account Holder")
    t_reply.set_defaults(func=_cmd_thread)

    t_decide = t_sub.add_parser("decide", help="Accept, counter, or cancel after receiving an offer")
    t_decide.add_argument("thread_id")
    t_decide.add_argument("--decision", choices=["accept", "counter", "cancel"], required=True)
    t_decide.add_argument("--counter-amount", type=float)
    t_decide.add_argument("--name", default="Account Holder")
    t_decide.set_defaults(func=_cmd_thread)

    t_tick = t_sub.add_parser("tick", help="Run durable timer sweep for overdue follow-ups")
    t_tick.add_argument("--name", default="Account Holder")
    t_tick.set_defaults(func=_cmd_thread)

    # Phase 4: portal cancellation with 2FA / CAPTCHA handoff
    portal = subparsers.add_parser("portal", help="Run web-portal cancellation playbooks with live 2FA/CAPTCHA handoffs")
    p_sub = portal.add_subparsers(dest="portal_cmd", required=True)

    p_run = p_sub.add_parser("run", help="Start a portal cancellation playbook")
    p_run.add_argument("playbook", help="Path to portal playbook JSON")
    p_run.add_argument("--driver", choices=["simulated", "playwright"], default="simulated")
    p_run.add_argument("--cdp-url", help="Optional remote CDP URL (Browserbase/Steel)")
    p_run.add_argument("--headed", action="store_true", help="Launch visible browser when using Playwright")
    p_run.set_defaults(func=_cmd_portal)

    p_ho = p_sub.add_parser("handoffs", help="List human-in-the-loop 2FA/CAPTCHA/confirm handoffs")
    p_ho.add_argument("--status", choices=["waiting", "resolved", "cancelled"])
    p_ho.add_argument("--json", action="store_true")
    p_ho.set_defaults(func=_cmd_portal)

    p_res = p_sub.add_parser("resolve", help="Resolve or cancel a waiting portal handoff and resume the session")
    p_res.add_argument("handoff_id")
    p_res.add_argument("--note", default="")
    p_res.add_argument("--cancel", action="store_true", help="Abort the cancellation session instead of resuming")
    p_res.add_argument("--driver", choices=["simulated", "playwright"], default="simulated")
    p_res.add_argument("--cdp-url")
    p_res.add_argument("--headed", action="store_true")
    p_res.set_defaults(func=_cmd_portal)

    # Audit log viewer
    audit = subparsers.add_parser("audit", help="Inspect the immutable audit log")
    audit.add_argument("--limit", type=int, default=50)
    audit.add_argument("--json", action="store_true")
    audit.set_defaults(func=_cmd_audit)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
