# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Strands hooks used by the harness.

``TaskBudget`` is the per-task cost circuit breaker from the Module 13 guide
(Listing 6), extended with a wall-clock limit. It reads the metrics of the
current invocation only, because ``accumulated_usage`` and ``cycle_count`` are
lifetime totals for the Agent instance.

``VolatileClock`` reproduces the most common caching mistake in the guide: a
clock at the top of the system prompt, refreshed before every model call. The
request still succeeds and the answer is still right; only the cache-read count
shows that nothing was reused. It exists so that v1 is a faithful baseline,
not as something to copy.
"""
from __future__ import annotations

import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

from strands.hooks import BeforeModelCallEvent, HookProvider, HookRegistry

BUDGET_MESSAGE = "This task reached its processing budget. Returning what was found so far for human follow-up."


class TaskBudget(HookProvider):
    """Stops the loop before a model call that would exceed the task's budget."""

    def __init__(
        self,
        *,
        max_turns: int,
        max_input_tokens: int,
        max_output_tokens: int,
        max_seconds: float | None = None,
        on_exceeded: Callable[[dict[str, Any]], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_turns = max_turns
        self.max_in = max_input_tokens
        self.max_out = max_output_tokens
        self.max_seconds = max_seconds
        self.on_exceeded = on_exceeded
        self.clock = clock
        self.started = clock()
        self.calls = 0  # model calls this hook has let through
        self.tripped: dict[str, Any] | None = None

    def register_hooks(self, registry: HookRegistry, **_: Any) -> None:
        registry.add_callback(BeforeModelCallEvent, self.check)

    def check(self, event: BeforeModelCallEvent) -> None:
        # Metrics for the current invocation only, not the Agent's lifetime totals. In Strands 1.67
        # latest_agent_invocation is a property; the guide's Listing 6 calls it as a method.
        inv = event.agent.event_loop_metrics.latest_agent_invocation
        # The cycle about to call the model is already in inv.cycles, so count the calls let through instead.
        turns = self.calls
        usage = inv.usage if inv else {}
        used_in = int(usage.get("inputTokens", 0)) + int(usage.get("cacheReadInputTokens", 0)) + int(usage.get("cacheWriteInputTokens", 0))
        used_out = int(usage.get("outputTokens", 0))
        next_in = event.projected_input_tokens or 0
        elapsed = self.clock() - self.started
        reason = None
        if turns >= self.max_turns:
            reason = "max_turns"
        elif used_in + next_in > self.max_in:
            reason = "max_input_tokens"
        elif used_out >= self.max_out:
            reason = "max_output_tokens"
        elif self.max_seconds is not None and elapsed > self.max_seconds:
            reason = "max_seconds"
        if reason is None:
            self.calls += 1
            return
        self.tripped = {"reason": reason, "turns": turns, "input_tokens": used_in, "output_tokens": used_out, "seconds": round(elapsed, 3)}
        if self.on_exceeded:
            self.on_exceeded(self.tripped)
        event.cancel = BUDGET_MESSAGE


class VolatileClock(HookProvider):
    """Rewrites the first line of the system prompt with the current time before every model call (the v1 mistake)."""

    def __init__(self, base_prompt: str, clock: Callable[[], datetime] | None = None) -> None:
        self.base_prompt = base_prompt
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def header(self) -> str:
        now = self.clock().isoformat(timespec="milliseconds")
        return f"Current time: {now}. Request ID: {uuid.uuid4()}.\n\n"

    def register_hooks(self, registry: HookRegistry, **_: Any) -> None:
        registry.add_callback(BeforeModelCallEvent, self.refresh)

    def refresh(self, event: BeforeModelCallEvent) -> None:
        event.agent.system_prompt = self.header() + self.base_prompt
