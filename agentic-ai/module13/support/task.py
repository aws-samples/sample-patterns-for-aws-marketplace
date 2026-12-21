# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Run one support task end to end and return its unit-economics record.

A task is one customer goal, from the first message to an outcome:

1. Triage classifies the message. Harness v1 and v2 run it on the frontier
   model through Bedrock Converse; v3 sends it to a Gateway alias that a native
   gateway rule routes to the small model on Baseten.
2. How-to questions are answered by the investigator (v1, v2) or by one call
   to the small model with the retrieved article (v3).
3. Everything else is investigated by the Strands investigator agent on the
   frontier model, with the TaskBudget circuit breaker attached.
4. The outcome is classified deterministically and one EMF record is written.
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any

import boto3
from opentelemetry import baggage, context as otel_context, trace
from strands import Agent

from . import config, outcome
from .hooks import TaskBudget, VolatileClock
from .models import GatewaySend, bedrock_model, call_from_messages, message_text, messages_body, request_metadata
from .pricing import ModelCall
from .tools import TaskContext, best_article, build_tools
from .unit_metrics import CloudWatchEmfWriter, TaskRecord, emit

TRACER = trace.get_tracer("module13.support")
TUNED_SERVED_MOCK = "bedrock-import/m13-triage-qwen3-4b"


@dataclass
class Environment:
    """Where model calls go. ``mode='mock'`` needs no AWS account and no partner keys."""

    mode: str = "mock"
    session: boto3.Session | None = None
    profile_arns: dict[str, str] = field(default_factory=dict)  # "investigator:enterprise" -> application inference profile ARN
    gateway_send: GatewaySend | None = None
    gateway_transport: str = "gateway-messages"
    tuned_send: GatewaySend | None = None  # the fine-tuned triage model (Bedrock Custom Model Import), Messages shape
    decision_send: GatewaySend | None = None  # the Baseten decision model (System One API), Messages shape
    baseten_models: tuple[str, ...] = ("openai/gpt-oss-120b",)
    emf_writer: CloudWatchEmfWriter | None = None
    print_emf: bool = True
    run_id: str = "local"
    today: str | None = None

    def __post_init__(self) -> None:
        if self.mode not in ("mock", "live"):
            raise ValueError("mode must be 'mock' or 'live'")
        if self.mock and self.gateway_send is None:
            from .mock_model import FakeGatewayMessages

            self.gateway_send = FakeGatewayMessages(self.baseten_models[0])
            self.gateway_transport = "gateway-messages-mock"
        if self.mock and self.tuned_send is None:
            from .mock_model import FakeGatewayMessages

            self.tuned_send = FakeGatewayMessages(TUNED_SERVED_MOCK)
        if self.mock and self.decision_send is None:
            from .decision import mock_sender

            self.decision_send = mock_sender()

    @property
    def mock(self) -> bool:
        return self.mode == "mock"

    def model_id(self, role: str, tier: str, frontier: str, scope: str = "geo") -> str:
        """The application inference profile for a role and tier (geo or global), else the system profile ID."""
        key = f"{role}:{tier}" if scope == "geo" else f"{role}:{tier}:{scope}"
        return self.profile_arns.get(key) or frontier


def _investigator_prompt(ctx: TaskContext, ticket_text: str, triage: dict[str, str], today: str) -> str:
    # Everything that varies per task lives here, after the cached tools and system prompt.
    return (
        f"Today is {today}. Conversation: {ctx.task_id}. Tenant: {ctx.tenant_id}. Customer ID: {ctx.customer_id}. "
        f"Task class: {triage['task_class']} (priority {triage['priority']}).\n"
        f"Customer message: {ticket_text}"
    )


def _trace_attributes(ctx: TaskContext, session_id: str | None) -> dict[str, str]:
    """Attributes on every Strands span. AgentCore Evaluations groups spans into sessions by session.id."""
    attributes = {"task.id": ctx.task_id, "harness.version": ctx.harness["version"], "tenant.tier": ctx.tenant_tier, "aws.tenant.id": ctx.tenant_id}
    if session_id:
        attributes["session.id"] = session_id
    return attributes


def _triage(env: Environment, harness: dict[str, Any], ctx: TaskContext, text: str, calls: list[ModelCall], metadata: dict[str, str], session_id: str | None = None) -> dict[str, str]:
    settings = harness["triage"]
    system = config.prompt("triage.md")
    fallback_from = None
    if settings["route"] == "decision":
        body = messages_body(settings["alias"], system, text, settings["max_tokens"])
        if env.decision_send is not None:
            try:
                response, latency = env.decision_send(body)
                calls.append(call_from_messages("triage", "decision-models/baseten-elephant-9b-latest", response, latency, "baseten-systemone" if not env.mock else "mock", env.baseten_models))
                return outcome.parse_triage(message_text(response))
            except Exception as error:  # noqa: BLE001 - any failure of the decision model falls back to the gateway alias
                fallback_from = f"decision model: {type(error).__name__}"
        else:
            fallback_from = "decision model: not configured"
        settings = {**settings, "route": "gateway"}
    if settings["route"] == "tuned":
        body = messages_body(settings["alias"], system, text, settings["max_tokens"])
        if env.tuned_send is not None:
            try:
                response, latency = env.tuned_send(body)
                calls.append(call_from_messages("triage", settings["price_key"], response, latency, "bedrock-invoke-imported" if not env.mock else "mock", env.baseten_models))
                return outcome.parse_triage(message_text(response))
            except Exception as error:  # noqa: BLE001 - any failure of the tuned model falls back to the v3 route
                fallback_from = f"tuned model: {type(error).__name__}"
        else:
            fallback_from = "tuned model: not configured"
        settings = {**settings, "route": "gateway"}
    if settings["route"] == "gateway":
        if env.gateway_send is None:
            raise RuntimeError("harness routes triage through the gateway, but no gateway is configured")
        body = messages_body(settings["alias"], system, text, settings["max_tokens"])
        response, latency = env.gateway_send(body)
        call = call_from_messages("triage", settings["alias"], response, latency, env.gateway_transport, env.baseten_models)
        if fallback_from:
            call.served_via_fallback = True
            call.extra["fallback_from"] = fallback_from
        calls.append(call)
        return outcome.parse_triage(message_text(response))
    model = bedrock_model(
        model_id=env.model_id("triage", ctx.tenant_tier, harness["frontier_model"]),
        pricing_model_id=harness["frontier_model"],
        role="triage",
        sink=calls,
        max_tokens=settings["max_tokens"],
        cache=None,
        metadata={**metadata, "agent_role": "triage"},
        session=env.session,
        mock=env.mock,
    )
    agent = Agent(model=model, system_prompt=system, callback_handler=None, name="triage", trace_attributes=_trace_attributes(ctx, session_id))
    return outcome.parse_triage(str(agent(text)))


def _answer_howto(env: Environment, harness: dict[str, Any], ctx: TaskContext, text: str, calls: list[ModelCall]) -> str:
    settings = harness["howto"]
    article = best_article(text)
    if article:
        ctx.articles.append(article["id"])
    article_text = f"Article {article['id']}: {article['title']}\n{article['body']}" if article else "No article found."
    body = messages_body(settings["alias"], config.prompt("answerer.md"), f"Question: {text}\n\n{article_text}", settings["max_tokens"])
    if env.gateway_send is None:
        raise RuntimeError("harness routes how-to answers through the gateway, but no gateway is configured")
    response, latency = env.gateway_send(body)
    calls.append(call_from_messages("answerer", settings["alias"], response, latency, env.gateway_transport, env.baseten_models))
    return message_text(response)


def replace_rule(prompt: str, rule: str, replacement: str) -> str:
    """Replace one numbered rule line (for example "7.") of the investigator prompt."""
    lines = prompt.splitlines()
    for index, line in enumerate(lines):
        if line.startswith(rule + " "):
            lines[index] = replacement
            return "\n".join(lines) + ("\n" if prompt.endswith("\n") else "")
    raise ValueError(f"rule {rule!r} not found in the investigator prompt")


def _investigate(env: Environment, harness: dict[str, Any], ctx: TaskContext, prompt: str, task_class: str, calls: list[ModelCall], metadata: dict[str, str], budget: TaskBudget, session_id: str | None = None) -> str:
    settings = harness["investigator"]
    base_prompt = config.prompt(settings["system_prompt"])
    if settings.get("prompt_replace_rule"):
        base_prompt = replace_rule(base_prompt, settings["prompt_replace_rule"]["rule"], config.prompt(settings["prompt_replace_rule"]["with"]).strip())
    scope = settings.get("inference_scope", "geo")
    frontier = harness["global_model"] if scope == "global" else harness["frontier_model"]
    model = bedrock_model(
        model_id=env.model_id("investigator", ctx.tenant_tier, frontier, scope),
        pricing_model_id=frontier,
        role="investigator",
        sink=calls,
        max_tokens=settings["max_tokens"],
        cache=settings.get("cache"),
        metadata={**metadata, "agent_role": "investigator"},
        session=env.session,
        mock=env.mock,
    )
    hooks: list[Any] = [budget]
    if settings.get("volatile_clock_in_system_prompt"):
        hooks.insert(0, VolatileClock(base_prompt))
    agent = Agent(
        model=model,
        system_prompt=base_prompt,
        tools=build_tools(ctx),
        hooks=hooks,
        callback_handler=None,
        name="investigator",
        trace_attributes=_trace_attributes(ctx, session_id),
    )
    return str(agent(prompt)).strip()


def run_task(
    env: Environment,
    *,
    harness_name: str,
    tenant_id: str,
    ticket_id: str,
    customer_index: int = 0,
    task_id: str | None = None,
    budget_override: dict[str, Any] | None = None,
    session_id: str | None = None,
) -> TaskRecord:
    harness = config.harness(harness_name)
    tier = config.tenant_tier(tenant_id)
    ticket = config.ticket(ticket_id)
    task_id = task_id or f"task-{uuid.uuid4().hex[:16]}"
    today = env.today or datetime.now(timezone.utc).date().isoformat()
    ctx = TaskContext(task_id=task_id, tenant_id=tenant_id, tenant_tier=tier, customer_index=customer_index, scenario=ticket["scenario"], harness=harness, as_of=date.fromisoformat(today))
    text = ticket["message"].format(customer_id=ctx.customer_id)
    started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    metadata = request_metadata(
        use_case=f"m13-{harness_name}",
        correlation_id=task_id,
        run_id=env.run_id,
        tenant_id=tenant_id,
        tenant_tier=tier,
        harness_version=harness["version"],
    )
    calls: list[ModelCall] = []
    started = time.monotonic()
    budget_state: dict[str, Any] = {}
    token = otel_context.attach(baggage.set_baggage("session.id", session_id)) if session_id else None
    with TRACER.start_as_current_span("support.task") as span:
        if session_id:
            span.set_attribute("session.id", session_id)
        span.set_attribute("task.id", task_id)
        span.set_attribute("harness.version", harness["version"])
        span.set_attribute("tenant.tier", tier)
        span_context = span.get_span_context()
        trace_id = format(span_context.trace_id, "032x") if span_context.is_valid else ""
        triage = _triage(env, harness, ctx, text, calls, metadata, session_id)
        task_class = triage["task_class"] if triage["task_class"] != "unknown" else "unknown"
        limits = dict(config.budgets()["limits"].get(task_class) or config.budgets()["limits"]["unknown"])
        if budget_override:
            limits.update(budget_override)
        budget = TaskBudget(on_exceeded=budget_state.update, **limits)
        if task_class == "how_to" and harness["howto"]["route"] == "gateway":
            reply = _answer_howto(env, harness, ctx, text, calls)
        else:
            reply = _investigate(env, harness, ctx, _investigator_prompt(ctx, text, triage, today), task_class, calls, metadata, budget, session_id)
        resolved, label = outcome.classify(ticket, ctx, reply, budget.tripped is not None)
        span.set_attribute("task.resolved", resolved)
        span.set_attribute("task.class", task_class)
    if token is not None:
        otel_context.detach(token)
    elapsed = time.monotonic() - started
    if env.mock:
        # Mock calls return instantly; report the latency the stand-in models say they would have taken.
        elapsed = sum(c.latency_ms for c in calls) / 1000 + sum(t["ms"] for t in ctx.tool_calls) / 1000
    turns = sum(1 for c in calls if c.role in ("investigator", "answerer"))
    record = TaskRecord(
        task_id=task_id,
        run_id=env.run_id,
        tenant_id=tenant_id,
        tenant_tier=tier,
        harness=harness_name,
        harness_version=harness["version"],
        ticket_id=ticket_id,
        task_class=task_class,
        priority=triage["priority"],
        resolved=resolved,
        outcome=label,
        turns=turns,
        task_seconds=round(elapsed, 3),
        calls=calls,
        tool_calls=ctx.tool_calls,
        budget=budget.tripped,
        reply=reply,
        started_at=started_at,
        mode=env.mode,
        trace_id=trace_id,
    )
    emit(record, env.emf_writer, print if env.print_emf else None)
    return record
