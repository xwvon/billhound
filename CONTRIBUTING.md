# Contributing to BillHound

Thanks for your interest in contributing!

## Development Setup

```bash
git clone https://github.com/xwvon/billhound.git
cd billhound
PYTHONPATH=src python -m unittest discover -s tests -v
```

## Architecture & Invariants
1. **Zero required runtime dependencies** in core modules (`detector`, `email_ingest`, `negotiator`, `sender`, `bank_sync`, `workflows`, `store`). Optional extras (like `playwright`) are imported lazily.
2. **Strict Human-in-the-Loop (HITL):** Outbound senders MUST refuse any draft whose status is not `"approved"`.
3. **Never bypass auth or anti-bot gates:** Portal automation MUST pause and emit a `HandoffRequest` on sign-in, 2FA/OTP, CAPTCHA, or final cancellation confirmation.
4. **Never log secrets** (passwords, API keys, bank tokens, or raw account numbers) in state files or `audit.jsonl`.

## Good First Contributions
- Additional bank CSV presets in `detector.py` (Monzo, Revolut, Capital One, BoA).
- Community portal cancellation playbooks in `examples/playbooks/`.
- Additional retention-offer parsing rules (annual credits, waived installation fees, tiered downgrades).
- Voice-call negotiation adapter (Phase 5 idea: Twilio + LiveKit/Vapi).
