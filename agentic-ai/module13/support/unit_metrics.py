# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""One record per task: tokens by kind, turns, latency, cost and outcome (guide Listing 1).

The record is emitted once in CloudWatch embedded metric format. Dimensions are
few and low-cardinality (harness version, tenant tier, task class); the tenant
ID and task ID are properties, queryable in Logs Insights but never metric
dimensions. The same record feeds the Finout telemetry export.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Callable

from .pricing import ModelCall

NAMESPACE = "Agentic/UnitEconomics"
DIMENSIONS = [["HarnessVersion"], ["HarnessVersion", "TenantTier"], ["HarnessVersion", "TaskClass"]]
METRICS = [
    ("InputTokens", "Count"),
    ("OutputTokens", "Count"),
    ("CacheReadTokens", "Count"),
    ("CacheWriteTokens", "Count"),
    ("Turns", "Count"),
    ("TaskSeconds", "Seconds"),
    ("Resolved", "Count"),
    ("CostUSD", "None"),
    ("CacheHitRatio", "None"),
    ("TaskBudgetExceeded", "Count"),
]


@dataclass
class TaskRecord:
    task_id: str
    run_id: str
    tenant_id: str
    tenant_tier: str
    harness: str
    harness_version: str
    ticket_id: str
    task_class: str
    priority: str
    resolved: bool
    outcome: str
    turns: int
    task_seconds: float
    calls: list[ModelCall] = field(default_factory=list)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    budget: dict[str, Any] | None = None
    reply: str = ""
    started_at: str = ""
    mode: str = "live"
    trace_id: str = ""  # the support.task span's trace (32 hex), when tracing is on

    # ---- token and cost rollups
    def _sum(self, attr: str, provider: str | None = None) -> int:
        return sum(getattr(c, attr) for c in self.calls if provider is None or c.provider == provider)

    @property
    def input_tokens(self) -> int:
        return self._sum("input_tokens")

    @property
    def output_tokens(self) -> int:
        return self._sum("output_tokens")

    @property
    def cache_read_tokens(self) -> int:
        return self._sum("cache_read_tokens")

    @property
    def cache_write_tokens(self) -> int:
        return self._sum("cache_write_tokens")

    @property
    def cache_hit_ratio(self) -> float:
        total = self.input_tokens + self.cache_read_tokens + self.cache_write_tokens
        return round(self.cache_read_tokens / total, 4) if total else 0.0

    @property
    def cost_usd(self) -> float:
        return round(sum(c.cost_usd for c in self.calls), 8)

    def cost_by_provider(self) -> dict[str, float]:
        out: dict[str, float] = {}
        for call in self.calls:
            out[call.provider] = round(out.get(call.provider, 0.0) + call.cost_usd, 8)
        return out

    def cost_by_role(self) -> dict[str, float]:
        out: dict[str, float] = {}
        for call in self.calls:
            out[call.role] = round(out.get(call.role, 0.0) + call.cost_usd, 8)
        return out

    def summary(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "harness": self.harness,
            "harness_version": self.harness_version,
            "tenant_id": self.tenant_id,
            "tenant_tier": self.tenant_tier,
            "task_class": self.task_class,
            "resolved": self.resolved,
            "outcome": self.outcome,
            "turns": self.turns,
            "model_calls": len(self.calls),
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "cache_hit_ratio": self.cache_hit_ratio,
            "cost_usd": self.cost_usd,
            "cost_by_provider": self.cost_by_provider(),
            "cost_by_role": self.cost_by_role(),
            "task_seconds": self.task_seconds,
            "budget": self.budget,
        }

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["calls"] = [c.to_dict() for c in self.calls]
        value["summary"] = self.summary()
        return value

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "TaskRecord":
        data = {k: v for k, v in value.items() if k in cls.__dataclass_fields__}
        data["calls"] = [ModelCall(**{k: v for k, v in c.items() if k in ModelCall.__dataclass_fields__}) for c in value.get("calls", [])]
        return cls(**data)


def emf_record(record: TaskRecord, *, timestamp_ms: int | None = None) -> dict[str, Any]:
    """The CloudWatch EMF document for one task."""
    return {
        "_aws": {
            "Timestamp": timestamp_ms or int(time.time() * 1000),
            "CloudWatchMetrics": [
                {
                    "Namespace": os.environ.get("M13_METRICS_NAMESPACE", NAMESPACE),
                    "Dimensions": DIMENSIONS,
                    "Metrics": [{"Name": name, "Unit": unit} for name, unit in METRICS],
                }
            ],
        },
        "HarnessVersion": record.harness_version,
        "TenantTier": record.tenant_tier,
        "TaskClass": record.task_class,
        # High-cardinality: logged as properties, never as metric dimensions.
        "TenantId": record.tenant_id,
        "TaskId": record.task_id,
        "RunId": record.run_id,
        "Harness": record.harness,
        "TicketId": record.ticket_id,
        "Outcome": record.outcome,
        "Mode": record.mode,
        "InputTokens": record.input_tokens,
        "OutputTokens": record.output_tokens,
        "CacheReadTokens": record.cache_read_tokens,
        "CacheWriteTokens": record.cache_write_tokens,
        "Turns": record.turns,
        "TaskSeconds": record.task_seconds,
        "Resolved": 1 if record.resolved else 0,
        "CostUSD": record.cost_usd,
        "CacheHitRatio": record.cache_hit_ratio,
        "TaskBudgetExceeded": 1 if record.budget else 0,
        "CostBedrockUSD": record.cost_by_provider().get("bedrock", 0.0) + record.cost_by_provider().get("bedrock-import", 0.0),
        "CostBasetenUSD": record.cost_by_provider().get("baseten", 0.0),
        "ModelCalls": len(record.calls),
        "TriageModel": next((c.served_model for c in record.calls if c.role == "triage"), None),
    }


class CloudWatchEmfWriter:
    """Writes EMF documents to a dedicated log group with the ``x-amzn-logs-format: json/emf`` header.

    PutLogEvents only extracts metrics from EMF when that header is present (the
    CloudWatch agent and Lambda add it for you). Writing the record ourselves
    keeps metric extraction independent of how the hosting runtime ships stdout.
    """

    def __init__(self, logs_client: Any, log_group: str, stream: str) -> None:
        self.logs = logs_client
        self.log_group = log_group
        self.stream = stream
        self._created = False
        logs_client.meta.events.register("before-sign.cloudwatch-logs.PutLogEvents", self._add_header)

    @staticmethod
    def _add_header(request: Any, **_: Any) -> None:
        request.headers["x-amzn-logs-format"] = "json/emf"

    def write(self, document: dict[str, Any]) -> None:
        if not self._created:
            try:
                self.logs.create_log_stream(logGroupName=self.log_group, logStreamName=self.stream)
            except self.logs.exceptions.ResourceAlreadyExistsException:
                pass
            self._created = True
        self.logs.put_log_events(
            logGroupName=self.log_group,
            logStreamName=self.stream,
            logEvents=[{"timestamp": document["_aws"]["Timestamp"], "message": json.dumps(document, separators=(",", ":"))}],
        )


def emit(record: TaskRecord, writer: CloudWatchEmfWriter | None = None, printer: Callable[[str], None] | None = print) -> dict[str, Any]:
    document = emf_record(record)
    if printer is not None:
        printer(json.dumps(document, separators=(",", ":")))
    if writer is not None:
        writer.write(document)
    return document
