"""Negotiation and cancellation email drafting with optional LLM support."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
import uuid

from .models import ActionDraft, Subscription


def _default_support_email(merchant: str) -> str:
    slug = "".join(ch for ch in merchant.lower() if ch.isalnum())
    return f"support@{slug or 'provider'}.com"


def _template_draft(
    sub: Subscription,
    action_type: str,
    customer_name: str,
) -> tuple[str, str]:
    if action_type == "cancel":
        subject = f"Request to cancel my {sub.merchant} subscription"
        body = (
            f"Hello {sub.merchant} Support,\n\n"
            f"I would like to cancel my {sub.cadence} subscription (currently "
            f"{sub.currency} {sub.current_amount:.2f}) effective at the end of the "
            f"current billing cycle.\n\n"
            f"Please confirm the cancellation in writing and let me know if any "
            f"additional verification is needed.\n\n"
            f"Thank you,\n{customer_name}"
        )
        return subject, body

    prev_note = ""
    if sub.previous_amount is not None and sub.current_amount > sub.previous_amount:
        prev_note = (
            f" I noticed my {sub.cadence} rate increased from "
            f"{sub.currency} {sub.previous_amount:.2f} to "
            f"{sub.currency} {sub.current_amount:.2f} (+{sub.price_change_pct:.1f}%)."
        )

    subject = f"Loyalty discount / retention rate request for {sub.merchant}"
    body = (
        f"Hello {sub.merchant} Support,\n\n"
        f"I have been a {sub.merchant} customer since {sub.first_seen}.{prev_note} "
        f"I'm currently reviewing my recurring expenses and comparing alternatives.\n\n"
        f"Before I decide whether to cancel, are there any loyalty discounts, "
        f"promotional rates, or lower-tier plans you can apply to bring my bill "
        f"closer to my previous rate?\n\n"
        f"Thank you,\n{customer_name}"
    )
    return subject, body


def _llm_draft_openai_compatible(
    sub: Subscription,
    action_type: str,
    customer_name: str,
) -> tuple[str, str] | None:
    """Optionally call an OpenAI-compatible chat completions endpoint if configured."""
    api_key = os.getenv("BILLHOUND_LLM_API_KEY") or os.getenv("OPENAI_API_KEY")
    if not api_key:
        return None

    base_url = os.getenv("BILLHOUND_LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    model = os.getenv("BILLHOUND_LLM_MODEL", "gpt-4o-mini")

    prompt = (
        f"Write a concise, polite, firm email for action='{action_type}' to {sub.merchant}.\n"
        f"Customer name: {customer_name}\n"
        f"Cadence: {sub.cadence}\n"
        f"Current amount: {sub.currency} {sub.current_amount:.2f}\n"
        f"Previous amount: {sub.previous_amount}\n"
        f"Customer since: {sub.first_seen}\n"
        f"Return strict JSON with keys 'subject' and 'body'."
    )

    payload = json.dumps(
        {
            "model": model,
            "messages": [
                {
                    "role": "system",
                    "content": "You draft clear, respectful bill negotiation and cancellation emails. Output valid JSON only.",
                },
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.3,
        }
    ).encode("utf-8")

    req = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=payload,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        content = data["choices"][0]["message"]["content"]
        parsed = json.loads(content)
        subject = str(parsed["subject"]).strip()
        body = str(parsed["body"]).strip()
        if subject and body:
            return subject, body
    except (urllib.error.URLError, KeyError, ValueError, TimeoutError):
        return None
    return None


def draft_action(
    sub: Subscription,
    action_type: str = "negotiate",
    customer_name: str = "Account Holder",
    target_email: str | None = None,
    use_llm: bool = True,
) -> ActionDraft:
    """Create a pending-approval ActionDraft for a subscription."""
    if action_type not in {"negotiate", "cancel"}:
        raise ValueError(f"Unsupported action_type: {action_type}")

    drafted = (
        _llm_draft_openai_compatible(sub, action_type, customer_name)
        if use_llm
        else None
    )
    if drafted is None:
        subject, body = _template_draft(sub, action_type, customer_name)
    else:
        subject, body = drafted

    return ActionDraft(
        action_id=uuid.uuid4().hex[:10],
        merchant=sub.merchant,
        action_type=action_type,
        status="pending_approval",
        subject=subject,
        body=body,
        target_email=target_email or _default_support_email(sub.merchant),
        current_amount=sub.current_amount,
        previous_amount=sub.previous_amount,
        currency=sub.currency,
    )
