# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Admit a cheaper model for a role only when an evaluation says it is non-inferior.

The rule: replay a golden
set on the incumbent and on each candidate with the exact production request
body, through the same gateway, and admit a candidate only when

- its pass rate is non-inferior to the incumbent's (the lower end of the 95%
  paired-bootstrap interval of the difference is at least ``-margin`` points), and
- its mean cost per request is at most ``max_cost_ratio`` times the incumbent's.

A scorer sanity floor ends the evaluation without a recommendation when the
incumbent itself passes too few items (the router's ``scorer_suspect`` lesson).

Every arm is called through the AgentCore Gateway with a target-qualified
model ID (``bedrock/<model>``, ``baseten/<model>``), so the only difference
between arms is the model. Scoring is deterministic: exact task-class match for
triage; article citation plus required facts for how-to answers.
"""
from __future__ import annotations

import json
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from ..support import config, outcome
from ..support.models import GatewayError, GatewaySend, message_text, messages_body
from ..support.pricing import ModelCall, price_call
from ..support.tools import best_article, estimate_tokens
from . import stats

SCORER_FLOOR = 0.5
USE_CASES = {
    "triage": {"alias": "m13-triage-small", "prompt": "triage.md", "golden": "triage", "max_tokens": 256},
    "howto": {"alias": "m13-howto-small", "prompt": "answerer.md", "golden": "howto", "max_tokens": 600},
}


@dataclass(frozen=True)
class Arm:
    name: str
    target: str  # gateway target name
    model: str  # model ID at the provider
    price_model: str

    @property
    def qualified(self) -> str:
        if self.target == "bedrock-import":
            return self.price_model
        if self.target == "baseten-decision":
            return f"baseten/{self.model}"  # the imported model's ARN carries the account ID; never show it
        return f"{self.target}/{self.model}"


TUNED_PRICE_KEY = "bedrock-import/m13-triage-qwen3-4b"
DECISION_MODEL = "decision-models/baseten-elephant-9b-latest"
DIRECT_TARGETS = ("bedrock-import", "baseten-decision")  # called directly, not through the gateway


def default_arms(baseten_model: str, frontier: str | None = None, tuned_model_arn: str | None = None) -> dict[str, Arm]:
    frontier = frontier or config.harness_file()["frontier_model"]
    arms = {
        "incumbent": Arm("incumbent", "bedrock", frontier, frontier),
        "baseten": Arm("baseten", "baseten", baseten_model, baseten_model),
        "haiku": Arm("haiku", "bedrock", "us.anthropic.claude-haiku-5-5", "us.anthropic.claude-haiku-5-5"),
    }
    # Baseten's decision model (System One API): a purpose-built classifier, triage only, called directly.
    arms["decision"] = Arm("decision", "baseten-decision", DECISION_MODEL, DECISION_MODEL)
    if tuned_model_arn:
        # Called with InvokeModel, not through the gateway; priced per request at the reference steady volume (prices.json).
        arms["tuned"] = Arm("tuned", "bedrock-import", tuned_model_arn, TUNED_PRICE_KEY)
    return arms


def build_request(use_case: str, item: dict[str, Any], model: str) -> dict[str, Any]:
    spec = USE_CASES[use_case]
    system = config.prompt(spec["prompt"])
    if use_case == "triage":
        user = item["message"]
    else:
        article = best_article(item["question"])
        article_text = f"Article {article['id']}: {article['title']}\n{article['body']}" if article else "No article found."
        user = f"Question: {item['question']}\n\n{article_text}"
    return messages_body(model, system, user, spec["max_tokens"])


def score(use_case: str, item: dict[str, Any], text: str) -> bool:
    if use_case == "triage":
        return outcome.parse_triage(text)["task_class"] == item["task_class"]
    article = next(a for a in config.help_center() if a["id"] == item["article"])
    # The same check as the Runtime's outcome classifier, so the gate and the history score alike.
    facts = sum(1 for fact in article["required_facts"] if outcome.states_fact(text, fact))
    return item["article"] in text and facts >= 2


def estimate(use_case: str, arms: list[Arm], items: list[dict[str, Any]]) -> dict[str, Any]:
    """Spend estimate before any call (prices from config/prices.json; output assumed at max_tokens / 4)."""
    spec = USE_CASES[use_case]
    total = 0.0
    per_arm = {}
    for arm in arms:
        cost = 0.0
        for item in items:
            body = build_request(use_case, item, arm.qualified)
            call = ModelCall(role=use_case, provider="", model_id=arm.price_model, transport="estimate", input_tokens=estimate_tokens(body["system"] + json.dumps(body["messages"])), output_tokens=spec["max_tokens"] // 4, gateway_invocations=0 if arm.target in DIRECT_TARGETS else 1)
            cost += price_call(call).cost_usd
        per_arm[arm.name] = round(cost, 6)
        total += cost
    return {"use_case": use_case, "items": len(items), "arms": [a.name for a in arms], "calls": len(items) * len(arms), "estimate_usd": round(total, 6), "per_arm_usd": per_arm}


def run(
    use_case: str,
    arms: list[Arm],
    send_for: Callable[[Arm], GatewaySend],
    *,
    items: list[dict[str, Any]] | None = None,
    margin_points: float = 5.0,
    max_cost_ratio: float = 0.5,
    evaluation_id: str | None = None,
    sleep_s: float = 0.0,
) -> dict[str, Any]:
    if use_case not in USE_CASES:
        raise ValueError(f"use case must be one of {sorted(USE_CASES)}")
    if not arms or arms[0].name != "incumbent":
        raise ValueError("the first arm must be the incumbent")
    items = items if items is not None else config.golden(USE_CASES[use_case]["golden"])
    evaluation_id = evaluation_id or f"eval-{use_case}-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:6]}"
    rows: list[dict[str, Any]] = []
    results: dict[str, dict[str, Any]] = {}
    for arm in arms:
        send = send_for(arm)
        passes: list[int] = []
        costs: list[float] = []
        latencies: list[float] = []
        errors = 0
        served: dict[str, int] = {}
        for item in items:
            body = build_request(use_case, item, arm.qualified)
            try:
                response, latency = send(body)
            except GatewayError as error:
                errors += 1
                passes.append(0)
                rows.append({"item": item["id"], "arm": arm.name, "pass": False, "error": f"HTTP {error.status}"})
                continue
            except (TimeoutError, OSError) as error:  # a request that never answers counts as a failed item
                errors += 1
                passes.append(0)
                rows.append({"item": item["id"], "arm": arm.name, "pass": False, "error": type(error).__name__})
                continue
            text = message_text(response)
            ok = score(use_case, item, text)
            usage = response.get("usage") or {}
            call = price_call(ModelCall(role=use_case, provider="", model_id=arm.price_model, transport="gateway-messages", input_tokens=int(usage.get("input_tokens", 0)), output_tokens=int(usage.get("output_tokens", 0)), gateway_invocations=0 if arm.target in DIRECT_TARGETS else 1))
            passes.append(1 if ok else 0)
            costs.append(call.cost_usd)
            latencies.append(latency)
            model_name = str(response.get("model") or arm.model)
            served[model_name] = served.get(model_name, 0) + 1
            rows.append({"item": item["id"], "arm": arm.name, "pass": ok, "cost_usd": round(call.cost_usd, 8), "latency_ms": round(latency, 1), "output_tokens": call.output_tokens})
            if sleep_s:
                time.sleep(sleep_s)
        n = len(items)
        lo, hi = stats.clopper_pearson(sum(passes), n)
        results[arm.name] = {
            "arm": arm.name,
            "model": arm.qualified,
            "passes": sum(passes),
            "n": n,
            "pass_share": round(sum(passes) / n, 4),
            "pass_ci95": [round(lo, 4), round(hi, 4)],
            "mean_cost_usd": round(sum(costs) / len(costs), 10) if costs else None,
            "cost_per_1k_usd": round(1000 * sum(costs) / len(costs), 4) if costs else None,
            "latency_p50_ms": round(stats.percentile(latencies, 0.5), 1),
            "latency_p95_ms": round(stats.percentile(latencies, 0.95), 1),
            "errors": errors,
            "served_models": served,
            "_passes": passes,
        }
    incumbent = results["incumbent"]
    comparisons: dict[str, Any] = {}
    status = "ok"
    if incumbent["pass_share"] < SCORER_FLOOR:
        status = "insufficient:scorer_suspect"
    for arm in arms[1:]:
        cand = results[arm.name]
        diff, lower, upper = stats.paired_difference(cand["_passes"], incumbent["_passes"])
        ratio = (cand["mean_cost_usd"] / incumbent["mean_cost_usd"]) if cand["mean_cost_usd"] is not None and incumbent["mean_cost_usd"] else None
        non_inferior = lower >= -margin_points
        cheap = ratio is not None and ratio <= max_cost_ratio
        comparisons[arm.name] = {
            "difference_points": round(diff, 2),
            "difference_ci95": [round(lower, 2), round(upper, 2)],
            "non_inferior": non_inferior,
            "cost_ratio": round(ratio, 4) if ratio is not None else None,
            "cost_ok": cheap,
            "latency_p50_ratio": round(cand["latency_p50_ms"] / incumbent["latency_p50_ms"], 3) if incumbent["latency_p50_ms"] else None,
            "admit": status == "ok" and non_inferior and cheap and cand["errors"] == 0,
        }
    for value in results.values():
        value.pop("_passes")
    admitted = [name for name in comparisons if comparisons[name]["admit"]]
    return {
        "evaluation_id": evaluation_id,
        "use_case": use_case,
        "latest_key": f"{use_case}:tuned" if "tuned" in results else use_case,  # a decision-model arm is part of the main triage evaluation
        "alias": USE_CASES[use_case]["alias"],
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "status": status,
        "decision_rule": {"margin_points": margin_points, "max_cost_ratio": max_cost_ratio, "scorer_floor": SCORER_FLOOR, "interval": "paired bootstrap, 95%, 4000 resamples, seed 20261125"},
        "arms": results,
        "comparisons": comparisons,
        "admitted": admitted,
        "items": rows,
    }
