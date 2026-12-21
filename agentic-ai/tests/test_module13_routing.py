# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Module 13 routing: evaluation statistics, admission, and native gateway rule plans (offline)."""
from __future__ import annotations

import json

import pytest

from module13.routing import evaluate, rules, stats
from module13.support import mock_model


def test_clopper_pearson_known_values():
    lo, hi = stats.clopper_pearson(10, 10)
    assert lo == pytest.approx(0.6915, abs=1e-3) and hi == 1.0
    lo, hi = stats.clopper_pearson(0, 20)
    assert lo == 0.0 and hi == pytest.approx(0.1684, abs=1e-3)
    lo, hi = stats.clopper_pearson(7, 10)
    assert lo == pytest.approx(0.3475, abs=1e-3) and hi == pytest.approx(0.9333, abs=1e-3)


def test_paired_difference_is_deterministic():
    cand = [1] * 36 + [0] * 4
    inc = [1] * 40
    first = stats.paired_difference(cand, inc)
    assert first == stats.paired_difference(cand, inc)
    assert first[0] == pytest.approx(-10.0) and first[1] < -10.0 < first[2] <= 0.0


def _arms():
    a = evaluate.default_arms("openai/gpt-oss-120b")
    return [a["incumbent"], a["baseten"], a["haiku"]]


def test_offline_evaluation_admits_equal_and_cheaper_candidates():
    result = evaluate.run("triage", _arms(), lambda arm: mock_model.FakeGatewayMessages(arm.model))
    assert result["status"] == "ok"
    assert set(result["admitted"]) == {"baseten", "haiku"}
    assert result["comparisons"]["baseten"]["cost_ratio"] < 0.1
    assert result["arms"]["incumbent"]["n"] == 40


def test_evaluation_rejects_an_inferior_candidate():
    class Worse(mock_model.FakeGatewayMessages):
        def __call__(self, body):
            response, latency = super().__call__(body)
            if self.served_model.startswith("openai/"):
                response["content"][0]["text"] = '{"task_class": "account_question", "priority": "normal"}'
            return response, latency

    result = evaluate.run("triage", _arms(), lambda arm: Worse(arm.model))
    assert "baseten" not in result["admitted"] and "haiku" in result["admitted"]
    assert result["comparisons"]["baseten"]["non_inferior"] is False


def test_scorer_floor_blocks_recommendations():
    class Broken(mock_model.FakeGatewayMessages):
        def __call__(self, body):
            response, latency = super().__call__(body)
            response["content"][0]["text"] = "no json here"
            return response, latency

    result = evaluate.run("triage", _arms(), lambda arm: Broken(arm.model))
    assert result["status"] == "insufficient:scorer_suspect" and result["admitted"] == []
    with pytest.raises(ValueError):
        rules.approval_from_evaluation(result, "baseten", evaluate.default_arms("openai/gpt-oss-120b"))


def test_cost_ceiling_blocks_an_expensive_candidate():
    result = evaluate.run("triage", _arms(), lambda arm: mock_model.FakeGatewayMessages(arm.model), max_cost_ratio=0.01)
    assert result["admitted"] == []


def test_estimate_counts_every_arm():
    items = [{"id": "x", "message": "How do I set up SSO?", "task_class": "how_to"}] * 3
    est = evaluate.estimate("triage", _arms(), items)
    assert est["calls"] == 9 and est["per_arm_usd"]["incumbent"] > est["per_arm_usd"]["baseten"]


def _approval(model="openai/gpt-oss-120b", use_case="triage"):
    return {"use_case": use_case, "alias": f"m13-{use_case}-small", "primary": {"target": "baseten", "model": model}, "fallback": [{"target": "bedrock", "model": "us.anthropic.claude-haiku-5-5"}], "evaluation_id": "eval-1"}


def test_rendered_rule_matches_the_api_shape():
    rule = rules.render(_approval())
    assert rule["conditions"] == [{"matchModels": {"anyOf": [{"value": "m13-triage-small", "operator": "StringEquals"}]}}]
    route = rule["actions"][0]["routeToTarget"]["staticRoute"]
    assert route["targetName"] == "baseten" and route["model"] == "openai/gpt-oss-120b"
    assert route["fallback"]["circuitBreaker"] == {"mode": "DISABLED"}
    assert "400" not in route["fallback"]["triggerOn"]["statusCodes"], "a 400 is a settings error; falling back would hide it"
    assert rule["description"].startswith("m13:v1:") and len(rule["description"]) <= 256


def test_plan_create_update_unchanged_delete_and_foreign():
    live_same = dict(rules.render(_approval()), ruleId="r1")
    live_old = dict(rules.render(_approval(model="zai-org/GLM-5.3-Flash")), ruleId="r1")
    stale = dict(rules.render(_approval(use_case="howto")), ruleId="r2")
    foreign = {"ruleId": "r9", "priority": 5, "description": "someone else", "conditions": [], "actions": []}
    assert len(rules.plan([], [_approval()]).create) == 1
    assert len(rules.plan([live_same], [_approval()]).unchanged) == 1
    assert len(rules.plan([live_old], [_approval()]).update) == 1
    plan = rules.plan([live_same, stale, foreign], [_approval()])
    assert [r["ruleId"] for r in plan.delete] == ["r2"] and plan.foreign == [foreign] and plan.changes == 1


def test_plan_compares_the_described_hash_not_a_rehash():
    """The service may add defaults to the stored body; the hash in the description is what we wrote."""
    live = dict(rules.render(_approval()), ruleId="r1")
    live["actions"][0]["routeToTarget"]["staticRoute"]["fallback"]["targetFallback"][0]["firstByteTimeoutMilliseconds"] = 1000
    assert len(rules.plan([live], [_approval()]).unchanged) == 1


class FakeControl:
    class exceptions:
        class ResourceNotFoundException(Exception):
            pass

    def __init__(self, rules_=None):
        self.rules = {r["ruleId"]: dict(r) for r in (rules_ or [])}
        self.calls = []

    def list_gateway_rules(self, **kw):
        return {"gatewayRules": list(self.rules.values())}

    def get_gateway_rule(self, gatewayIdentifier, ruleId):
        if ruleId not in self.rules:
            raise self.exceptions.ResourceNotFoundException()
        return {**self.rules[ruleId], "status": "ACTIVE"}

    def create_gateway_rule(self, **kw):
        self.calls.append(("create", kw))
        rid = f"r{len(self.rules) + 10}"
        self.rules[rid] = {"ruleId": rid, **{k: v for k, v in kw.items() if k in ("priority", "description", "conditions", "actions")}}
        return {"ruleId": rid}

    def update_gateway_rule(self, **kw):
        self.calls.append(("update", kw))
        self.rules[kw["ruleId"]].update({k: v for k, v in kw.items() if k in ("priority", "description", "conditions", "actions")})

    def delete_gateway_rule(self, gatewayIdentifier, ruleId):
        self.calls.append(("delete", ruleId))
        del self.rules[ruleId]


def test_apply_writes_and_is_idempotent():
    control = FakeControl()
    gw = rules.GatewayRules(control, "gw-0123456789", sleep=lambda s: None)
    assert gw.apply(rules.plan(gw.list(), [_approval()])) == {"create": 1, "update": 0, "delete": 0}
    assert rules.plan(gw.list(), [_approval()]).changes == 0
    gw.apply(rules.plan(gw.list(), []))
    assert control.rules == {}
    create = next(kw for op, kw in control.calls if op == "create")
    assert len(create["clientToken"]) >= 33


def test_approval_requires_an_admitted_candidate():
    result = evaluate.run("howto", _arms(), lambda arm: mock_model.FakeGatewayMessages(arm.model))
    approval = rules.approval_from_evaluation(result, "baseten", evaluate.default_arms("openai/gpt-oss-120b"))
    assert approval["primary"] == {"target": "baseten", "model": "openai/gpt-oss-120b"}
    assert approval["fallback"][0]["model"] == "us.anthropic.claude-haiku-5-5"
    result["admitted"] = ["haiku"]
    with pytest.raises(ValueError):
        rules.approval_from_evaluation(result, "baseten", evaluate.default_arms("openai/gpt-oss-120b"))
    json.dumps(approval)
