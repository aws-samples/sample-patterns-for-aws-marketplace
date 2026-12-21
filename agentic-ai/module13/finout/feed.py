# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Daily Finout feed: business telemetry from task records, and Baseten costs as a custom cost source.

Finout reads each source once a day (docs.finout.io, "S3 CSV Telemetry" and
"Custom Cost Centers"), so this job runs once a day for the previous UTC day
and writes one file per source per day:

- ``finout/telemetry/resolved_tasks/<date>.csv`` - date, tenant, tenant_tier,
  harness_version, task_class, resolved_tasks. The denominator of cost per
  resolved task in Finout's unit economics.
- ``finout/telemetry/tasks/<date>.csv`` - the same dimensions plus outcome, and
  ``tasks`` (every task, resolved or not), for cost per conversation.
- ``finout/telemetry/model_cost_share/<date>.csv`` - tenant, tenant_tier,
  provider, harness_version and ``est_model_cost_usd`` from the per-task price
  table. A Virtual Tag reallocation uses it as the key that splits the CUR's
  Bedrock lines and the Baseten custom cost across tenants.
- ``finout/custom-costs/baseten/<date>.csv`` - UsageDate, Cost and dimensions,
  from Baseten's ``GET /v1/billing/model_apis`` (daily Model API cost by model)
  and, when ``include_dedicated``, ``GET /v1/billing/usage_summary``.

Finout requires one date column, at most ten metadata columns, one positive
metric, and column names without spaces; rows whose metric would be zero are
left out. Rewriting a day's file replaces that day in Finout, so the job is
safe to rerun.

This module imports only boto3 and the standard library so it can run as a
plain Lambda function.
"""
from __future__ import annotations

import csv
import io
import json
import os
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Iterable

TELEMETRY_PREFIX = "finout/telemetry"
CUSTOM_COST_PREFIX = "finout/custom-costs/baseten"
BASETEN_API = "https://api.baseten.co"


def _csv(header: list[str], rows: Iterable[list[Any]]) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer, quoting=csv.QUOTE_ALL, lineterminator="\n")
    writer.writerow(header)
    for row in rows:
        writer.writerow(row)
    return buffer.getvalue().encode("utf-8")


def aggregate(records: Iterable[dict[str, Any]], day: str, run_prefixes: tuple[str, ...] = ("seed", "demo")) -> dict[str, bytes]:
    """Build the three telemetry files for one day from task records (``TaskRecord.to_dict()`` documents).

    Only runs whose ``run_id`` starts with one of ``run_prefixes`` count, so smoke tests and operator checks
    never become business telemetry. Pass an empty tuple to export everything.
    """
    resolved: dict[tuple, int] = defaultdict(int)
    tasks: dict[tuple, int] = defaultdict(int)
    cost: dict[tuple, float] = defaultdict(float)
    for record in records:
        if record.get("mode") == "mock":
            continue
        if run_prefixes and not str(record.get("run_id", "")).startswith(run_prefixes):
            continue
        dims = (record["tenant_id"], record["tenant_tier"], record["harness_version"], record["task_class"])
        tasks[dims + (record["outcome"],)] += 1
        if record.get("resolved"):
            resolved[dims] += 1
        for call in record.get("calls", []):
            key = (record["tenant_id"], record["tenant_tier"], call["provider"], record["harness_version"])
            cost[key] += float(call.get("cost_usd", 0.0))
    return {
        f"{TELEMETRY_PREFIX}/resolved_tasks/{day}.csv": _csv(
            ["date", "tenant", "tenant_tier", "harness_version", "task_class", "resolved_tasks"],
            ([day, *dims, n] for dims, n in sorted(resolved.items()) if n > 0),
        ),
        f"{TELEMETRY_PREFIX}/tasks/{day}.csv": _csv(
            ["date", "tenant", "tenant_tier", "harness_version", "task_class", "outcome", "tasks"],
            ([day, *dims, n] for dims, n in sorted(tasks.items()) if n > 0),
        ),
        f"{TELEMETRY_PREFIX}/model_cost_share/{day}.csv": _csv(
            ["date", "tenant", "tenant_tier", "provider", "harness_version", "est_model_cost_usd"],
            ([day, *dims, f"{value:.8f}"] for dims, value in sorted(cost.items()) if value > 0),
        ),
    }


def baseten_get(path: str, params: list[tuple[str, str]], api_key: str, opener: Callable[..., Any] = urllib.request.urlopen) -> dict[str, Any]:
    url = f"{BASETEN_API}{path}?{urllib.parse.urlencode(params)}"
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"})
    with opener(request, timeout=30) as response:  # nosec B310 - fixed https URL
        return json.loads(response.read())


def baseten_costs(day: str, api_key: str, *, include_dedicated: bool = False, get: Callable[..., dict[str, Any]] | None = None) -> bytes:
    """One Finout custom cost CSV for one day of Baseten spend."""
    get = get or (lambda path, params: baseten_get(path, params, api_key))
    end = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
    rows: list[list[Any]] = []
    cursor = None
    while True:
        params = [("start_date", day), ("end_date", end), ("group_by", "model"), ("group_by", "api_key_prefix")]
        if cursor:
            params = [("cursor", cursor)]
        page = get("/v1/billing/model_apis", params)
        for bucket in page.get("items", []):
            for result in bucket.get("results", []):
                subtotal = float(result.get("subtotal") or 0)
                if subtotal <= 0:
                    continue
                prefixes = result.get("api_key_prefixes") or [None]
                rows.append([bucket["date"], f"{subtotal:.8f}", "Baseten", "Model APIs", result.get("model") or "unknown", prefixes[0] or "unattributed"])
        pagination = page.get("pagination") or {}
        cursor = pagination.get("cursor") if pagination.get("has_more") else None
        if not cursor:
            break
    if include_dedicated:
        # UsageSummaryV1.dedicated_usage.breakdown[] is one DedicatedItemV1 per deployment, with its own daily[] split.
        summary = get("/v1/billing/usage_summary", [("start_date", day), ("end_date", end)])
        dedicated = summary.get("dedicated_usage") or {}
        for entry in dedicated.get("breakdown") or []:
            resource = entry.get("billable_resource") or {}
            daily = [d for d in entry.get("daily") or [] if str(d.get("date")) == day]
            subtotal = float(daily[0]["subtotal"]) if daily else float(entry.get("subtotal") or 0)
            if subtotal > 0:
                rows.append([day, f"{subtotal:.8f}", "Baseten", "Dedicated deployments", resource.get("model_name") or resource.get("name") or "dedicated", resource.get("environment_name") or "deployment"])
    return _csv(["UsageDate", "Cost", "Vendor", "Service", "Model", "ApiKeyPrefix"], rows)


def read_records(s3: Any, bucket: str, day: str) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=f"tasks/dt={day}/"):
        for obj in page.get("Contents", []):
            body = s3.get_object(Bucket=bucket, Key=obj["Key"])["Body"].read()
            records.append(json.loads(body))
    return records


def run(day: str, *, s3: Any, bucket: str, baseten_key: str | None, include_dedicated: bool = False) -> dict[str, Any]:
    records = read_records(s3, bucket, day)
    prefixes = tuple(p for p in os.environ.get("M13_FEED_RUN_PREFIXES", "seed,demo").split(",") if p)
    files = aggregate(records, day, prefixes)
    if baseten_key:
        files[f"{CUSTOM_COST_PREFIX}/{day}.csv"] = baseten_costs(day, baseten_key, include_dedicated=include_dedicated)
    for key, body in files.items():
        s3.put_object(Bucket=bucket, Key=key, Body=body, ContentType="text/csv")
    return {"date": day, "records": len(records), "files": {key: body.count(b"\n") - 1 for key, body in files.items()}}


def _yesterday() -> str:
    return (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()


def handler(event: dict[str, Any] | None, _context: Any = None) -> dict[str, Any]:
    """Lambda entry point. Event: {"date": "YYYY-MM-DD"} (default: yesterday, UTC)."""
    import boto3

    event = event or {}
    day = str(event.get("date") or _yesterday())
    date.fromisoformat(day)
    region = os.environ.get("AWS_REGION", "us-east-1")
    key = None
    secret_arn = os.environ.get("M13_BASETEN_SECRET_ARN")
    if secret_arn:
        value = boto3.client("secretsmanager", region_name=region).get_secret_value(SecretId=secret_arn)["SecretString"].strip()
        key = value or None
    result = run(day, s3=boto3.client("s3", region_name=region), bucket=os.environ["M13_DATA_BUCKET"], baseten_key=key, include_dedicated=os.environ.get("M13_BASETEN_DEDICATED") == "true")
    print(json.dumps({"event": "finout_feed", **result}))
    return result
