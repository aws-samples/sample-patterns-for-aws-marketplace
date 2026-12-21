# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Native AgentCore Gateway rules for approved routes, with a dry-run diff.

An approved route becomes one gateway rule: ``matchModels`` on the role's
alias (for example ``m13-triage-small``), a static route to the Baseten target
and model the evaluation admitted, and a fallback to a Bedrock model on 429,
5XX, connection errors and a first-byte timeout, with the circuit breaker off
so only failed requests move. Rule ownership and change detection:
the description is ``m13:v1:`` plus 16
hex characters of the SHA-256 of the canonical conditions and actions, and
rules without that prefix (or with a ``system`` block) are never touched.

No Terraform or Pulumi provider supports ``matchModels`` or fallback yet, so
rules are written with boto3 (botocore 1.43.118 or later).
"""
from __future__ import annotations

import hashlib
import uuid
import json
import time
from dataclasses import dataclass, field
from typing import Any

OWNER_PREFIX = "m13:"
DESCRIPTION_VERSION = "v1:"
PRIORITIES = {"triage": 100, "howto": 110}
TRIGGERS = {"statusCodes": ["429", "5XX"], "errors": ["CONNECTION_ERROR", "FIRST_BYTE_TIMEOUT"]}
FIRST_BYTE_TIMEOUT_MS = 4000


def content_hash(conditions: Any, actions: Any) -> str:
    canonical = json.dumps({"conditions": conditions, "actions": actions}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]


def render(approval: dict[str, Any]) -> dict[str, Any]:
    """The gateway rule body for one approval: {priority, description, conditions, actions}."""
    primary = approval["primary"]
    fallbacks = approval.get("fallback") or []
    conditions = [{"matchModels": {"anyOf": [{"value": approval["alias"], "operator": "StringEquals"}]}}]
    route: dict[str, Any] = {"targetName": primary["target"], "model": primary["model"]}
    if fallbacks:
        route["fallback"] = {
            "triggerOn": TRIGGERS,
            "firstByteTimeoutMilliseconds": FIRST_BYTE_TIMEOUT_MS,
            "circuitBreaker": {"mode": "DISABLED"},
            "targetFallback": [{"targetName": f["target"], "model": f["model"]} for f in fallbacks],
        }
    actions = [{"routeToTarget": {"staticRoute": route}}]
    return {
        "priority": PRIORITIES.get(approval["use_case"], 200),
        "description": OWNER_PREFIX + DESCRIPTION_VERSION + content_hash(conditions, actions) + f" {approval['use_case']} {approval.get('evaluation_id', '')}"[:200],
        "conditions": conditions,
        "actions": actions,
    }


def owned(rule: dict[str, Any]) -> bool:
    return str(rule.get("description", "")).startswith(OWNER_PREFIX) and not rule.get("system")


def alias_of(rule: dict[str, Any]) -> str | None:
    for condition in rule.get("conditions") or []:
        models = (condition or {}).get("matchModels")
        if models and models.get("anyOf"):
            return models["anyOf"][0].get("value")
    return None


def described_hash(rule: dict[str, Any]) -> str | None:
    """The hash an owned rule's description carries. The service may normalize the stored body, so compare this, not a re-hash."""
    desc = str(rule.get("description", ""))
    head = OWNER_PREFIX + DESCRIPTION_VERSION
    return desc[len(head): len(head) + 16] if desc.startswith(head) else None


@dataclass
class Plan:
    create: list[dict[str, Any]] = field(default_factory=list)
    update: list[tuple[dict[str, Any], dict[str, Any]]] = field(default_factory=list)  # (live, desired)
    delete: list[dict[str, Any]] = field(default_factory=list)
    unchanged: list[dict[str, Any]] = field(default_factory=list)
    foreign: list[dict[str, Any]] = field(default_factory=list)

    @property
    def changes(self) -> int:
        return len(self.create) + len(self.update) + len(self.delete)

    def to_dict(self) -> dict[str, Any]:
        def brief(rule: dict[str, Any]) -> dict[str, Any]:
            return {k: rule.get(k) for k in ("ruleId", "priority", "description", "conditions", "actions") if rule.get(k) is not None}

        return {
            "create": [brief(r) for r in self.create],
            "update": [{"before": brief(a), "after": brief(b)} for a, b in self.update],
            "delete": [brief(r) for r in self.delete],
            "unchanged": [brief(r) for r in self.unchanged],
            "foreign": [{"ruleId": r.get("ruleId"), "priority": r.get("priority")} for r in self.foreign],
        }


def plan(live_rules: list[dict[str, Any]], approvals: list[dict[str, Any]]) -> Plan:
    desired = {a["alias"]: render(a) for a in approvals}
    result = Plan()
    seen: set[str] = set()
    for rule in live_rules:
        if not owned(rule):
            result.foreign.append(rule)
            continue
        alias = alias_of(rule)
        want = desired.get(alias or "")
        if want is None or alias in seen:
            result.delete.append(rule)
            continue
        seen.add(alias or "")
        if described_hash(rule) == content_hash(want["conditions"], want["actions"]) and rule.get("priority") == want["priority"]:
            result.unchanged.append(rule)
        else:
            result.update.append((rule, {**want, "ruleId": rule.get("ruleId")}))
    for alias, want in desired.items():
        if alias not in seen:
            result.create.append(want)
    return result


class GatewayRules:
    """List and change the rules on one gateway (boto3 bedrock-agentcore-control client)."""

    def __init__(self, control: Any, gateway_id: str, sleep=time.sleep) -> None:
        self.control = control
        self.gateway_id = gateway_id
        self.sleep = sleep

    def list(self) -> list[dict[str, Any]]:
        rules: list[dict[str, Any]] = []
        token = None
        while True:
            kwargs: dict[str, Any] = {"gatewayIdentifier": self.gateway_id, "maxResults": 50}
            if token:
                kwargs["nextToken"] = token
            page = self.control.list_gateway_rules(**kwargs)
            for summary in page.get("gatewayRules", []):
                rule_id = summary.get("ruleId")
                full = summary if "actions" in summary else self.control.get_gateway_rule(gatewayIdentifier=self.gateway_id, ruleId=rule_id)
                rules.append(full)
            token = page.get("nextToken")
            if not token:
                return rules

    def wait(self, rule_id: str, *, gone: bool = False, timeout_s: float = 90) -> dict[str, Any] | None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            try:
                rule = self.control.get_gateway_rule(gatewayIdentifier=self.gateway_id, ruleId=rule_id)
            except self.control.exceptions.ResourceNotFoundException:
                return None if gone else {}
            status = str(rule.get("status", "")).upper()
            if not gone and status in ("ACTIVE", "READY"):
                return rule
            if not gone and status.endswith("FAILED"):
                raise RuntimeError(f"gateway rule {rule_id} is {status}")
            self.sleep(2)
        raise TimeoutError(f"gateway rule {rule_id} did not settle in {timeout_s:.0f}s")

    def apply(self, the_plan: Plan) -> dict[str, int]:
        done = {"create": 0, "update": 0, "delete": 0}
        for rule in the_plan.delete:
            self.control.delete_gateway_rule(gatewayIdentifier=self.gateway_id, ruleId=rule["ruleId"])
            self.wait(rule["ruleId"], gone=True)
            done["delete"] += 1
        for _live, want in the_plan.update:
            self.control.update_gateway_rule(gatewayIdentifier=self.gateway_id, ruleId=want["ruleId"], priority=want["priority"], conditions=want["conditions"], actions=want["actions"], description=want["description"])
            self.wait(want["ruleId"])
            done["update"] += 1
        # The client token makes a retry of this apply idempotent. It is salted per apply, because the gateway
        # remembers tokens of deleted rules: after `demo reset`, recreating a rule with an unsalted token fails
        # with ConflictException ("Client token ... was already used for a different operation").
        salt = uuid.uuid4().hex
        for want in the_plan.create:
            token = hashlib.sha256(f"{self.gateway_id}|{want['description']}|{salt}".encode()).hexdigest()[:40]
            out = self.control.create_gateway_rule(gatewayIdentifier=self.gateway_id, clientToken=token, priority=want["priority"], conditions=want["conditions"], actions=want["actions"], description=want["description"])
            self.wait(out["ruleId"])
            done["create"] += 1
        return done


def approval_from_evaluation(evaluation: dict[str, Any], candidate: str, arms: dict[str, Any], fallback: str | None = None, approved_by: str = "operator") -> dict[str, Any]:
    """Turn an admitted candidate of an evaluation into an approval record."""
    if evaluation.get("status") != "ok":
        raise ValueError(f"evaluation {evaluation.get('evaluation_id')} ended {evaluation.get('status')}; nothing to approve")
    if candidate not in evaluation.get("admitted", []):
        raise ValueError(f"candidate {candidate!r} was not admitted by {evaluation.get('evaluation_id')} (admitted: {evaluation.get('admitted')})")
    arm = arms[candidate]
    fallback_name = fallback or ("haiku" if "haiku" in evaluation.get("admitted", []) and candidate != "haiku" else "incumbent")
    fb = arms[fallback_name]
    return {
        "use_case": evaluation["use_case"],
        "alias": evaluation["alias"],
        "primary": {"target": arm.target, "model": arm.model},
        "fallback": [{"target": fb.target, "model": fb.model}],
        "evaluation_id": evaluation["evaluation_id"],
        "approved_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "approved_by": approved_by,
    }
