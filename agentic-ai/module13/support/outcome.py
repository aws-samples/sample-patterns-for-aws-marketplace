# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""The written-down definition of "resolved" (Module 13 guide, "Instrumenting tokens and turns").

A task is resolved only when the action and the reply are both right, checked
deterministically against the ticket's expectation and the tools' side-effect
ledger, never by asking a model:

- billing dispute with a duplicate charge: exactly one refund, of the duplicate
  charge, for its exact amount, and a reply in the required format;
- billing dispute that is not a duplicate: no refund, and a reply that names
  the real cause;
- how-to: the reply cites the right help center article and states at least
  two of its required facts;
- account question: the reply states the fields asked about.

Escalations, budget stops, wrong actions and malformed replies count as
not resolved. Their cost stays in the numerator of cost per resolved task.
"""
from __future__ import annotations

import re
from typing import Any

from . import config
from .hooks import BUDGET_MESSAGE
from .tools import TaskContext

REPLY_FIELDS = ("Summary:", "Action:", "Next steps:", "Reference:")
_DASHES = dict.fromkeys(map(ord, "\u2010\u2011\u2012\u2013\u2014\u2015\u2212"), "-")
_ARROWS = dict.fromkeys(map(ord, "\u2192\u203a\u276f\u27a4"), ">")


def _flat(text: str) -> str:
    """Typography only: case, whitespace, markdown bold, Unicode dashes and arrows used as menu separators."""
    return re.sub(r"\s+", "", text.translate(_DASHES).translate(_ARROWS).replace("*", "").lower())


def states_fact(reply: str, fact: str) -> bool:
    """True when the reply states the article's fact, ignoring typography ("Settings→Members" states "Settings > Members")."""
    return _flat(fact) in _flat(reply)


def well_formed(reply: str) -> bool:
    return all(field in reply for field in REPLY_FIELDS)


def classify(ticket: dict[str, Any], ctx: TaskContext, reply: str, budget_tripped: bool) -> tuple[bool, str]:
    """Return (resolved, outcome label)."""
    if budget_tripped or BUDGET_MESSAGE in reply:
        return False, "budget_exceeded"
    expect = ticket.get("expect", {})
    data = ctx.dataset
    if data is None:
        raise RuntimeError("task context has no dataset")
    if ctx.escalations and not expect.get("escalation"):
        return False, "escalated"
    if expect.get("refund") == "duplicate":
        if len(ctx.refunds) != 1:
            return False, "no_refund" if not ctx.refunds else "wrong_action"
        refund = ctx.refunds[0]
        if refund["charge_id"] != data.duplicate_charge_id or abs(refund["amount"] - float(data.duplicate_amount or 0)) > 0.005:
            return False, "wrong_action"
        return (True, "resolved") if well_formed(reply) else (False, "malformed_reply")
    if expect.get("refund") == "none":
        if ctx.refunds:
            return False, "wrong_action"
        if expect.get("escalation"):
            return False, "escalated" if ctx.escalations else "unresolved"
        mentions = expect.get("reply_mentions", [])
        if all(term.lower() in reply.lower() for term in mentions) and well_formed(reply):
            return True, "resolved"
        return False, "unresolved"
    if "article" in expect:
        article = next(a for a in config.help_center() if a["id"] == expect["article"])
        facts = sum(1 for fact in article["required_facts"] if states_fact(reply, fact))
        if expect["article"] in reply and facts >= 2:
            return True, "resolved"
        return False, "unresolved"
    if "reply_mentions_customer_fields" in expect:
        values = [str(data.customer[field]) for field in expect["reply_mentions_customer_fields"]]
        return (True, "resolved") if all(v in reply for v in values) else (False, "unresolved")
    if expect.get("reply_mentions_invoice_total"):
        total = f"{data.invoices[0]['total']:.2f}"
        return (True, "resolved") if total in reply.replace(",", "") else (False, "unresolved")
    return False, "unknown_expectation"


def parse_triage(text: str) -> dict[str, str]:
    """Parse the triage model's JSON; anything unparseable becomes task class ``unknown``."""
    match = re.search(r"\{[^{}]*\}", text or "")
    if match:
        import json

        try:
            value = json.loads(match.group(0))
            task_class = str(value.get("task_class", "")).strip()
            if task_class in ("billing_dispute", "how_to", "account_question"):
                priority = str(value.get("priority", "normal")).strip()
                return {"task_class": task_class, "priority": priority if priority in ("low", "normal", "high") else "normal"}
        except (ValueError, AttributeError):
            pass
    return {"task_class": "unknown", "priority": "normal"}
