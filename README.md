# BillHound

An open-source, local-first **agentic subscription & bill negotiator** with human-in-the-loop approvals, email/bank ingestion, durable multi-turn negotiation workflows, web-portal cancellation handoffs, and an immutable audit log.

## Why BillHound?
Recurring bills quietly creep up every year. BillHound monitors your transactions and billing emails, flags price hikes, duplicate charges, and expiring trials, drafts tailored retention or cancellation emails, manages multi-turn follow-ups, and runs portal cancellation playbooks—while guaranteeing **no outbound email, contract acceptance, or final cancellation happens without your explicit approval**.

## Roadmap (All 4 Phases Implemented)
- [x] **Phase 1:** CSV & JSON ingestion (with Chase/Amex/Wise presets), price-hike & duplicate detection, LLM/template email drafting, CLI approval queue & immutable audit log.
- [x] **Phase 2:** `.eml` & live IMAP receipt/price-change ingestion (`email_ingest.py`) + HITL-enforced Dry-Run / SMTP / Resend outbound sender (`sender.py`).
- [x] **Phase 3:** Plaid & Teller bank sync with incremental cursor persistence (`bank_sync.py`) + durable multi-turn negotiation threads with offer parsing, timers, and Inngest/Temporal event export (`workflows.py`).
- [x] **Phase 4:** Declarative Playwright / CDP (Browserbase, Steel) portal cancellation runner with strict pause/resume human handoffs for sign-in, 2FA, CAPTCHA, and final confirmation (`portal.py`).

## Architecture

```text
  CSV / JSON / Bank Sync (Plaid, Teller)   +   Email / IMAP Notices (.eml, Gmail)
                      │                                      │
                      └──────────────────┬───────────────────┘
                                         ▼
                                   detector.py
                     (cadence, price hikes, duplicates, trials)
                                         │
                                         ▼
                        negotiator.py  ◀──▶  workflows.py
                     (LLM/template drafts)   (multi-turn state, offers, timers)
                                         │
                                         ▼
                                     store.py
                 (HITL approval queue + append-only audit.jsonl)
                                         │
                        ┌────────────────┴────────────────┐
                        ▼                                 ▼
                   sender.py                          portal.py
           (Dry-Run / SMTP / Resend;           (Playwright / CDP / Simulated;
            enforces status=approved)          strict 2FA & CAPTCHA handoffs)
```

## Quickstart (Zero Required Dependencies)

All four phases run locally on Python 3.11+ with zero external dependencies (Playwright is optional for live browser runs).

### Phase 1: Scan & Draft
```bash
PYTHONPATH=src python -m billhound scan examples/sample_transactions.csv
PYTHONPATH=src python -m billhound draft examples/sample_transactions.csv --only-hikes --no-llm --name "Alex Rivera"
PYTHONPATH=src python -m billhound queue --verbose
PYTHONPATH=src python -m billhound approve <action_id>
```

### Phase 2: Ingest Billing Emails & Dispatch Approved Drafts
```bash
# Parse .eml renewal / price-hike / trial notices (and optionally queue drafts)
PYTHONPATH=src python -m billhound ingest-email examples/emails --draft --no-llm

# Or fetch directly from an IMAP mailbox (set BILLHOUND_IMAP_USER & BILLHOUND_IMAP_PASSWORD)
PYTHONPATH=src python -m billhound ingest-email --imap --limit 20

# Dispatch ONLY explicitly approved actions (dry-run by default; supports smtp & resend)
PYTHONPATH=src python -m billhound send --provider dry-run
```

### Phase 3: Bank Sync & Durable Multi-Turn Negotiations
```bash
# Sync transactions via offline Plaid fixture (or --provider plaid / teller)
PYTHONPATH=src python -m billhound sync-bank --provider mock --fixture examples/sample_plaid_sync.json

# Start a durable negotiation thread, approve & send, then ingest a provider reply
PYTHONPATH=src python -m billhound thread start examples/sample_transactions.csv --merchant "FiberNet" --no-llm
PYTHONPATH=src python -m billhound approve <action_id>
PYTHONPATH=src python -m billhound send --provider dry-run
PYTHONPATH=src python -m billhound thread reply <thread_id> --body "We can offer $65.00/mo for 12 months."
PYTHONPATH=src python -m billhound thread decide <thread_id> --decision accept

# Advance durable follow-up timers (run via cron / Inngest / Temporal)
PYTHONPATH=src python -m billhound thread tick
```

### Phase 4: Portal Cancellation Playbook with 2FA / CAPTCHA Handoff
```bash
# Run a cancellation playbook (pauses automatically on sign-in, 2FA, CAPTCHA, or final confirm)
PYTHONPATH=src python -m billhound portal run examples/playbooks/streamflix_cancel.json

# Inspect waiting human handoffs & resume once completed
PYTHONPATH=src python -m billhound portal handoffs --status waiting
PYTHONPATH=src python -m billhound portal resolve <handoff_id> --note "Signed in and passed 2FA"

# Inspect the immutable audit log
PYTHONPATH=src python -m billhound audit
```

## Optional Live Integrations (Environment Variables)

| Feature | Environment Variables |
| --- | --- |
| LLM Drafting | `OPENAI_API_KEY` (or `BILLHOUND_LLM_API_KEY`), `BILLHOUND_LLM_BASE_URL`, `BILLHOUND_LLM_MODEL` |
| IMAP Ingestion | `BILLHOUND_IMAP_HOST`, `BILLHOUND_IMAP_USER`, `BILLHOUND_IMAP_PASSWORD` |
| SMTP Sending | `BILLHOUND_SMTP_HOST`, `BILLHOUND_SMTP_PORT`, `BILLHOUND_SMTP_USER`, `BILLHOUND_SMTP_PASSWORD`, `BILLHOUND_FROM_EMAIL` |
| Resend API | `RESEND_API_KEY`, `BILLHOUND_FROM_EMAIL` |
| Plaid Sync | `PLAID_CLIENT_ID`, `PLAID_SECRET`, `PLAID_ACCESS_TOKEN`, `PLAID_ENV` (`sandbox`/`development`/`production`) |
| Teller Sync | `TELLER_ACCESS_TOKEN`, `TELLER_ACCOUNT_ID`, `TELLER_CERT_PATH`, `TELLER_KEY_PATH` |
| Live Playwright / CDP | Install `pip install 'billhound[browser]' && playwright install chromium`; optionally set `BILLHOUND_CDP_URL` for Browserbase/Steel |

## Running Tests

```bash
PYTHONPATH=src python -m unittest discover -s tests -v
```

## License
MIT
