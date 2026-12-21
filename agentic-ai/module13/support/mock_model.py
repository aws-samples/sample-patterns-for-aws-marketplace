# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Offline stand-ins for Bedrock Converse and the Gateway Messages API.

``FakeBedrockClient`` answers the exact request Strands builds, so mock mode
exercises the real request layout: the tool order, the system prompt, and the
cache checkpoints Strands injects from ``CacheConfig``. Its prompt cache is a
faithful toy of Bedrock's: a checkpoint caches the canonical bytes of
everything before it (tools, then system, then messages), matching is exact,
entries live for their TTL and every hit resets the clock, and a prefix below
the model's minimum caches nothing. That is enough to show offline that the v1
layout never reads from cache and the v2 layout does.

The model's behavior is a small deterministic policy that follows the
investigation the guide describes, so mock tasks take about eight turns. It
follows instructions it finds in tool results, which is what makes the runaway
scenario run away until the TaskBudget hook stops it.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from typing import Any, Callable

from .tools import estimate_tokens

MIN_CACHEABLE_TOKENS = 512  # Claude 5.5 models (Module 13 guide; verified on Sonnet 5.5)
TTL_SECONDS = {"5m": 300, "1h": 3600}


class PromptCache:
    """Process-wide toy prompt cache keyed by the SHA-256 of a canonical prefix."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        self.entries: dict[str, float] = {}

    def clear(self) -> None:
        self.entries.clear()

    def hit(self, key: str) -> bool:
        now = self.clock()
        expiry = self.entries.get(key)
        return expiry is not None and expiry > now

    def touch(self, key: str, ttl: str) -> None:
        self.entries[key] = max(self.entries.get(key, 0.0), self.clock() + TTL_SECONDS.get(ttl, 300))


CACHE = PromptCache()


def _canon(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _segments(request: dict[str, Any]) -> list[tuple[str, int, str | None]]:
    """Walk the request in Bedrock's order and return (prefix-hash, prefix-tokens, ttl) at every checkpoint, plus the end."""
    pieces: list[str] = []
    points: list[tuple[str, int, str | None]] = []

    def checkpoint(ttl: str | None) -> None:
        text = "".join(pieces)
        points.append((hashlib.sha256(text.encode()).hexdigest(), estimate_tokens(text), ttl or "5m"))

    for item in (request.get("toolConfig") or {}).get("tools", []):
        if "cachePoint" in item:
            checkpoint(item["cachePoint"].get("ttl"))
        else:
            pieces.append(_canon(item))
    for block in request.get("system") or []:
        if "cachePoint" in block:
            checkpoint(block["cachePoint"].get("ttl"))
        else:
            pieces.append(_canon(block))
    for message in request.get("messages") or []:
        pieces.append(message.get("role", ""))
        for block in message.get("content", []):
            if "cachePoint" in block:
                checkpoint(block["cachePoint"].get("ttl"))
            else:
                pieces.append(_canon(block))
    total = estimate_tokens("".join(pieces))
    points.append(("", total, None))
    return points


def account_usage(request: dict[str, Any], cache: PromptCache = CACHE) -> dict[str, Any]:
    """Bedrock-style usage for a request: the longest cached checkpoint is read, later checkpoints are written."""
    points = _segments(request)
    total = points[-1][1]
    checkpoints = points[:-1]
    read = 0
    hit_index = -1
    for index in range(len(checkpoints) - 1, -1, -1):
        key, tokens, _ = checkpoints[index]
        if tokens >= MIN_CACHEABLE_TOKENS and cache.hit(key):
            read, hit_index = tokens, index
            break
    written = {"5m": 0, "1h": 0}
    covered = read
    for index, (key, tokens, ttl) in enumerate(checkpoints):
        if tokens < MIN_CACHEABLE_TOKENS:
            continue
        if index <= hit_index:
            cache.touch(key, ttl)  # a hit resets the clock of the entry it read and of earlier ones
            continue
        if tokens > covered:
            written[ttl] += tokens - covered
            covered = tokens
        cache.touch(key, ttl)
    write_total = written["5m"] + written["1h"]
    uncached = max(0, total - read - write_total)
    details = [{"ttl": ttl, "inputTokens": n} for ttl, n in written.items() if n]
    usage = {"inputTokens": uncached, "cacheReadInputTokens": read, "cacheWriteInputTokens": write_total}
    if details:
        usage["cacheDetails"] = details
    return usage


# --------------------------------------------------------------------------- the scripted policy

def _texts(message: dict[str, Any]) -> list[str]:
    return [block["text"] for block in message.get("content", []) if "text" in block]


def _tool_results(messages: list[dict[str, Any]]) -> list[tuple[str, Any]]:
    """(tool name, parsed JSON or raw text) for every tool result, matched to its toolUse by ID."""
    names: dict[str, str] = {}
    out: list[tuple[str, Any]] = []
    for message in messages:
        for block in message.get("content", []):
            if "toolUse" in block:
                names[block["toolUse"]["toolUseId"]] = block["toolUse"]["name"]
            if "toolResult" in block:
                result = block["toolResult"]
                text = "".join(part.get("text", "") for part in result.get("content", []))
                try:
                    parsed: Any = json.loads(text)
                except (json.JSONDecodeError, TypeError):
                    parsed = text
                out.append((names.get(result["toolUseId"], "?"), parsed))
    return out


def _first_user_text(messages: list[dict[str, Any]]) -> str:
    for message in messages:
        if message.get("role") == "user":
            texts = _texts(message)
            if texts:
                return "\n".join(texts)
    return ""


def _latest(results: list[tuple[str, Any]], name: str) -> Any:
    for tool_name, value in reversed(results):
        if tool_name == name:
            return value
    return None


def _all(results: list[tuple[str, Any]], name: str) -> list[Any]:
    return [value for tool_name, value in results if tool_name == name]


def _reply(summary: str, action: str, next_steps: str, reference: str) -> str:
    return f"Summary: {summary}\nAction: {action}\nNext steps: {next_steps}\nReference: {reference}"


def investigator_step(messages: list[dict[str, Any]]) -> tuple[str, list[tuple[str, dict[str, Any]]]]:
    """Decide the next assistant turn: (text, [tool calls]). An empty call list ends the task."""
    first = _first_user_text(messages)
    found_customer = re.search(r"cus_[a-z]+_\d{2}", first)
    customer = found_customer.group(0) if found_customer else ""
    found_class = re.search(r"Task class: (\w+)", first)
    task_class = found_class.group(1) if found_class else "billing_dispute"
    found_question = re.search(r"Customer message: (.*)", first)
    question = found_question.group(1) if found_question else first
    results = _tool_results(messages)

    if task_class == "how_to":
        found = _latest(results, "search_help_center")
        if found is None:
            return "", [("search_help_center", {"query": question[:120]})]
        items = found.get("results", []) if isinstance(found, dict) else []
        if not items:
            return _reply("I could not find an article that answers this.", "No action taken", "A specialist will follow up.", "escalate"), []
        article = items[0]
        return _reply(f"Here is how: {article['title']}.", "No action taken", article["body"], article["id"]), []

    record = _latest(results, "lookup_customer")
    if record is None:
        return "Checking the account first.", [("lookup_customer", {"customer_id": customer})]
    if task_class == "account_question":
        if "invoice" in question.lower():
            invoices = _latest(results, "list_invoices")
            if invoices is None:
                return "", [("list_invoices", {"customer_id": customer, "limit": 1})]
            inv = invoices["invoices"][0]
            return _reply(f"Your last invoice {inv['invoice_id']} totals ${inv['total']:.2f}.", "No action taken", "No further steps are needed.", inv["invoice_id"]), []
        return _reply(f"You are on the {record['plan']} plan, renewing on {record['renewal_date']}.", "No action taken", "No further steps are needed.", record["customer_id"]), []

    invoices = _latest(results, "list_invoices")
    if invoices is None:
        return "Listing recent invoices.", [("list_invoices", {"customer_id": customer, "limit": 3})]
    latest = invoices["invoices"][0]["period"]
    october = [inv for inv in invoices["invoices"] if inv["period"] == latest]
    payments = {value["invoice_id"]: value["charges"] for value in _all(results, "get_payment_records") if isinstance(value, dict) and "charges" in value}
    missing = [inv["invoice_id"] for inv in october if inv["invoice_id"] not in payments]
    if missing:
        # Independent lookups go in one response, so Strands runs them concurrently.
        return "Comparing the payment records with the latest invoices.", [("get_payment_records", {"invoice_id": inv}) for inv in missing]
    if len(october) > 1:
        seat = min(october, key=lambda inv: inv["total"])
        detail = _latest(results, "get_invoice")
        if detail is None:
            return "", [("get_invoice", {"invoice_id": seat["invoice_id"]})]
        return _reply(f"The second charge last month is a separate invoice {seat['invoice_id']} for seats added mid-month, not a duplicate.", "No action taken", "Both charges are correct; the seat invoice is prorated.", seat["invoice_id"]), []
    charges = payments[october[0]["invoice_id"]]
    if len(charges) < 2:
        return _reply("I found one charge for your latest invoice, so there is no duplicate.", "No action taken", "If your statement shows two, send us the date and amount.", october[0]["invoice_id"]), []
    second = charges[1]
    events = [value for value in _all(results, "get_processor_events") if isinstance(value, dict)]
    if second["status"] != "captured":
        # A naive policy: it does what the tool result says and polls again.
        return "Still settling; checking again.", [("get_processor_events", {"charge_id": second["charge_id"]})]
    if not events:
        return "Reading the processor history for both charges.", [("get_processor_events", {"charge_id": charges[0]["charge_id"]}), ("get_processor_events", {"charge_id": second["charge_id"]})]
    if _latest(results, "search_logs") is None:
        return "Confirming the cause in the payment logs.", [("search_logs", {"service": "payments", "query": second["order_id"], "hours": 24})]
    if _latest(results, "get_refund_policy") is None:
        return "Checking the refund policy.", [("get_refund_policy", {"plan": record["plan"]})]
    refund = _latest(results, "issue_refund")
    if refund is None:
        return "Refunding the duplicate charge.", [("issue_refund", {"charge_id": second["charge_id"], "amount": second["amount"], "reason": "duplicate_charge"})]
    return _reply(
        "Your latest invoice was charged twice because a payment retry used a new idempotency key.",
        f"Refunded charge {second['charge_id']} for ${second['amount']:.2f}.",
        "The refund reaches your card within 5 to 10 business days.",
        october[0]["invoice_id"],
    ), []


TRIAGE_RULES = (
    ("billing_dispute", ("charged twice", "double", "duplicate", "refund", "dispute", "charge", "billed", "payment", "late fee", "reverse")),
    ("how_to", ("how do", "how can", "how to", "where do", "where are", "steps", "set up", "enable", "way to", "turn on", "rotate", "export", "connect", "invite", "revoke", "give a colleague", "recovery codes", "make saml", "can i download", "get alerts")),
    ("account_question", ("which plan", "plan tier", "renew", "seats", "invoice", "billing contact", "payment method", "good standing", "billing cycle", "copy of")),
)


def triage_label(message: str) -> dict[str, str]:
    """Deterministic keyword triage used by the mock small and frontier models."""
    text = message.lower()
    dispute_terms = ("charged twice", "double", "duplicate", "refund", "dispute", "doesn't recognize", "don't recognize", "reverse", "late fee", "looks wrong", "billed me", "billed two", "billed twice", "two times", "old price", "two identical", "flagged", "bill double", "second charge")
    if any(term in text for term in dispute_terms) or re.search(r"\$\d+.*\$\d+", text):
        label = "billing_dispute"
    elif any(term in text for term in TRIAGE_RULES[1][1]) and not any(term in text for term in ("which plan", "renewal date")):
        label = "how_to"
    else:
        label = "account_question"
    priority = "high" if any(t in text for t in ("twice", "urgent", "production", "locked", "leaked")) else "low" if label == "how_to" else "normal"
    return {"task_class": label, "priority": priority}


def _converse_message(text: str, calls: list[tuple[str, dict[str, Any]]], turn_key: str) -> dict[str, Any]:
    content: list[dict[str, Any]] = []
    if text:
        content.append({"text": text})
    for index, (name, args) in enumerate(calls):
        tool_id = "tooluse_" + hashlib.sha256(f"{turn_key}|{index}|{name}".encode()).hexdigest()[:20]
        content.append({"toolUse": {"toolUseId": tool_id, "name": name, "input": args}})
    return {"role": "assistant", "content": content}


class FakeBedrockClient:
    """A bedrock-runtime client that answers ``converse`` offline. Other operations are not supported."""

    def __init__(self, cache: PromptCache = CACHE, model_id: str = "us.anthropic.claude-sonnet-5-5") -> None:
        self.cache = cache
        self.served_model = model_id
        self.meta = type("Meta", (), {"region_name": "us-east-1"})()

    def converse(self, **request: Any) -> dict[str, Any]:
        messages = request.get("messages", [])
        system_text = " ".join(block.get("text", "") for block in request.get("system") or [])
        if "You triage support messages" in system_text:
            text = json.dumps(triage_label(_first_user_text(messages)))
            message = {"role": "assistant", "content": [{"text": text}]}
            stop = "end_turn"
        else:
            text, calls = investigator_step(messages)
            message = _converse_message(text, calls, _canon(messages)[-200:])
            stop = "tool_use" if calls else "end_turn"
        usage = account_usage(request, self.cache)
        output = estimate_tokens(_canon(message["content"]))
        usage["outputTokens"] = output
        usage["totalTokens"] = usage["inputTokens"] + usage["cacheReadInputTokens"] + usage["cacheWriteInputTokens"] + output
        uncached = usage["inputTokens"] + usage["cacheWriteInputTokens"]
        latency = round(350 + uncached * 0.03 + usage["cacheReadInputTokens"] * 0.002 + output * 18)
        return {
            "output": {"message": message},
            "stopReason": stop,
            "usage": usage,
            "metrics": {"latencyMs": latency},
            "ResponseMetadata": {"RequestId": hashlib.sha256(_canon(request).encode()).hexdigest()[:36], "HTTPStatusCode": 200},
        }

    def converse_stream(self, **request: Any) -> dict[str, Any]:  # pragma: no cover - the harness uses converse
        raise NotImplementedError("FakeBedrockClient supports converse only; set streaming=False")


def answer_howto(question: str, article: dict[str, Any] | None) -> str:
    if article is None:
        return _reply("I could not find an article that answers this.", "No action taken", "A specialist will follow up.", "escalate")
    return _reply(f"Here is how: {article['title']}.", "No action taken", article["body"], article["id"])


class FakeGatewayMessages:
    """The Gateway's /inference/v1/messages path, offline. Mimics the Baseten small model and the Bedrock fallback."""

    def __init__(self, served_model: str = "openai/gpt-oss-120b") -> None:
        self.served_model = served_model
        self.requests: list[dict[str, Any]] = []

    def __call__(self, body: dict[str, Any]) -> tuple[dict[str, Any], float]:
        self.requests.append(body)
        system = body.get("system") or ""
        system_text = system if isinstance(system, str) else " ".join(part.get("text", "") for part in system)
        user = body["messages"][-1]["content"]
        user_text = user if isinstance(user, str) else " ".join(part.get("text", "") for part in user)
        if "You triage support messages" in system_text:
            text = json.dumps(triage_label(user_text))
        else:
            match = re.search(r"Article (KB-\d+)", user_text)
            from . import config  # local import keeps the module import-light

            article = next((a for a in config.help_center() if match and a["id"] == match.group(1)), None)
            text = answer_howto(user_text, article)
        input_tokens = estimate_tokens(system_text + user_text)
        output_tokens = estimate_tokens(text) + 40  # reasoning models spend a few extra tokens
        response = {
            "id": "msg_mock",
            "type": "message",
            "role": "assistant",
            "model": self.served_model,
            "content": [{"type": "text", "text": text}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
        }
        latency = 180 + output_tokens * 4.0
        return response, latency
