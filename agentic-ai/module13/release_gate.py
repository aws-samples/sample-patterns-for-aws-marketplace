# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Release gate on CloudWatch Omni experiments: a harness version must pass before it takes traffic.

Each gate run replays a fixed set of support tasks on the candidate harness through the deployed AgentCore
Runtime, scores every case with deterministic evaluators (no model judges), reports the results to an Omni
experiment ("report results from your own evaluation code") and returns Omni's verdict:

- ``m13.resolved`` (1 or 0): the task's outcome check, the same definition as the per-task records.
- ``m13.cost_vs_budget`` (lower is better): the task's cost divided by its class's cost budget, taken from
  measured history (p99 x 1.5 of resolved live tasks, like the TaskBudget limits).

The rule: every case within its cost budget, at least 5 of 6 resolved, and no more than one fewer resolved
than the last passing run. TaskBudget stays as the runtime backstop for a release that slips past the gate.
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable

EXPERIMENT_NAME = "m13-release-gate"
DATASET_NAME = "m13-release-gate-cases"
DATASET_VERSION = "1"

# Case ID -> (ticket, tenant, customer index). Billing disputes dominate cost, so most cases are billing.
CASES: dict[str, tuple[str, str, int]] = {
    "bill-dup-northwind-0": ("T-BILL-DUP", "northwind-health", 0),
    "bill-dup-bluefin-1": ("T-BILL-DUP", "bluefin-logistics", 1),
    "bill-dup2-orbit-2": ("T-BILL-DUP-2", "orbit-labs", 2),
    "bill-seat-copperleaf-0": ("T-BILL-SEAT", "copperleaf-studio", 0),
    "howto-sso-juniper-1": ("T-HOWTO-SSO", "juniper-retail", 1),
    "acct-plan-northwind-3": ("T-ACCT-PLAN", "northwind-health", 3),
}

# USD per task: p99 x 1.5 of resolved live tasks on the current release (v2-cached) per class, measured
# 2026-12-07 (65 billing, 38 how-to, 14 account tasks), rounded up. A candidate may not cost more than that.
COST_BUDGET_USD = {"billing_dispute": 0.05, "how_to": 0.03, "account_question": 0.03, "unknown": 0.05}

EVALUATORS = [
    {"evaluatorId": "m13.resolved", "ratingScale": "NUMERIC", "scoreDirection": "HIGHER_IS_BETTER"},
    {"evaluatorId": "m13.cost_vs_budget", "ratingScale": "NUMERIC", "scoreDirection": "LOWER_IS_BETTER"},
]

# Case check: the case stays within its cost budget. Run checks: every case passes the cost check, and at
# least 5 of 6 cases resolve. Resolution is not a case check because the frontier model escalates about one
# account question in ten on v2 and v3 alike (2 of 19 and 1 of 11 live, 2026-12-07); demanding 6 of 6
# would fail a good release about half the time.
RULE = {
    "source": "INLINE",
    "name": "within-cost-budget-and-resolved",
    "caseCriteria": [{"evaluator": {"evaluatorId": "m13.cost_vs_budget", "threshold": {"maxScore": 1.0}}}],
    "gates": [
        {"metric": {"passRate": {}}, "bound": {"min": 1.0}},
        {"metric": {"evaluatorAverage": {"evaluatorId": "m13.resolved"}}, "bound": {"min": 0.8}},
    ],
}
# Against the last passing run: no more than one fewer case resolved.
RULE_WITH_CONTROL = {**RULE, "gates": RULE["gates"] + [{"metric": {"evaluatorAverage": {"evaluatorId": "m13.resolved"}}, "bound": {"vsControl": {"minDelta": -0.17, "mode": "ABSOLUTE"}}}]}


@dataclass
class CaseResult:
    case_id: str
    session_id: str
    record: dict[str, Any] | None
    error: str | None = None

    def scores(self) -> list[dict[str, Any]]:
        if self.record is None:
            return []
        cost = float(self.record["summary"]["cost_usd"])
        budget = COST_BUDGET_USD.get(self.record.get("task_class") or "unknown", COST_BUDGET_USD["unknown"])
        return [
            {"evaluatorId": "m13.resolved", "score": 1.0 if self.record.get("resolved") else 0.0, "explanation": f"outcome {self.record.get('outcome')}"},
            {"evaluatorId": "m13.cost_vs_budget", "score": round(cost / budget, 4), "explanation": f"${cost:.4f} against a ${budget:.3f} budget for {self.record.get('task_class')}"},
        ]

    def to_result(self) -> dict[str, Any]:
        if self.record is None:
            return {"caseId": self.case_id, "sessionId": self.session_id, "executionStatus": "TARGET_ERROR", "statusReason": "TARGET_INVOKE_ERROR"}
        return {
            "caseId": self.case_id,
            "sessionId": self.session_id,
            "executionStatus": "COMPLETED",
            "turns": [{"traceId": self.record.get("trace_id") or "", "input": f"{self.record.get('ticket_id')} for {self.record.get('tenant_id')}", "output": str(self.record.get("reply", ""))[:2000]}],
            "evaluators": self.scores(),
        }


def find_or_create_experiment(omni: Any, *, runtime_arn: str, service_name: str, role_arn: str, results_log_group: str, trace_log_groups: list[str]) -> str:
    for item in omni.list_experiments().get("items", []):
        if item.get("name") == EXPERIMENT_NAME:
            return item["experimentId"]
    out = omni.create_experiment(
        clientToken=str(uuid.uuid4()),
        name=EXPERIMENT_NAME,
        description="Module 13 release gate: a harness version must resolve every case within its cost budget",
        target={"name": "m13 support agent", "serviceName": service_name, "environment": "bedrock-agentcore:default", "definition": {"agentCoreRuntime": {"runtimeArn": runtime_arn}}},
        experimentType="DATASET",
        experimentConfig={"dataset": {"executionRoleArn": role_arn, "resultsLogGroup": results_log_group, "traceLogGroups": trace_log_groups, "collectTraceStats": False}},
    )
    return out.get("experimentId") or out["experiment"]["experimentId"]


def has_passing_run(omni: Any, experiment_id: str) -> bool:
    for run in omni.list_experiment_runs(experimentId=experiment_id).get("items", []):
        if str(run.get("verdict", "")).upper() == "PASSED":
            return True
    return False


def run_gate(omni: Any, invoke: Callable[[dict[str, Any]], dict[str, Any]], session_for: Callable[[str], str], *, experiment_id: str, endpoint_arn: str,
             harness: str, harness_version: str, on_case: Callable[[CaseResult], None] | None = None) -> dict[str, Any]:
    control = has_passing_run(omni, experiment_id)
    rule = RULE_WITH_CONTROL if control else RULE
    # A run that reports its own results is created by its first PutExperimentRunResults call, which carries
    # the run definition (StartExperimentRun is for hosted runs on an AgentCore dataset).
    run_id = f"{harness}-{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-{uuid.uuid4().hex[:6]}"
    run_def: dict[str, Any] = {
        "producer": {"kind": "CUSTOM", "name": "module13-release-gate", "version": "1"},
        "rule": rule,
        "evaluators": EVALUATORS,
        "target": {"agentCoreRuntime": {"endpointArn": endpoint_arn, "version": harness_version}},
        "dataset": {"source": "OTHER", "name": DATASET_NAME, "version": DATASET_VERSION, "caseCount": len(CASES)},
        "metadata": {"harness": harness, "harnessVersion": harness_version},
        "description": f"Release gate for {harness} ({harness_version})",
        "startedAt": time.time(),
    }
    if control:
        run_def["control"] = {"latestPassed": {"endpointArn": endpoint_arn}}
    results: list[CaseResult] = []
    for case_id, (ticket, tenant, index) in CASES.items():
        task_id = f"gate-{uuid.uuid4().hex[:12]}"
        try:
            record = invoke({"harness": harness, "tenant_id": tenant, "ticket_id": ticket, "customer_index": index, "task_id": task_id, "run_id": "gate", "model_backend": "bedrock"})
            result = CaseResult(case_id, session_for(task_id), record)
        except Exception as error:  # noqa: BLE001 - an agent error is a failed case, not a crashed gate
            result = CaseResult(case_id, session_for(task_id), None, f"{type(error).__name__}: {str(error)[:200]}")
        results.append(result)
        if on_case:
            on_case(result)
    omni.put_experiment_run_results(experimentId=experiment_id, runId=run_id, clientToken=str(uuid.uuid4()), run=run_def, results=[r.to_result() for r in results])
    run = omni.complete_experiment_run(experimentId=experiment_id, runId=run_id)["run"]
    for _ in range(30):
        if run.get("verdict") or str(run.get("status", "")).upper() in ("COMPLETED", "DID_NOT_FINISH"):
            break
        time.sleep(2)
        run = omni.get_experiment_run(experimentId=experiment_id, runId=run_id)["run"]
    return {"experiment_id": experiment_id, "run_id": run_id, "run": run, "cases": results, "with_control": control}
