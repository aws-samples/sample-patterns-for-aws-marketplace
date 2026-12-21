# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Synthetic triage training data, written by Claude Haiku on Bedrock.

The label is chosen before the text is written: each request names the class, the priority and a
scenario, and asks for N different customer messages that fit them. So every label is ground truth by
construction, not a model's guess. Messages that repeat each other or the evaluation golden set
(``fixtures/triage_golden.jsonl``, never used for training) are dropped.

Output: JSONL rows {"id", "message", "task_class", "priority", "scenario"}, split 90/10 into train and
validation. The training target is the triage prompt's JSON object.
"""
from __future__ import annotations

import hashlib
import json
import random
import re
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from ..support import config

GENERATOR_MODEL = "us.anthropic.claude-haiku-5-5"
PER_REQUEST = 12

# (task_class, priority, scenario) -> requests. Priority follows the triage prompt's rules.
SCENARIOS: list[tuple[str, str, str, int]] = [
    ("billing_dispute", "high", "the card or bank account was charged twice for the same invoice or month", 9),
    ("billing_dispute", "high", "a disputed charge and production or the whole team is affected (for example the account was suspended after a failed or doubled payment)", 4),
    ("billing_dispute", "normal", "the invoice total is higher than the plan price or than expected", 6),
    ("billing_dispute", "normal", "a charge the customer does not recognize or did not authorize", 5),
    ("billing_dispute", "normal", "billed after cancelling, downgrading or removing seats; wants a refund", 6),
    ("billing_dispute", "normal", "asks for a refund or credit for an outage, an unused period or a mistaken upgrade", 5),
    ("billing_dispute", "normal", "a how-to question mixed with a complaint about a wrong or extra charge (the charge decides the class)", 4),
    ("how_to", "low", "how to create, rotate or revoke API keys or tokens", 4),
    ("how_to", "low", "how to set up single sign-on (Okta, Entra ID, Google Workspace, SAML)", 4),
    ("how_to", "low", "how to export usage or reports as CSV, or schedule exports", 4),
    ("how_to", "low", "how to connect Slack, Microsoft Teams or webhooks for alerts", 4),
    ("how_to", "low", "how to turn on two-factor authentication or reset a login", 4),
    ("how_to", "low", "how to invite users, change roles or remove a member", 4),
    ("how_to", "low", "how to change data retention, time zone or notification settings", 3),
    ("how_to", "high", "a how-to question where production is down or the whole team is locked out (no money problem)", 3),
    ("account_question", "normal", "which plan the account is on, its limits, or when it renews", 5),
    ("account_question", "normal", "the total, date or download of the last invoice, without disputing it", 5),
    ("account_question", "normal", "how many seats the account has or is using", 4),
    ("account_question", "normal", "who the billing contact is, or which card or payment method is on file", 4),
    ("account_question", "normal", "the billing cycle, currency or tax ID on the account", 3),
]

STYLES = [
    "short and direct", "polite and detailed", "frustrated", "informal with a typo or two", "written by a non-native English speaker",
    "an email with a greeting and sign-off", "a one-line chat message", "includes a customer ID such as cus_acme_07",
]

PROMPT = """You write realistic customer support messages for Lumen Cloud, a fictional SaaS product.
Write {n} different messages from different customers. Every message must fit this case:
- class: {task_class} ({class_rule})
- priority: {priority} ({priority_rule})
- scenario: {scenario}
Vary wording, length (one sentence to a short paragraph), details and tone. Style hints to mix: {styles}.
Do not mention the class or priority words. Do not number the messages.
Reply with only a JSON array of {n} strings."""

CLASS_RULES = {
    "billing_dispute": "the customer reports a wrong, duplicate, unexpected or disputed charge, or asks for a refund",
    "how_to": "the customer asks how to do something in the product and mentions no money problem",
    "account_question": "the customer asks about their own plan, renewal, seats, invoices or billing contact without disputing a charge",
}
PRIORITY_RULES = {
    "high": "money was taken twice, the account is locked, or production is affected",
    "low": "a general how-to question",
    "normal": "anything else",
}


@dataclass(frozen=True)
class Example:
    id: str
    message: str
    task_class: str
    priority: str
    scenario: str

    def target(self) -> str:
        return json.dumps({"task_class": self.task_class, "priority": self.priority})

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "message": self.message, "task_class": self.task_class, "priority": self.priority, "scenario": self.scenario}


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def parse_messages(text: str) -> list[str]:
    """The JSON array of messages; from a reply cut off at the token limit, every complete string in it."""
    text = text or ""
    match = re.search(r"\[.*\]", text, re.S)
    values: list[Any] = []
    if match:
        try:
            values = json.loads(match.group(0))
        except ValueError:
            values = []
    if not values and "[" in text:
        for raw in re.findall(r'"((?:[^"\\]|\\.)*)"', text[text.index("["):]):
            try:
                values.append(json.loads(f'"{raw}"'))
            except ValueError:
                continue
    return [v.strip() for v in values if isinstance(v, str) and 10 <= len(v.strip()) <= 800]


def requests(seed: int = 13) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    out = []
    for task_class, priority, scenario, count in SCENARIOS:
        for i in range(count):
            styles = ", ".join(rng.sample(STYLES, 3))
            out.append({"task_class": task_class, "priority": priority, "scenario": scenario, "batch": i,
                        "prompt": PROMPT.format(n=PER_REQUEST, task_class=task_class, class_rule=CLASS_RULES[task_class], priority=priority, priority_rule=PRIORITY_RULES[priority], scenario=scenario, styles=styles)})
    return out


def converse_generator(session: Any, model_id: str = GENERATOR_MODEL) -> Callable[[str], tuple[str, dict[str, int]]]:
    client = session.client("bedrock-runtime")

    def generate(prompt: str) -> tuple[str, dict[str, int]]:
        response = client.converse(
            modelId=model_id,
            messages=[{"role": "user", "content": [{"text": prompt}]}],
            inferenceConfig={"maxTokens": 4000, "temperature": 1.0},
            requestMetadata={"use_case": "m13-finetune-data", "run_id": "finetune-data"},
        )
        text = "".join(block.get("text", "") for block in response["output"]["message"]["content"])
        return text, response.get("usage", {})

    return generate


def build(generate: Callable[[str], tuple[str, dict[str, int]]], *, seed: int = 13, on_batch: Callable[[dict[str, Any], int], None] | None = None) -> tuple[list[Example], dict[str, int]]:
    golden = {_norm(g["message"]) for g in config.golden("triage")}
    seen: set[str] = set()
    examples: list[Example] = []
    usage = {"inputTokens": 0, "outputTokens": 0, "requests": 0, "dropped": 0}
    for req in requests(seed):
        text, used = generate(req["prompt"])
        usage["inputTokens"] += int(used.get("inputTokens", 0))
        usage["outputTokens"] += int(used.get("outputTokens", 0))
        usage["requests"] += 1
        kept = 0
        for message in parse_messages(text):
            key = _norm(message)
            if key in seen or key in golden:
                usage["dropped"] += 1
                continue
            seen.add(key)
            eid = "ft-" + hashlib.sha256(key.encode()).hexdigest()[:12]
            examples.append(Example(eid, message, req["task_class"], req["priority"], req["scenario"]))
            kept += 1
        if on_batch:
            on_batch(req, kept)
    return examples, usage


def split(examples: Iterable[Example], *, validation_share: float = 0.1, seed: int = 13) -> tuple[list[Example], list[Example]]:
    items = sorted(examples, key=lambda e: e.id)
    random.Random(seed).shuffle(items)
    cut = max(1, int(len(items) * validation_share))
    return items[cut:], items[:cut]


def to_jsonl(examples: Iterable[Example]) -> bytes:
    return "".join(json.dumps(e.to_dict(), sort_keys=True) + "\n" for e in examples).encode()
