# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""CloudWatch dashboard for the per-task unit metrics, broken down by harness version."""
from __future__ import annotations

from typing import Any


def _search(namespace: str, metric: str, stat: str, label_id: str, dims: str = "HarnessVersion") -> dict[str, Any]:
    return {"expression": f"SEARCH('{{{namespace},{dims}}} MetricName=\"{metric}\"', '{stat}', 3600)", "id": label_id, "label": ""}


EVALUATORS = ("Builtin.GoalSuccessRate", "Builtin.Correctness", "Builtin.Helpfulness", "Builtin.InstructionFollowing", "Builtin.ToolSelectionAccuracy")


def dashboard_body(*, region: str, namespace: str, log_group: str, service_name: str | None = None) -> dict[str, Any]:
    def metric_widget(title: str, metrics: list[Any], x: int, y: int, *, width: int = 12, view: str = "timeSeries", stat: str = "Sum") -> dict[str, Any]:
        return {"type": "metric", "x": x, "y": y, "width": width, "height": 6, "properties": {"title": title, "region": region, "view": view, "stat": stat, "period": 3600, "metrics": metrics}}

    widgets = [
        {
            "type": "text",
            "x": 0,
            "y": 0,
            "width": 24,
            "height": 2,
            "properties": {"markdown": "## Module 13: cost per resolved task by harness version\nEvery task writes one EMF record (`Agentic/UnitEconomics`). Cost per resolved task is the sum of task cost divided by the sum of resolved tasks, so failed tasks stay in the numerator."},
        },
        metric_widget(
            "Cost per resolved task (USD)",
            [
                [{**_search(namespace, "CostUSD", "Sum", "cost"), "visible": False}],
                [{**_search(namespace, "Resolved", "Sum", "resolved"), "visible": False}],
                [{"expression": "cost / resolved", "id": "cpr", "label": "USD per resolved task"}],
            ],
            0,
            2,
        ),
        metric_widget("Cache hit ratio (mean per task)", [[_search(namespace, "CacheHitRatio", "Average", "hit")]], 12, 2, stat="Average"),
        metric_widget("Turns per task (mean)", [[_search(namespace, "Turns", "Average", "turns")]], 0, 8, stat="Average"),
        metric_widget(
            "Tokens by kind (sum)",
            [[_search(namespace, "InputTokens", "Sum", "in")], [_search(namespace, "CacheReadTokens", "Sum", "read")], [_search(namespace, "CacheWriteTokens", "Sum", "write")], [_search(namespace, "OutputTokens", "Sum", "out")]],
            12,
            8,
        ),
        metric_widget("TaskBudget circuit breaker trips", [[_search(namespace, "TaskBudgetExceeded", "Sum", "trips")]], 0, 14),
        metric_widget("Task seconds (p90)", [[_search(namespace, "TaskSeconds", "p90", "p90")]], 12, 14, stat="p90"),
        {
            "type": "log",
            "x": 0,
            "y": 20,
            "width": 24,
            "height": 7,
            "properties": {
                "title": "Cost per resolved task by tenant (Logs Insights; tenant is a property, not a dimension)",
                "region": region,
                "view": "table",
                "query": (
                    f"SOURCE '{log_group}' | filter ispresent(TaskId) and Mode = 'live' "
                    "| stats sum(CostUSD) as cost, sum(Resolved) as resolved, count(*) as tasks by TenantId, HarnessVersion "
                    "| sort HarnessVersion asc, cost desc"
                ),
            },
        },
    ]
    if service_name:
        widgets.append(
            {
                "type": "metric",
                "x": 0,
                "y": 27,
                "width": 24,
                "height": 6,
                "properties": {
                    "title": "AgentCore Evaluations: mean score per evaluator (quality should hold while cost falls)",
                    "region": region,
                    "view": "timeSeries",
                    "stat": "Average",
                    "period": 86400,
                    "yAxis": {"left": {"min": 0, "max": 1}},
                    "metrics": [["Bedrock-AgentCore/Evaluations", name, "service.name", service_name, {"label": name.split(".", 1)[1]}] for name in EVALUATORS],
                },
            }
        )
    return {"widgets": widgets}
