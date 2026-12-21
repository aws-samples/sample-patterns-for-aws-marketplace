# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Install and query Module 13's Athena statements: invocation logs, task records and cost per resolved task."""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any

QUERY_DIR = Path(__file__).resolve().parent / "queries" / "athena"
STATEMENTS = ("invocation_logs.sql", "m13_task_records.sql", "v_m13_cost_per_resolved_task.sql")


def _rates() -> str:
    """config/prices.json's Bedrock models as SQL VALUES rows (price key, input, output, cache read, cache write)."""
    from .support import config

    rows = []
    for key, p in sorted(config.prices()["models"].items()):
        if p.get("provider") == "bedrock":
            rows.append(f"('{key}', {float(p['input'])}, {float(p['output'])}, {float(p['cache_read'])}, {float(p['cache_write'])})")
    return ", ".join(rows)


def render(name: str, *, database: str, data_bucket: str, profile_arns: list[str] | dict[str, str], account: str = "", region: str = "", log_prefix: str = "invocation-logs") -> str:
    from .support import config

    frontier = config.harness_file()["frontier_model"]
    global_model = config.harness_file().get("global_model", frontier)
    sql = (QUERY_DIR / name).read_text(encoding="utf-8")
    # profile_arns: {"investigator:enterprise:global": arn, ...} from the stack outputs (a plain list prices every profile as the frontier model)
    pairs = profile_arns.items() if isinstance(profile_arns, dict) else ((str(i), arn) for i, arn in enumerate(profile_arns))
    mapped = sorted((arn, global_model if key.endswith(":global") else frontier) for key, arn in pairs)
    profile_map = ", ".join(f"('{arn}', '{model}')" for arn, model in mapped) or f"('none', '{frontier}')"
    for key, value in (("{{database}}", database), ("{{data_bucket}}", data_bucket), ("{{profile_map}}", profile_map), ("{{rates}}", _rates()),
                       ("{{account}}", account), ("{{region}}", region), ("{{log_prefix}}", log_prefix)):
        sql = sql.replace(key, value)
    return "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))


def run(athena: Any, sql: str, *, workgroup: str, database: str, timeout_s: float = 120) -> list[list[str | None]]:
    qid = athena.start_query_execution(QueryString=sql, WorkGroup=workgroup, QueryExecutionContext={"Database": database})["QueryExecutionId"]
    deadline = time.monotonic() + timeout_s
    while True:
        status = athena.get_query_execution(QueryExecutionId=qid)["QueryExecution"]["Status"]
        if status["State"] in ("SUCCEEDED", "FAILED", "CANCELLED"):
            break
        if time.monotonic() > deadline:
            raise TimeoutError(f"Athena query {qid} did not finish in {timeout_s:.0f}s")
        time.sleep(2)
    if status["State"] != "SUCCEEDED":
        raise RuntimeError(f"Athena query {qid} {status['State']}: {status.get('StateChangeReason')}")
    rows = athena.get_query_results(QueryExecutionId=qid)["ResultSet"]["Rows"]
    return [[c.get("VarCharValue") for c in r["Data"]] for r in rows]
