# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""AWS AI cost governance for the demo: AI cost budgets for the account and for the agent's IAM role.

AI cost budgets (AWS Billing and Cost Management) track token-priced Bedrock inference within minutes of
usage, priced at public on-demand rates, and alert at the thresholds set here. A budget on an IAM principal
tracks one agent: every model call the Runtime makes is signed by its execution role. Blocking new Bedrock
requests at 100% needs an AWS Organizations management account (it works through a service control
policy on member accounts), so in a standalone demo account these budgets alert and do not block.
"""
from __future__ import annotations

from typing import Any

_USAGE = {"Dimensions": {"Key": "USAGE_TYPE_GROUP", "Values": ["Bedrock: Inference Model (Token)"]}}
_RECORD = {"Dimensions": {"Key": "RECORD_TYPE", "Values": ["Usage"], "MatchOptions": ["CONTAINS"]}}
THRESHOLDS = (50, 80, 100)


def budgets(prefix: str, account_id: str, runtime_role_arn: str, *, daily_usd: float, agent_daily_usd: float) -> list[dict[str, Any]]:
    """The two AI cost budgets (CreateBudget Budget structures)."""
    def ai_budget(name: str, amount: float, extra: list[dict[str, Any]]) -> dict[str, Any]:
        return {"BudgetName": name, "BudgetType": "COST", "BudgetLimit": {"Amount": f"{amount:.2f}", "Unit": "USD"}, "TimeUnit": "DAILY",
                "Metrics": ["PublicOnDemandCost"], "FilterExpression": {"And": [_USAGE, _RECORD, *extra]}}

    return [
        ai_budget(f"{prefix}-ai-account-daily", daily_usd, []),
        ai_budget(f"{prefix}-ai-agent-daily", agent_daily_usd, [{"Dimensions": {"Key": "IAM_PRINCIPAL", "Values": [runtime_role_arn]}}]),
    ]


def notifications(topic_arn: str | None, email: str | None) -> list[dict[str, Any]]:
    subscribers = ([{"SubscriptionType": "SNS", "Address": topic_arn}] if topic_arn else []) + ([{"SubscriptionType": "EMAIL", "Address": email}] if email else [])
    if not subscribers:
        return []
    return [{"Notification": {"NotificationType": "ACTUAL", "ComparisonOperator": "GREATER_THAN", "Threshold": float(t), "ThresholdType": "PERCENTAGE"}, "Subscribers": subscribers} for t in THRESHOLDS]


def status(client: Any, account_id: str, prefix: str) -> list[dict[str, Any]]:
    out = []
    for b in client.describe_budgets(AccountId=account_id, Metrics=["PublicOnDemandCost"]).get("Budgets", []):
        if b["BudgetName"].startswith(f"{prefix}-ai-"):
            spend = (b.get("CalculatedSpend") or {}).get("ActualSpend", {}).get("Amount")
            out.append({"name": b["BudgetName"], "limit_usd": b["BudgetLimit"]["Amount"], "spend_usd": spend, "health": (b.get("HealthStatus") or {}).get("Status")})
    return out


def enable(client: Any, account_id: str, wanted: list[dict[str, Any]], notes: list[dict[str, Any]]) -> dict[str, list[str]]:
    existing = {b["BudgetName"] for b in client.describe_budgets(AccountId=account_id, Metrics=["PublicOnDemandCost"]).get("Budgets", [])}
    done: dict[str, list[str]] = {"created": [], "updated": []}
    for budget in wanted:
        if budget["BudgetName"] in existing:
            client.update_budget(AccountId=account_id, NewBudget=budget)
            done["updated"].append(budget["BudgetName"])
        else:
            client.create_budget(AccountId=account_id, Budget=budget, NotificationsWithSubscribers=notes)
            done["created"].append(budget["BudgetName"])
    return done


def disable(client: Any, account_id: str, prefix: str) -> list[str]:
    gone = []
    for b in status(client, account_id, prefix):
        client.delete_budget(AccountId=account_id, BudgetName=b["name"])
        gone.append(b["name"])
    return gone
