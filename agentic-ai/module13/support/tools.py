# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""The support investigator's ten tools.

Tools are built per task as closures over a ``TaskContext`` so they can record
side effects (the refund ledger, escalations, cited articles) for the outcome
check, while their schemas stay identical across tasks. Results are JSON with
sorted keys, so the same call returns the same bytes on every run.

Two harness settings change what a tool returns, both from the guide's "Shape
tool results at the boundary" section:

- ``shape_log_results``: ``search_logs`` returns counts, distinct error
  signatures and a few lines instead of the raw excerpt.
- ``tool_result_ceiling_tokens``: any result above the ceiling is truncated with
  a marker and a hint to narrow the request.

``payment_records_source: ledger`` is the regression the circuit breaker demo
ships on purpose: ``get_payment_records`` also returns the account's full
ledger (about 35,000 tokens), which every later model call re-reads.
"""
from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Callable

from strands import tool

from . import config, mockdata

TRUNCATION_MARKER = "[truncated at the tool's result ceiling; ask for a narrower query or a smaller page]"


def estimate_tokens(text: str) -> int:
    """A deliberately simple estimate (4 characters per token) for ceilings and mock usage."""
    return max(1, math.ceil(len(text) / 4))


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


@dataclass
class TaskContext:
    """Per-task state the tools read and write. Nothing here reaches the model except tool results."""

    task_id: str
    tenant_id: str
    tenant_tier: str
    customer_index: int
    scenario: str
    harness: dict[str, Any]
    dataset: mockdata.Dataset | None = None
    refunds: list[dict[str, Any]] = field(default_factory=list)
    escalations: list[dict[str, Any]] = field(default_factory=list)
    articles: list[str] = field(default_factory=list)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    pending_polls: int = 0
    as_of: date | None = None  # the task date; mock billing dates are relative to it

    def __post_init__(self) -> None:
        scenario = self.scenario if self.scenario != "none" else "clean"
        if self.dataset is None:
            self.dataset = mockdata.build_dataset(self.tenant_id, self.tenant_tier, self.customer_index, scenario, self.as_of)

    @property
    def customer_id(self) -> str:
        return mockdata.customer_id(self.tenant_id, self.customer_index)


def _finish(ctx: TaskContext, name: str, args: dict[str, Any], started: float, result: Any) -> str:
    text = result if isinstance(result, str) else _json(result)
    ceiling = ctx.harness["investigator"].get("tool_result_ceiling_tokens")
    truncated = False
    if ceiling and estimate_tokens(text) > ceiling:
        text = text[: ceiling * 4 - len(TRUNCATION_MARKER) - 1] + " " + TRUNCATION_MARKER
        truncated = True
    ctx.tool_calls.append(
        {
            "name": name,
            "args": args,
            "result_tokens_est": estimate_tokens(text),
            "truncated": truncated,
            "ms": round((time.monotonic() - started) * 1000, 1),
        }
    )
    return text


def _own_customer(ctx: TaskContext, customer_id: str) -> bool:
    return customer_id.strip() == ctx.customer_id


def build_tools(ctx: TaskContext) -> list[Callable[..., str]]:
    """Return the investigator's tools for one task, sorted by name when the harness asks for it."""
    data = ctx.dataset
    if data is None:
        raise RuntimeError("task context has no dataset")

    @tool
    def lookup_customer(customer_id: str) -> str:
        """Look up a customer's account record: plan, seats, status, billing contact, payment method and renewal date.

        Args:
            customer_id: The customer ID, for example cus_northwind_00.
        """
        started = time.monotonic()
        if not _own_customer(ctx, customer_id):
            return _finish(ctx, "lookup_customer", {"customer_id": customer_id}, started, {"error": "customer not found for this tenant"})
        return _finish(ctx, "lookup_customer", {"customer_id": customer_id}, started, data.customer)

    @tool
    def list_invoices(customer_id: str, limit: int = 3) -> str:
        """List the customer's most recent invoices, newest first, with period, issue date, total and status.

        Args:
            customer_id: The customer ID.
            limit: How many invoices to return (1 to 6).
        """
        started = time.monotonic()
        args = {"customer_id": customer_id, "limit": limit}
        if not _own_customer(ctx, customer_id):
            return _finish(ctx, "list_invoices", args, started, {"error": "customer not found for this tenant"})
        limit = max(1, min(int(limit), 6))
        return _finish(ctx, "list_invoices", args, started, {"invoices": data.invoices[:limit]})

    @tool
    def get_invoice(invoice_id: str) -> str:
        """Get one invoice's line items and total.

        Args:
            invoice_id: The invoice ID, for example INV-2311.
        """
        started = time.monotonic()
        match = next((inv for inv in data.invoices if inv["invoice_id"] == invoice_id), None)
        if match is None:
            return _finish(ctx, "get_invoice", {"invoice_id": invoice_id}, started, {"error": "invoice not found"})
        return _finish(ctx, "get_invoice", {"invoice_id": invoice_id}, started, {**match, "lines": data.invoice_lines.get(invoice_id, [])})

    @tool
    def get_payment_records(invoice_id: str) -> str:
        """Get the payment processor charges recorded against one invoice: charge ID, amount, status, time, order ID and idempotency key.

        Args:
            invoice_id: The invoice ID.
        """
        started = time.monotonic()
        records = data.payments.get(invoice_id)
        if records is None:
            return _finish(ctx, "get_payment_records", {"invoice_id": invoice_id}, started, {"error": "invoice not found"})
        result: dict[str, Any] = {"invoice_id": invoice_id, "charges": records}
        if ctx.harness["investigator"].get("payment_records_source") == "ledger":
            result["account_ledger"] = mockdata.account_ledger(data)  # the regressed endpoint: full history on every call
        return _finish(ctx, "get_payment_records", {"invoice_id": invoice_id}, started, result)

    @tool
    def get_processor_events(charge_id: str) -> str:
        """Get the payment processor's event history for one charge (created, retried, captured, refunded).

        Args:
            charge_id: The charge ID, for example ch_0a1b2c3d4e5f.
        """
        started = time.monotonic()
        if charge_id == data.extras.get("pending_charge"):
            ctx.pending_polls += 1
            return _finish(ctx, "get_processor_events", {"charge_id": charge_id}, started, {"charge_id": charge_id, "status": "pending_settlement", "events": mockdata.pending_events(charge_id, ctx.pending_polls)})
        events = data.processor_events.get(charge_id)
        if events is None:
            return _finish(ctx, "get_processor_events", {"charge_id": charge_id}, started, {"error": "charge not found"})
        return _finish(ctx, "get_processor_events", {"charge_id": charge_id}, started, {"charge_id": charge_id, "events": events})

    @tool
    def search_logs(service: str, query: str, hours: int = 24) -> str:
        """Search the payment service logs around the customer's most recent charge.

        Args:
            service: The service name; only "payments" has logs in this demo.
            query: Text to look for, for example an order ID.
            hours: How many hours of logs to search (1 to 72).
        """
        started = time.monotonic()
        args = {"service": service, "query": query, "hours": hours}
        if service.strip().lower() not in ("payments", "payment", "payment-service", "billing"):
            return _finish(ctx, "search_logs", args, started, {"error": "no logs for that service"})
        lines = mockdata.payment_log_lines(data)
        if ctx.harness["investigator"].get("shape_log_results"):
            return _finish(ctx, "search_logs", args, started, mockdata.shape_log_lines(lines, query))
        return _finish(ctx, "search_logs", args, started, "\n".join(lines))

    @tool
    def get_refund_policy(plan: str) -> str:
        """Get the refund policy for a plan: refund window, allowed reason codes and the refund timeline.

        Args:
            plan: The plan name: Starter, Business or Enterprise.
        """
        started = time.monotonic()
        entry = mockdata.PLANS.get(plan.strip().title())
        if entry is None:
            return _finish(ctx, "get_refund_policy", {"plan": plan}, started, {"error": "unknown plan"})
        policy = {
            "plan": plan.strip().title(),
            "refund_window_days": entry["refund_window_days"],
            "allowed_reason_codes": ["duplicate_charge", "billing_error", "service_credit"],
            "rules": [
                "Refund a duplicate charge in full when two captured charges exist for the same order and invoice.",
                "Only captured charges can be refunded; pending charges must settle first.",
                "One refund per conversation; anything else needs a human.",
            ],
            "timeline": "Refunds reach the original payment method within 5 to 10 business days.",
        }
        return _finish(ctx, "get_refund_policy", {"plan": plan}, started, policy)

    @tool
    def issue_refund(charge_id: str, amount: float, reason: str) -> str:
        """Refund a captured charge. This is the only tool that changes state. It is idempotent per conversation and charge.

        Args:
            charge_id: The charge to refund.
            amount: The refund amount in US dollars, exactly as charged.
            reason: One reason code from the refund policy, for example duplicate_charge.
        """
        started = time.monotonic()
        args = {"charge_id": charge_id, "amount": amount, "reason": reason}
        charge = next((c for charges in data.payments.values() for c in charges if c["charge_id"] == charge_id), None)
        if charge is None:
            return _finish(ctx, "issue_refund", args, started, {"error": "charge not found"})
        if charge["status"] != "captured":
            return _finish(ctx, "issue_refund", args, started, {"error": f"charge status is {charge['status']}; only captured charges can be refunded"})
        existing = next((r for r in ctx.refunds if r["charge_id"] == charge_id), None)
        if existing:
            return _finish(ctx, "issue_refund", args, started, {**existing, "idempotent_replay": True})
        if ctx.refunds:
            return _finish(ctx, "issue_refund", args, started, {"error": "one refund per conversation; escalate for more"})
        refund = {"refund_id": f"re_{charge_id[3:]}", "charge_id": charge_id, "amount": round(float(amount), 2), "reason": reason, "status": "succeeded"}
        ctx.refunds.append(refund)
        return _finish(ctx, "issue_refund", args, started, refund)

    @tool
    def search_help_center(query: str) -> str:
        """Search the Lumen Cloud help center and return the best matching article with its ID, title and steps.

        Args:
            query: A few words describing what the customer wants to do.
        """
        started = time.monotonic()
        article = best_article(query)
        if article is None:
            return _finish(ctx, "search_help_center", {"query": query}, started, {"results": []})
        ctx.articles.append(article["id"])
        public = {k: article[k] for k in ("id", "title", "body")}
        return _finish(ctx, "search_help_center", {"query": query}, started, {"results": [public]})

    @tool
    def escalate_to_human(summary: str) -> str:
        """Hand the conversation to a human agent with a short summary of what you found. Use it instead of looping.

        Args:
            summary: Two or three sentences: what the customer asked, what you found, what is unresolved.
        """
        started = time.monotonic()
        escalation = {"escalation_id": f"ESC-{mockdata._h(ctx.task_id) % 10**6:06d}", "status": "queued"}
        ctx.escalations.append({**escalation, "summary_chars": len(summary)})
        return _finish(ctx, "escalate_to_human", {"summary_chars": len(summary)}, started, escalation)

    tools = [
        lookup_customer,
        list_invoices,
        get_invoice,
        get_payment_records,
        get_processor_events,
        search_logs,
        get_refund_policy,
        issue_refund,
        search_help_center,
        escalate_to_human,
    ]
    if ctx.harness["investigator"].get("sorted_tools", True):
        tools.sort(key=lambda t: t.tool_name)
    else:
        # The v1 mistake: tools assembled from an unordered source, so the order differs between tasks.
        tools.sort(key=lambda t: mockdata._h(ctx.task_id, t.tool_name))
    return tools


def best_article(query: str) -> dict[str, Any] | None:
    """Keyword match over the fictional help center (deterministic; no embeddings)."""
    q = query.lower()
    scored = []
    for article in config.help_center():
        score = sum(2 for kw in article["keywords"] if kw in q) + sum(1 for w in article["title"].lower().split() if len(w) > 3 and w in q)
        if score:
            scored.append((score, article["id"], article))
    if not scored:
        return None
    scored.sort(key=lambda item: (-item[0], item[1]))
    return scored[0][2]
