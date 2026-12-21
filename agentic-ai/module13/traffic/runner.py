# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Send planned tasks to the deployed AgentCore Runtime (or run them in-process)."""
from __future__ import annotations

import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable, Iterable

import boto3
from botocore.config import Config
from botocore.exceptions import ReadTimeoutError

from .plan import PlannedTask

# A task takes 5 to 20 seconds (about 40 for the unbudgeted regression). On 2026-12-07 one request never
# reached the container and stalled until the read timeout; botocore's own retries reuse the same runtime
# session, so after a stall the invoker retries once on a fresh session. A retry of a task that did run
# rewrites the same task record (same task ID).
INVOKE_CONFIG = Config(read_timeout=90, connect_timeout=10, retries={"mode": "adaptive", "total_max_attempts": 2})


def session_id(task_id: str) -> str:
    """AgentCore runtime session IDs need at least 33 characters; one session per task, released when it ends."""
    value = f"m13-{task_id}-{uuid.uuid5(uuid.NAMESPACE_URL, task_id).hex}"
    return value[:100]


def runtime_invoker(runtime_arn: str, session: boto3.Session, region: str) -> Callable[[dict[str, Any]], dict[str, Any]]:
    client = session.client("bedrock-agentcore", region_name=region, config=INVOKE_CONFIG)

    def call(request: dict[str, Any], sid: str) -> Any:
        return client.invoke_agent_runtime(
            agentRuntimeArn=runtime_arn,
            runtimeSessionId=sid,
            qualifier="DEFAULT",
            contentType="application/json",
            accept="application/json",
            payload=json.dumps(request).encode("utf-8"),
            # AgentCore agent cost visibility attributes each session's cost to this tenant
            # (the Runtime copies it onto spans through OTEL_BAGGAGE_SPAN_ATTRIBUTE_KEYS).
            baggage=f"aws.tenant.id={request['tenant_id']}",
        )

    def invoke(request: dict[str, Any]) -> dict[str, Any]:
        sid = session_id(request["task_id"])
        try:
            response = call(request, sid)
        except ReadTimeoutError:
            sid = session_id(request["task_id"] + "-retry")
            response = call(request, sid)
        body = response.get("response")
        raw = body.read() if hasattr(body, "read") else body
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8")
        payload = json.loads(raw) if isinstance(raw, str) else raw
        if isinstance(payload, dict) and "error" in payload:
            raise RuntimeError(f"runtime rejected task {request['task_id']}: {payload['error']} {payload.get('detail', '')}")
        try:
            client.stop_runtime_session(agentRuntimeArn=runtime_arn, runtimeSessionId=sid, qualifier="DEFAULT")
        except Exception:  # noqa: BLE001 - releasing early is an optimization (guide: "release sessions when a task finishes")
            pass
        return payload

    return invoke


def request_for(task: PlannedTask, run_id: str, backend: str = "bedrock") -> dict[str, Any]:
    return {
        "harness": task.harness,
        "tenant_id": task.tenant_id,
        "ticket_id": task.ticket_id,
        "customer_index": task.customer_index,
        "task_id": task.task_id,
        "run_id": run_id,
        "model_backend": backend,
    }


def run(
    tasks: Iterable[PlannedTask],
    invoke: Callable[[dict[str, Any]], dict[str, Any]],
    *,
    run_id: str,
    concurrency: int = 4,
    backend: str = "bedrock",
    on_result: Callable[[PlannedTask, dict[str, Any] | None, Exception | None], None] | None = None,
    pause_s: float = 0.0,
) -> dict[str, Any]:
    tasks = list(tasks)
    started = time.monotonic()
    done, failed = 0, 0
    cost = 0.0
    resolved = 0
    with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
        futures = {}
        for task in tasks:
            futures[pool.submit(invoke, request_for(task, run_id, backend))] = task
            if pause_s:
                time.sleep(pause_s)
        for future in as_completed(futures):
            task = futures[future]
            try:
                result = future.result()
                done += 1
                summary = result.get("summary", {})
                cost += float(summary.get("cost_usd", 0))
                resolved += 1 if summary.get("resolved") else 0
                if on_result:
                    on_result(task, result, None)
            except Exception as error:  # noqa: BLE001
                failed += 1
                if on_result:
                    on_result(task, None, error)
    return {"tasks": len(tasks), "completed": done, "failed": failed, "resolved": resolved, "cost_usd": round(cost, 6), "seconds": round(time.monotonic() - started, 1)}
