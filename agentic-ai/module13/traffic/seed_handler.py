# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Lambda entry point that sends one seeding day's tasks to the Runtime.

EventBridge Scheduler invokes it once per seeding day ({"day": N}), so the
history Finout shows is created on the right UTC day without anyone running
a command. It imports only the plan, the runner and boto3.
"""
from __future__ import annotations

import json
import os
from typing import Any

import boto3

from .plan import day_plan
from .runner import run, runtime_invoker


def handler(event: dict[str, Any] | None, _context: Any = None) -> dict[str, Any]:
    event = event or {}
    day = int(event["day"])
    harness = event.get("harness")
    scale = float(event.get("scale", os.environ.get("M13_SEED_SCALE", "1")))
    region = os.environ.get("AWS_REGION", "us-east-1")
    tasks = day_plan(day, scale=scale, harness=harness)
    invoke = runtime_invoker(os.environ["M13_RUNTIME_ARN"], boto3.Session(region_name=region), region)
    failures: list[str] = []

    def record(task, result, error) -> None:
        if error is not None:
            failures.append(f"{task.task_id}: {type(error).__name__}: {str(error)[:160]}")

    summary = run(tasks, invoke, run_id=f"seed-day{day}", concurrency=int(event.get("concurrency") or os.environ.get("M13_SEED_CONCURRENCY", "4")), on_result=record)
    print(json.dumps({"event": "seed_day", "day": day, "harness": tasks[0].harness if tasks else None, **summary, "failures": failures[:10]}))
    return {**summary, "day": day, "failures": len(failures)}
