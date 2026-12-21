# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Triage on a Baseten decision model (System One API), a purpose-built classifier.

A decision model answers labelled questions about an input with probabilities,
instead of generating text: we ask which queue a message belongs to and how
urgent it is, and read back the choices. It bills per input token (one output
token per question), so a triage costs a fraction of a generative call.

The API is ``POST https://inference.baseten.co/v1/systemone``, not the Messages
API the AgentCore Gateway routes, so the Runtime calls it directly with the
Baseten key from Secrets Manager and falls back to the gateway's triage alias
(Baseten gpt-oss, then Claude Haiku on Bedrock) if the call fails.

Every sender here takes the same Anthropic Messages body the other triage paths
take and returns a Messages-shaped response whose text is the triage JSON, so
the evaluation gate, the per-task record and the pricing treat it like any
other candidate.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from typing import Any, Callable

MODEL = "decision-models/baseten-elephant-9b-latest"
SERVED = f"baseten/{MODEL}"
ENDPOINT = "https://inference.baseten.co/v1/systemone"

# The triage prompt's rules (prompts/triage.md), as labelled choices.
TASK_CLASSES = {
    "billing_dispute": "The customer reports a wrong, duplicate, unexpected or disputed charge, or asks for a refund. If a message mixes a how-to question and a disputed charge, choose this.",
    "how_to": "The customer asks how to do something in the product (settings, keys, users, single sign-on, exports, integrations) and mentions no money problem.",
    "account_question": "The customer asks about their own plan, renewal date, seats, invoices or billing contact, without disputing a charge.",
}
PRIORITIES = {
    "high": "Money was taken twice, the account is locked, or the customer says production is affected.",
    "low": "A general how-to question with no urgency.",
    "normal": "Anything else.",
}


def request_body(message: str) -> dict[str, Any]:
    return {
        "model": MODEL,
        "service_tier": "default",
        "state": message,
        "questions": {
            "task_class": {"type": "choice", "instructions": "Which support queue should handle this Lumen Cloud message?", "criteria": TASK_CLASSES},
            "priority": {"type": "choice", "instructions": "How urgent is this message?", "criteria": PRIORITIES},
        },
    }


def to_messages_response(result: dict[str, Any]) -> dict[str, Any]:
    answers = result.get("answers") or {}
    label = {
        "task_class": (answers.get("task_class") or {}).get("choice", "unknown"),
        "priority": (answers.get("priority") or {}).get("choice", "normal"),
    }
    probabilities = (answers.get("task_class") or {}).get("probabilities") or {}
    usage = result.get("usage") or {}
    return {
        "model": SERVED,
        "content": [{"type": "text", "text": json.dumps(label)}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": int(usage.get("input_tokens", 0) or 0), "output_tokens": int(usage.get("output_tokens", 0) or 0)},
        "decision": {"probability": round(float(probabilities.get(label["task_class"], 0.0)), 4)},
    }


def _message(body: dict[str, Any]) -> str:
    content = body["messages"][-1]["content"]
    if isinstance(content, list):
        content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
    return str(content)


def sender(api_key_provider: Callable[[], str], endpoint: str = ENDPOINT, timeout: float = 15.0):
    """A GatewaySend for the decision model: Messages body in, (Messages-shaped response, ms) out."""
    if not endpoint.startswith("https://"):
        raise ValueError("the decision endpoint must be https")

    def send(body: dict[str, Any]) -> tuple[dict[str, Any], float]:
        from .models import GatewayError

        data = json.dumps(request_body(_message(body))).encode("utf-8")
        request = urllib.request.Request(endpoint, data=data, headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key_provider()}"}, method="POST")
        started = time.monotonic()
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:  # nosec B310 # nosemgrep: dynamic-urllib-use-detected - https checked above
                result = json.loads(response.read())
        except urllib.error.HTTPError as error:
            raise GatewayError(error.code, error.read()[:300].decode("utf-8", "replace")) from error
        return to_messages_response(result), (time.monotonic() - started) * 1000

    return send


def mock_sender():
    """Offline stand-in: the same deterministic labels as the other stand-ins, priced like the real model."""
    from .mock_model import triage_label
    from .tools import estimate_tokens

    def send(body: dict[str, Any]) -> tuple[dict[str, Any], float]:
        message = _message(body)
        label = triage_label(message)
        tokens = estimate_tokens(message) + 120  # the question and criteria text
        result = {"answers": {"task_class": {"choice": label["task_class"], "probabilities": {label["task_class"]: 0.99}}, "priority": {"choice": label.get("priority", "normal")}}, "usage": {"input_tokens": tokens, "output_tokens": 2}}
        return to_messages_response(result), 120.0

    return send
