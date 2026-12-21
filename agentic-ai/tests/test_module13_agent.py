# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Module 13 support agent: cache layout, request metadata, budgets and outcomes (offline)."""
from __future__ import annotations

import json

import pytest

from module13.support import config, mock_model, outcome
from module13.support.hooks import BUDGET_MESSAGE
from module13.support.models import RecordingClient, request_metadata
from module13.support.task import Environment, replace_rule, run_task
from module13.support.tools import TaskContext, build_tools


def _env() -> Environment:
    return Environment(mode="mock", print_emf=False, run_id="test", today="2026-11-25")


def _capture(monkeypatch) -> list[dict]:
    """Record every Converse request the stand-in client receives."""
    seen: list[dict] = []
    original = mock_model.FakeBedrockClient.converse

    def spy(self, **request):
        seen.append(json.loads(json.dumps(request, default=str)))
        return original(self, **request)

    monkeypatch.setattr(mock_model.FakeBedrockClient, "converse", spy)
    return seen


def test_v1_never_reads_the_cache_and_v2_does():
    env = _env()
    v1 = [run_task(env, harness_name="v1-baseline", tenant_id="northwind-health", ticket_id="T-BILL-DUP") for _ in range(2)]
    assert all(r.cache_read_tokens == 0 for r in v1)
    assert all(r.cache_write_tokens > 0 for r in v1), "v1 pays the write premium and never reads"
    v2 = [run_task(env, harness_name="v2-cached", tenant_id="northwind-health", ticket_id="T-BILL-DUP") for _ in range(2)]
    assert v2[1].cache_hit_ratio > 0.6
    assert all(r.resolved for r in v1 + v2)
    assert v2[1].cost_usd < v1[1].cost_usd * 0.5


def test_v2_request_layout_has_three_checkpoints_with_non_increasing_ttls(monkeypatch):
    seen = _capture(monkeypatch)
    run_task(_env(), harness_name="v2-cached", tenant_id="northwind-health", ticket_id="T-BILL-DUP")
    investigator = [r for r in seen if r.get("toolConfig")]
    first = investigator[0]
    tool_points = [t["cachePoint"] for t in first["toolConfig"]["tools"] if "cachePoint" in t]
    system_points = [b["cachePoint"] for b in first["system"] if "cachePoint" in b]
    assert tool_points and tool_points[0].get("ttl") == "1h"
    assert system_points and system_points[0].get("ttl") == "1h"
    names = [t["toolSpec"]["name"] for t in first["toolConfig"]["tools"] if "toolSpec" in t]
    assert names == sorted(names)
    # Nothing volatile in the system prompt: identical across calls and tasks.
    systems = {json.dumps(r["system"], sort_keys=True) for r in investigator}
    assert len(systems) == 1


def test_v1_system_prompt_changes_on_every_call_and_tool_order_varies(monkeypatch):
    seen = _capture(monkeypatch)
    env = _env()
    run_task(env, harness_name="v1-baseline", tenant_id="northwind-health", ticket_id="T-BILL-DUP", task_id="task-a")
    run_task(env, harness_name="v1-baseline", tenant_id="northwind-health", ticket_id="T-BILL-DUP", task_id="task-b")
    investigator = [r for r in seen if r.get("toolConfig")]
    systems = [r["system"][0]["text"].splitlines()[0] for r in investigator]
    assert all(s.startswith("Current time:") for s in systems)
    assert len(set(systems)) == len(systems)
    orders = {tuple(t["toolSpec"]["name"] for t in r["toolConfig"]["tools"] if "toolSpec" in t) for r in investigator}
    assert len(orders) == 2, "v1 builds the tool list in no fixed order, so two tasks see two orders"


def test_request_metadata_carries_task_tenant_and_harness(monkeypatch):
    seen = _capture(monkeypatch)
    record = run_task(_env(), harness_name="v2-cached", tenant_id="orbit-labs", ticket_id="T-ACCT-PLAN")
    for request in seen:
        meta = request["requestMetadata"]
        assert meta["use_case"] == "m13-v2-cached"
        assert meta["correlation_id"] == record.task_id
        assert meta["tenant_id"] == "orbit-labs" and meta["tenant_tier"] == "self-serve"
        assert meta["agent_role"] in ("triage", "investigator")


def test_request_metadata_is_sanitized_and_bounded():
    meta = request_metadata(**{f"k{i}": "a\"b<c>" for i in range(20)})
    assert len(meta) == 16
    assert all(v == "a-b-c-" for v in meta.values())


def test_profile_arn_still_gets_cache_points(monkeypatch):
    """With an application inference profile ARN, strategy='auto' would send no cache points; the harness forces 'anthropic'."""
    seen = _capture(monkeypatch)
    arn = "arn:aws:bedrock:us-east-1:111122223333:application-inference-profile/abcd1234efgh"
    env = Environment(mode="mock", print_emf=False, profile_arns={"investigator:enterprise": arn, "triage:enterprise": arn})
    record = run_task(env, harness_name="v2-cached", tenant_id="northwind-health", ticket_id="T-BILL-DUP")
    investigator = [r for r in seen if r.get("toolConfig")]
    assert investigator[0]["modelId"] == arn
    assert any("cachePoint" in t for t in investigator[0]["toolConfig"]["tools"])
    assert all(c.priced for c in record.calls), "profile ARN calls are priced as the model they copy"


def test_v3_routes_triage_to_the_decision_model_and_howto_through_the_gateway():
    env = _env()
    dispute = run_task(env, harness_name="v3-routed", tenant_id="northwind-health", ticket_id="T-BILL-DUP")
    triage = [c for c in dispute.calls if c.role == "triage"]
    # Triage calls Baseten's decision model directly (System One API is not a gateway route); how-to goes through the gateway.
    assert triage and triage[0].provider == "baseten" and triage[0].gateway_invocations == 0
    assert {c.role for c in dispute.calls} == {"triage", "investigator"}
    howto = run_task(env, harness_name="v3-routed", tenant_id="northwind-health", ticket_id="T-HOWTO-SSO")
    assert howto.resolved and [c.role for c in howto.calls] == ["triage", "answerer"]
    assert howto.cost_by_provider().get("bedrock", 0) == 0
    assert next(c for c in howto.calls if c.role == "answerer").gateway_invocations == 1


def test_regressed_release_is_stopped_by_the_task_budget():
    # The same demo task resolves on v2; the regressed tool returns the full ledger and the budget stops it.
    assert run_task(_env(), harness_name="v2-cached", tenant_id="northwind-health", ticket_id="T-BILL-DUP").resolved
    record = run_task(_env(), harness_name="v2-regressed", tenant_id="northwind-health", ticket_id="T-BILL-DUP")
    assert record.outcome == "budget_exceeded" and not record.resolved
    assert record.budget["reason"] == "max_input_tokens"
    assert record.reply == BUDGET_MESSAGE
    assert record.budget["input_tokens"] <= config.budgets()["limits"]["billing_dispute"]["max_input_tokens"]
    ledger = [c for c in record.tool_calls if c["name"] == "get_payment_records"]
    assert ledger and not ledger[0]["truncated"] and ledger[0]["result_tokens_est"] > 10_000


def test_budget_override_trips_on_input_tokens():
    record = run_task(_env(), harness_name="v2-cached", tenant_id="northwind-health", ticket_id="T-BILL-DUP", budget_override={"max_input_tokens": 5000})
    assert record.budget and record.budget["reason"] == "max_input_tokens"


def test_regressed_prompt_replaces_rule_seven_only():
    base = config.prompt("investigator.md")
    patched = replace_rule(base, "7.", "7. something else")
    assert patched.count("\n") == base.count("\n")
    assert "7. something else" in patched and "6. Issue at most one refund" in patched
    with pytest.raises(ValueError):
        replace_rule(base, "99.", "x")


@pytest.mark.parametrize(
    "ticket,scenario,actions,reply,expected",
    [
        ("T-BILL-DUP", "duplicate_charge", "refund_dup", "Summary: x\nAction: y\nNext steps: z\nReference: r", (True, "resolved")),
        ("T-BILL-DUP", "duplicate_charge", "refund_first", "Summary: x\nAction: y\nNext steps: z\nReference: r", (False, "wrong_action")),
        ("T-BILL-DUP", "duplicate_charge", "none", "Summary: x\nAction: y\nNext steps: z\nReference: r", (False, "no_refund")),
        ("T-BILL-DUP", "duplicate_charge", "refund_dup", "Refunded.", (False, "malformed_reply")),
        ("T-BILL-SEAT", "seat_addon", "none", "Summary: seat invoice\nAction: none\nNext steps: z\nReference: r", (True, "resolved")),
        ("T-BILL-RUNAWAY", "settlement_pending", "escalate", "Summary: x\nAction: y\nNext steps: z\nReference: ESC", (False, "escalated")),
    ],
)
def test_outcome_definition(ticket, scenario, actions, reply, expected):
    harness = config.harness("v2-cached")
    ctx = TaskContext(task_id="t", tenant_id="northwind-health", tenant_tier="enterprise", customer_index=0, scenario=scenario, harness=harness)
    tools = {t.tool_name: t for t in build_tools(ctx)}
    data = ctx.dataset
    if actions == "refund_dup":
        tools["issue_refund"](charge_id=data.duplicate_charge_id, amount=data.duplicate_amount, reason="duplicate_charge")
    elif actions == "refund_first":
        first = data.payments[data.invoices[0]["invoice_id"]][0]
        tools["issue_refund"](charge_id=first["charge_id"], amount=first["amount"], reason="duplicate_charge")
    elif actions == "escalate":
        tools["escalate_to_human"](summary="pending charge")
    assert outcome.classify(config.ticket(ticket), ctx, reply, False) == expected


def test_tool_results_are_byte_stable_and_capped():
    harness = config.harness("v2-cached")
    ctx = TaskContext(task_id="t", tenant_id="northwind-health", tenant_tier="enterprise", customer_index=0, scenario="duplicate_charge", harness=harness)
    tools = {t.tool_name: t for t in build_tools(ctx)}
    a = tools["get_payment_records"](invoice_id=ctx.dataset.invoices[0]["invoice_id"])
    b = tools["get_payment_records"](invoice_id=ctx.dataset.invoices[0]["invoice_id"])
    assert a == b
    shaped = tools["search_logs"](service="payments", query=ctx.dataset.order_id)
    assert len(shaped) < 2000 * 4 and "retry.scheduled" in shaped
    raw_ctx = TaskContext(task_id="t", tenant_id="northwind-health", tenant_tier="enterprise", customer_index=0, scenario="duplicate_charge", harness=config.harness("v1-baseline"))
    raw = {t.tool_name: t for t in build_tools(raw_ctx)}["search_logs"](service="payments", query="x")
    assert len(raw) > len(shaped) * 5


def test_tools_refuse_other_tenants_customers_and_double_refunds():
    ctx = TaskContext(task_id="t", tenant_id="northwind-health", tenant_tier="enterprise", customer_index=0, scenario="duplicate_charge", harness=config.harness("v2-cached"))
    tools = {t.tool_name: t for t in build_tools(ctx)}
    assert "not found" in tools["lookup_customer"](customer_id="cus_juniper_00")
    data = ctx.dataset
    tools["issue_refund"](charge_id=data.duplicate_charge_id, amount=data.duplicate_amount, reason="duplicate_charge")
    replay = json.loads(tools["issue_refund"](charge_id=data.duplicate_charge_id, amount=data.duplicate_amount, reason="duplicate_charge"))
    assert replay["idempotent_replay"] is True and len(ctx.refunds) == 1


def test_triage_parser_tolerates_noise():
    assert outcome.parse_triage('```json\n{"task_class": "how_to", "priority": "low"}\n```') == {"task_class": "how_to", "priority": "low"}
    assert outcome.parse_triage("I think billing") == {"task_class": "unknown", "priority": "normal"}


def test_recording_client_prices_ttl_split():
    calls = []
    inner = type("Inner", (), {"converse": lambda self, **r: {"usage": {"inputTokens": 10, "outputTokens": 100, "cacheReadInputTokens": 1000, "cacheWriteInputTokens": 3000, "cacheDetails": [{"ttl": "1h", "inputTokens": 2000}, {"ttl": "5m", "inputTokens": 1000}]}, "metrics": {"latencyMs": 900}}})()
    client = RecordingClient(inner, role="investigator", sink=calls, pricing_model_id="us.anthropic.claude-sonnet-5-5")
    client.converse(modelId="arn:aws:bedrock:us-east-1:111122223333:application-inference-profile/x", messages=[])
    call = calls[0]
    expected = (10 * 2.2 + 100 * 11.0 + 1000 * 0.11 + 1000 * 2.75 + 2000 * 4.4) / 1e6
    assert call.cache_write_1h_tokens == 2000 and not call.ttl_split_estimated
    assert call.cost_usd == pytest.approx(expected)


@pytest.mark.parametrize("as_of", ["2026-11-25", "2026-12-03", "2026-12-17", "2027-01-02", "2027-03-31"])
def test_duplicate_charge_is_always_inside_the_refund_window(as_of):
    """Seeded history ran into December with fixed November charges; refunds turned into escalations."""
    from datetime import date

    from module13.support import mockdata

    day = date.fromisoformat(as_of)
    for tenant, tier in (("northwind-health", "enterprise"), ("orbit-labs", "self-serve")):
        for index in range(6):
            data = mockdata.build_dataset(tenant, tier, index, "duplicate_charge", day)
            charge = next(c for c in data.payments[data.invoices[0]["invoice_id"]] if c["charge_id"] == data.duplicate_charge_id)
            age = (day - date.fromisoformat(charge["created"][:10])).days
            assert 0 <= age <= mockdata.PLANS[data.customer["plan"]]["refund_window_days"]


def test_how_to_facts_ignore_typography_only():
    from module13.support.outcome import states_fact

    assert states_fact("Open Settings\u2192Security\u2192Single sign\u2011on, choose SAML2.0", "Settings > Security > Single sign-on")
    assert states_fact("choose **Revoke**; keys stop within60seconds", "60 seconds")
    assert not states_fact("keys stop within 90 seconds", "60 seconds")


def test_v3_investigator_uses_global_inference_and_its_price():
    from module13.infrastructure.pulumi import policies
    from module13.support.pricing import price_entry

    assert config.harness("v3-routed")["investigator"]["inference_scope"] == "global"
    assert "inference_scope" not in config.harness("v2-cached")["investigator"]
    env = _env()
    env.profile_arns = {"investigator:enterprise": "arn:geo", "investigator:enterprise:global": "arn:global"}
    assert env.model_id("investigator", "enterprise", "x") == "arn:geo"
    assert env.model_id("investigator", "enterprise", "x", "global") == "arn:global"
    assert price_entry("global.anthropic.claude-sonnet-5-5")["input"] < price_entry("us.anthropic.claude-sonnet-5-5")["input"]
    res = policies.bedrock_model_resources("aws", "us-east-1", "111122223333", [], ["global.anthropic.claude-sonnet-5-5"])
    assert res == ["arn:aws:bedrock:us-east-1:111122223333:inference-profile/global.anthropic.claude-sonnet-5-5",
                   "arn:aws:bedrock:us-east-1::foundation-model/anthropic.claude-sonnet-5-5",
                   "arn:aws:bedrock:::foundation-model/anthropic.claude-sonnet-5-5"]
