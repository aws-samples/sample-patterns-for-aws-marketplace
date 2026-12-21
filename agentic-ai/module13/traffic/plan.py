# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""The seed-and-traffic plan that builds the demo's cost and quality history.

Cost Explorer refreshes about once a day and the per-day screens (task records,
AgentCore Evaluations, the dashboard) need earlier days, so real traffic creates
that history before the demo.
The plan is a pure function of the day number, so a rerun of a day sends the
same tasks (same tenants, tickets and customers) in the same order.

| Day | Harness | What the history shows |
|---|---|---|
| 1-2 | v1-baseline | the launch cost per resolved task |
| 3-4 | v2-cached | the drop from fewer tokens and caching |
| 4 | v2-cached, plus a juniper-retail surge | the anomaly: one tenant's cost per resolved conversation jumps |
| 5-6 | v3-routed | the drop from routing triage and how-to answers to Baseten |
| 7-15 | the same arc again | 7-8 v1, 9-10 v2 (10 is the surge), 11-15 v3 |

Days 7-15 repeat the arc so that a later session (or a recording) has a fresh,
complete history in the date range it shows.

On the surge day juniper-retail sends three times its usual volume, almost all
billing disputes, a third of them on charges that are still settling. Those
end in an escalation (not resolved), so the tenant's cost per resolved
conversation roughly doubles while every other tenant stays flat.
"""
from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass
from typing import Any

from ..support import config

SCHEDULE = {1: "v1-baseline", 2: "v1-baseline", 3: "v2-cached", 4: "v2-cached", 5: "v3-routed", 6: "v3-routed",
            7: "v1-baseline", 8: "v1-baseline", 9: "v2-cached", 10: "v2-cached",
            11: "v3-routed", 12: "v3-routed", 13: "v3-routed", 14: "v3-routed", 15: "v3-routed",
            16: "v1-baseline", 17: "v1-baseline", 18: "v2-cached", 19: "v2-cached",
            20: "v3-routed", 21: "v3-routed", 22: "v3-routed"}
SURGE_DAYS = {4, 10, 19}
SURGE_TENANT = "juniper-retail"
TICKETS_BY_CLASS = {
    "billing_dispute": ["T-BILL-DUP", "T-BILL-DUP-2", "T-BILL-DUP", "T-BILL-SEAT"],
    "how_to": ["T-HOWTO-API", "T-HOWTO-SSO", "T-HOWTO-EXPORT", "T-HOWTO-SLACK", "T-HOWTO-2FA"],
    "account_question": ["T-ACCT-PLAN", "T-ACCT-INVOICE"],
}


@dataclass(frozen=True)
class PlannedTask:
    day: int
    sequence: int
    harness: str
    tenant_id: str
    ticket_id: str
    customer_index: int
    task_id: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _pick(seed: str, choices: list[str]) -> str:
    return choices[int(hashlib.sha256(seed.encode()).hexdigest(), 16) % len(choices)]


def _class_for(seed: str, mix: dict[str, float]) -> str:
    point = (int(hashlib.sha256(seed.encode()).hexdigest()[:8], 16) % 10_000) / 10_000
    running = 0.0
    for name, share in mix.items():
        running += share
        if point < running:
            return name
    return list(mix)[-1]


def day_plan(day: int, *, scale: float = 1.0, harness: str | None = None) -> list[PlannedTask]:
    """The tasks of one seeding day (1-22), interleaved across tenants."""
    if day not in SCHEDULE and harness is None:
        raise ValueError(f"day must be one of {sorted(SCHEDULE)} (or pass harness=...)")
    chosen = harness or SCHEDULE[day]
    tenants = config.tenants()
    queues: list[list[PlannedTask]] = []
    for tenant_id, entry in tenants["tenants"].items():
        count = max(1, round(entry["daily_tasks"] * scale))
        surge = day in SURGE_DAYS and tenant_id == SURGE_TENANT
        if surge:
            count *= 3
        tasks = []
        for n in range(count):
            seed = f"d{day}|{tenant_id}|{n}"
            if surge:
                ticket = "T-BILL-RUNAWAY" if n % 3 == 0 else _pick(seed, TICKETS_BY_CLASS["billing_dispute"])
            else:
                ticket = _pick(seed + "|t", TICKETS_BY_CLASS[_class_for(seed, tenants["task_mix"])])
            index = int(hashlib.sha256((seed + "|c").encode()).hexdigest(), 16) % int(entry["customers"])
            task_id = "seed-" + hashlib.sha256(seed.encode()).hexdigest()[:16]
            tasks.append(PlannedTask(day, n, chosen, tenant_id, ticket, index, task_id))
        queues.append(tasks)
    ordered: list[PlannedTask] = []
    while any(queues):
        for queue in queues:
            if queue:
                ordered.append(queue.pop(0))
    return [PlannedTask(t.day, i, t.harness, t.tenant_id, t.ticket_id, t.customer_index, t.task_id) for i, t in enumerate(ordered)]


def summary(day: int, *, scale: float = 1.0) -> dict[str, Any]:
    plan = day_plan(day, scale=scale)
    by_tenant: dict[str, int] = {}
    by_ticket: dict[str, int] = {}
    for task in plan:
        by_tenant[task.tenant_id] = by_tenant.get(task.tenant_id, 0) + 1
        by_ticket[task.ticket_id] = by_ticket.get(task.ticket_id, 0) + 1
    return {"day": day, "harness": SCHEDULE.get(day), "tasks": len(plan), "by_tenant": by_tenant, "by_ticket": dict(sorted(by_ticket.items()))}
