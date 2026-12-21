# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Price one model call from its token counts (module13/config/prices.json).

The four Bedrock token kinds are priced separately: uncached input, output, cache reads and cache
writes. Cache writes are split by lifetime when the Converse response says how
(``cacheDetails``); otherwise every write is priced at the five-minute rate and
the call is marked ``ttl_split_estimated``.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from . import config


@dataclass
class ModelCall:
    """One model invocation inside a task, with its usage normalized across providers."""

    role: str
    provider: str  # bedrock | baseten | bedrock-import
    model_id: str
    transport: str  # bedrock-converse | gateway-messages | mock
    input_tokens: int = 0  # uncached input
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cache_write_1h_tokens: int = 0  # part of cache_write_tokens written with a 1-hour lifetime
    ttl_split_estimated: bool = False
    latency_ms: float = 0.0
    served_model: str | None = None
    served_via_fallback: bool = False
    gateway_invocations: int = 0
    cost_usd: float = 0.0
    priced: bool = True
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def total_input_tokens(self) -> int:
        return self.input_tokens + self.cache_read_tokens + self.cache_write_tokens

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["cost_usd"] = round(self.cost_usd, 8)
        return value


def price_entry(model_id: str) -> dict[str, Any] | None:
    models = config.prices()["models"]
    if model_id in models:
        return models[model_id]
    # Bedrock may answer with the foundation model ID or a dated ID; match on the base name.
    for key, entry in models.items():
        base = key.split(".", 1)[-1] if key.startswith(("us.", "global.", "eu.", "apac.")) else key
        if base and base in model_id:
            return entry
    return None


def price_call(call: ModelCall) -> ModelCall:
    """Fill in ``cost_usd`` (and ``priced``) for one call."""
    entry = price_entry(call.served_model or call.model_id) or price_entry(call.model_id)
    gateway = config.prices()["gateway"]["invocation"] * call.gateway_invocations
    if entry is None:
        call.priced = False
        call.cost_usd = gateway
        return call
    if entry.get("billing") == "per_cmu_minute":
        # Time-billed (Bedrock Custom Model Import): price one request at the stated steady volume.
        call.cost_usd = time_billed_per_request(entry) + gateway
        call.priced = True
        call.extra.setdefault("pricing_basis", f"reference volume {entry['reference_requests_per_second']} requests/s")
        return call
    per = 1_000_000.0
    write_1h = min(call.cache_write_1h_tokens, call.cache_write_tokens)
    write_5m = call.cache_write_tokens - write_1h
    cost = (
        call.input_tokens * entry["input"]
        + call.output_tokens * entry["output"]
        + call.cache_read_tokens * entry.get("cache_read", entry["input"])
        + write_5m * entry.get("cache_write", entry["input"])
        + write_1h * entry.get("cache_write_1h", entry.get("cache_write", entry["input"]))
    ) / per
    call.cost_usd = cost + gateway
    call.priced = True
    return call


def time_billed_per_request(entry: dict[str, Any], requests_per_second: float | None = None) -> float:
    """Cost of one request on a time-billed model copy running at a steady volume."""
    rps = float(requests_per_second or entry["reference_requests_per_second"])
    return entry["usd_per_cmu_minute"] * entry.get("cmu_per_copy", 1) / 60.0 / rps


def break_even_requests_per_second(entry: dict[str, Any], per_request_usd: float) -> float:
    """Steady volume above which one time-billed copy costs less per request than ``per_request_usd``."""
    return entry["usd_per_cmu_minute"] * entry.get("cmu_per_copy", 1) / 60.0 / per_request_usd if per_request_usd else float("inf")


def frontier_equivalent_cost(call: ModelCall, frontier_model: str) -> float:
    """What the same tokens would have cost on the frontier model (used for 'savings from routing')."""
    entry = price_entry(frontier_model)
    if entry is None:
        return 0.0
    tokens_in = call.total_input_tokens
    return (tokens_in * entry["input"] + call.output_tokens * entry["output"]) / 1_000_000.0
