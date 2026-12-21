#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""
demos/module13_demo.py
======================
Module 13: Optimization and Scaling. One support task gets cheaper at every
step while it stays resolved, measured per resolved task.

  1. Hook: what one task costs, and why the invoice surprised everyone.
  2. Measure the task, not the request: one task's record (tokens by kind,
     turns, cost, outcome) on harness v1.
  3. Fewer tokens and caching: the same task on harness v2.
  4. Route work to the right model: the Baseten evaluation, the native gateway
     rule diff, the approval, and the task on harness v3. Then optimize for
     steady volume: a triage model fine-tuned on Modal, served by Amazon
     Bedrock Custom Model Import, admitted by the same gate (v3-tuned).
  5. Govern cost as the system grows: AWS Cost Explorer by tag, AI cost
     budgets, Cost Anomaly Detection, the CloudWatch Omni release gate, and
     the TaskBudget circuit breaker stopping a bad release on the real model.
  6. Close: cost per resolved task at each step.

Without --stack the driver runs offline against deterministic stand-ins for
Bedrock, the Gateway and Baseten (no account, no keys). With --stack it calls
the deployed AgentCore Runtime, Gateway and data bucket.

USAGE
-----
  python demos/module13_demo.py                       # offline, all sections
  python demos/module13_demo.py --section 3
  python demos/module13_demo.py --stack module13-demo # live
  python demos/module13_demo.py --stack module13-demo --section 4 --approve
  python demos/module13_demo.py --no-pause            # smoke test
  python demos/module13_demo.py --stack module13-demo --section 4 --part tuned --pace 4   # one part, no prompts
"""
from __future__ import annotations

import argparse
import json
import time
import os
import sys
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from module13 import stack as stack_mod  # noqa: E402
from module13.routing import evaluate, rules  # noqa: E402
from module13.support import config, mock_model  # noqa: E402
from module13.support.task import Environment, run_task  # noqa: E402

try:
    from rich.console import Console
    from rich.panel import Panel
    from rich.table import Table

    CONSOLE = Console()
    RICH = True
except ImportError:  # pragma: no cover
    CONSOLE = None
    RICH = False

DEMO = config.tickets()["demo_task"]
DECISION_TOKENS_IN = 282  # measured: one decision-model triage with both questions (task class and priority)


class DemoError(RuntimeError):
    """A presenter-actionable failure without a traceback."""


# --------------------------------------------------------------------------- screen helpers (Module 12 style)
def header(text: str, color: str = "cyan") -> None:
    if RICH:
        CONSOLE.rule(f"[bold {color}]{text}[/bold {color}]", style=color)
    else:
        print(f"\n{'=' * 78}\n{text}\n{'=' * 78}")


def box(title: str, body: str, color: str = "cyan") -> None:
    if RICH:
        CONSOLE.print(Panel(body, title=f"[bold]{title}[/bold]", border_style=color))
    else:
        print(f"\n--- {title} ---\n{body}")


def note(text: str) -> None:
    if RICH:
        CONSOLE.print(f"  [dim]{text}[/dim]")
    else:
        print(f"  {text}")


def table(title: str, columns: Sequence[str], rows: Sequence[Sequence[Any]]) -> None:
    if RICH:
        t = Table(title=title, show_lines=False)
        for i, c in enumerate(columns):
            t.add_column(c, style="cyan" if i == 0 else None, justify="left" if i == 0 else "right")
        for row in rows:
            t.add_row(*(str(v) for v in row))
        CONSOLE.print(t)
    else:
        print(f"\n--- {title} ---\n  " + " | ".join(columns))
        for row in rows:
            print("  " + " | ".join(str(v) for v in row))


def pause(ctx: "Context", message: str = "Press Enter to continue...", *, keep_screen: bool = False) -> None:
    if ctx.pace is not None:
        if keep_screen:  # what follows belongs on the same screen (the approval under its rule diff)
            time.sleep(ctx.pace)
        else:
            _paced_break(ctx)
        return
    if ctx.no_pause:
        return
    try:
        input(f"\n{message}")
    except EOFError:
        return


def _paced_break(ctx: "Context") -> None:
    """Paced mode (recordings, unattended runs): hold the screen, then start the next part on a clear screen."""
    sys.stdout.flush()
    time.sleep(ctx.pace)
    sys.stdout.write("\033[2J\033[3J\033[H")  # clear the screen and the scrollback, even when stdout is not a TTY
    sys.stdout.flush()


def stage(ctx: "Context") -> None:
    """A screen break that only paced mode takes (each part then fits one terminal screen)."""
    if ctx.pace is not None:
        _paced_break(ctx)


def _short(model: str) -> str:
    """A model name that fits a table column: drop the target prefix, and the decision-models/ family prefix."""
    name = model.split("/", 1)[-1]
    return name.split("/", 1)[-1] if name.startswith("decision-models/") else name


def usd(value: float) -> str:
    return f"${value:.4f}" if value < 1 else f"${value:,.2f}"


def pct(value: float) -> str:
    return f"{100 * value:.0f}%"


# --------------------------------------------------------------------------- context
@dataclass
class Context:
    no_pause: bool
    outputs: dict[str, Any]
    profile: str | None
    region: str
    approve: bool = False
    pace: float | None = None
    results: dict[str, dict[str, Any]] = field(default_factory=dict)
    env: Environment | None = None

    @property
    def live(self) -> bool:
        return bool(self.outputs)

    def session(self):
        import boto3

        return boto3.Session(profile_name=self.profile or None, region_name=self.region)

    def mode_label(self) -> str:
        return "LIVE: AgentCore Runtime" if self.live else "OFFLINE: deterministic stand-ins"

    def run(self, harness: str, ticket: str, tenant: str, customer: int, *, stand_in: bool = False, label: str | None = None) -> dict[str, Any]:
        print(f"\n  {'LIVE AWS CALL' if self.live else 'LOCAL SIMULATION'}: {harness} / {ticket} / {tenant}", flush=True)
        if self.live:
            from module13.traffic.runner import runtime_invoker

            if not self.outputs.get("runtimeArn"):
                raise DemoError("the stack has no Runtime yet (run `python -m module13 image build`)")
            invoke = runtime_invoker(self.outputs["runtimeArn"], self.session(), self.outputs.get("region", self.region))
            result = invoke({"harness": harness, "tenant_id": tenant, "ticket_id": ticket, "customer_index": customer, "task_id": f"demo-{uuid.uuid4().hex[:12]}", "run_id": "demo", "model_backend": "stand-in" if stand_in else "bedrock"})
        else:
            if self.env is None:
                self.env = Environment(mode="mock", run_id="demo", print_emf=False)
            result = run_task(self.env, harness_name=harness, tenant_id=tenant, ticket_id=ticket, customer_index=customer).to_dict()
        if label:
            self.results[label] = result
        return result

    def store(self) -> stack_mod.RoutingStore:
        if self.live:
            return stack_mod.RoutingStore(self.session().client("s3"), self.outputs.get("dataBucketName"))
        return stack_mod.RoutingStore()


# --------------------------------------------------------------------------- shared views
def show_record(record: dict[str, Any], title: str) -> None:
    s = record["summary"]
    table(
        title,
        ["Measure", "Value"],
        [
            ["Outcome", f"{s['outcome']} ({'resolved' if s['resolved'] else 'not resolved'})"],
            ["Turns (model calls in the loop)", s["turns"]],
            ["Model calls in the task", s["model_calls"]],
            ["Uncached input tokens", f"{s['input_tokens']:,}"],
            ["Cache read tokens", f"{s['cache_read_tokens']:,}"],
            ["Cache write tokens", f"{s['cache_write_tokens']:,}"],
            ["Output tokens", f"{s['output_tokens']:,}"],
            ["Cache hit ratio", pct(s["cache_hit_ratio"])],
            ["Task seconds", f"{s['task_seconds']:.1f}"],
            ["Cost of this task", usd(s["cost_usd"])],
            ["Cost by role", ", ".join(f"{k} {usd(v)}" for k, v in s["cost_by_role"].items())],
        ],
    )


def show_calls(record: dict[str, Any]) -> None:
    rows = []
    for i, c in enumerate(record["calls"], 1):
        rows.append([i, c["role"], (c.get("served_model") or c["model_id"]).split("/")[-1][:28], f"{c['input_tokens']:,}", f"{c['cache_read_tokens']:,}", f"{c['cache_write_tokens']:,}", f"{c['output_tokens']:,}", f"{c['latency_ms']:.0f}", usd(c["cost_usd"])])
    table("Every model call in the task", ["#", "Role", "Model", "Input", "Cache read", "Cache write", "Output", "ms", "Cost"], rows)


def compare(records: dict[str, dict[str, Any]], title: str) -> None:
    rows = []
    base = None
    for label, record in records.items():
        s = record["summary"]
        base = base or s["cost_usd"]
        rows.append([label, s["outcome"], s["turns"], f"{s['input_tokens'] + s['cache_read_tokens'] + s['cache_write_tokens']:,}", pct(s["cache_hit_ratio"]), usd(s["cost_usd"]), pct(s["cost_usd"] / base) if base else "-"])
    table(title, ["Harness", "Outcome", "Turns", "Input tokens (all kinds)", "Cache hit", "Cost", "vs first"], rows)


# --------------------------------------------------------------------------- sections
def section_1(ctx: Context) -> None:
    header(f"1 · HOOK: THE INVOICE IS 3 TO 10 TIMES THE DESIGN ESTIMATE  [{ctx.mode_label()}]", "cyan")
    box(
        "The task we follow",
        f"Customer {DEMO['tenant']} reports a double charge. The Lumen Cloud support agent (Strands on AgentCore Runtime, Claude Sonnet 5.5 on Bedrock)\n"
        "looks up the account, compares the invoice with the processor's charges, reads the processor events, checks the refund policy and refunds\n"
        "the duplicate. One question becomes a loop of model calls, and every call resends everything before it.",
    )
    note("The guide's illustration of this task costs about $0.38 at $3/$15 per million tokens. Ours is smaller and priced at Sonnet 5.5's $2.20/$11.")
    pause(ctx)


def section_2(ctx: Context) -> None:
    header("2 · MEASURE THE TASK, NOT THE REQUEST (harness v1-baseline)", "green")
    record = ctx.run("v1-baseline", DEMO["ticket"], DEMO["tenant"], DEMO["customer_index"], label="v1-baseline")
    show_record(record, "One task, one record (EMF, namespace Agentic/UnitEconomics)")
    stage(ctx)
    show_calls(record)
    note("Dimensions are HarnessVersion, TenantTier and TaskClass. TenantId and TaskId are properties: queryable in Logs Insights, never metric dimensions.")
    if ctx.live:
        note(f"CloudWatch dashboard: {ctx.outputs.get('dashboardName')}  (cost per resolved task = SUM(CostUSD) / SUM(Resolved), by harness version)")
    box("Definition of resolved", "Exactly one refund, of the duplicate charge, for its exact amount, and a reply in the required format.\nChecked against the tools' side-effect ledger, never by asking a model. Failed tasks stay in the numerator.", "green")
    pause(ctx)


def section_3(ctx: Context) -> None:
    header("3 · FEWER TOKENS AND PROMPT CACHING (harness v2-cached)", "yellow")
    v1, v2 = config.harness("v1-baseline"), config.harness("v2-cached")
    table(
        "What changed between v1 and v2 (module13/config/harnesses.json)",
        ["Setting", "v1-baseline", "v2-cached"],
        [
            ["Clock in the system prompt", "refreshed every call", "date in the user message"],
            ["Tool order", "unordered", "sorted"],
            ["Cache checkpoints", "system 5m, history 5m", "tools 1h, system 1h, history 5m"],
            ["Log results", "raw excerpt", "shaped at the tool"],
            ["Tool result ceiling", "none", f"{v2['investigator']['tool_result_ceiling_tokens']:,} tokens"],
            ["maxTokens", f"{v1['investigator']['max_tokens']:,}", f"{v2['investigator']['max_tokens']:,}"],
        ],
    )
    if "v1-baseline" not in ctx.results:
        ctx.run("v1-baseline", DEMO["ticket"], DEMO["tenant"], DEMO["customer_index"], label="v1-baseline")
    if not ctx.live:
        # Warm the shared prefix the way earlier traffic would (another tenant, same harness).
        ctx.run("v2-cached", "T-BILL-DUP-2", "bluefin-logistics", 1)
    stage(ctx)
    record = ctx.run("v2-cached", DEMO["ticket"], DEMO["tenant"], DEMO["customer_index"], label="v2-cached")
    show_calls(record)
    stage(ctx)
    compare({k: ctx.results[k] for k in ("v1-baseline", "v2-cached")}, "Same task, same answer quality")
    note("v1 still pays a cache-write premium on every call and reads nothing back. Nothing errors; only the cache-read count shows it.")
    note("The same cost from a second source: `python -m module13 athena query` prices the invocation logs (requestMetadata use_case = m13-<harness>).")
    pause(ctx)


def _evaluation(ctx: Context, use_case: str) -> dict[str, Any]:
    found = ctx.store().evaluation(use_case)
    if found:
        return found
    if ctx.live:
        raise DemoError(f"no saved {use_case} evaluation; pre-run `python -m module13 route evaluate --use-case {use_case} --candidate baseten --candidate haiku{' --candidate decision' if use_case == 'triage' else ''} --stack ... --yes`")
    from module13.support.decision import mock_sender

    arms = evaluate.default_arms("openai/gpt-oss-120b")
    chosen = [arms["incumbent"], arms["baseten"], arms["haiku"]] + ([arms["decision"]] if use_case == "triage" else [])
    result = evaluate.run(use_case, chosen, lambda arm: mock_sender() if arm.target == "baseten-decision" else mock_model.FakeGatewayMessages(arm.model))
    ctx.store().save_evaluation(result)
    return result


def _live_rules(ctx: Context) -> list[dict[str, Any]]:
    if not ctx.live:
        path = stack_mod.LOCAL_DIR / "routing" / "mock-gateway-rules.json"
        return json.loads(path.read_text()) if path.exists() else []
    return rules.GatewayRules(ctx.session().client("bedrock-agentcore-control"), ctx.outputs["gatewayId"]).list()


def warm_tuned(ctx: Context) -> None:
    """Start one call to the imported model in the background, so its cold start (up to about 2 minutes) is over by the second half of beat 4."""
    if not (ctx.live and ctx.outputs.get("tunedModelArn")):
        return
    import threading

    from module13.finetune import bedrock_import as bi

    def run() -> None:
        try:
            bi.invoke(ctx.session().client("bedrock-runtime"), ctx.outputs["tunedModelArn"], config.prompt("triage.md"), "I was charged twice this month.", 16, retries=12)
        except Exception:  # noqa: BLE001 - v3-tuned falls back to the v3 route if the model is still cold
            pass

    threading.Thread(target=run, daemon=True).start()


def section_4(ctx: Context) -> None:
    section_4_route(ctx)
    section_4_v3(ctx)
    pause(ctx, "Press Enter for the fine-tuned triage model (optimizing for steady volume)...")
    show_tuned(ctx)
    pause(ctx)


def section_4_route(ctx: Context) -> None:
    header("4 · ROUTE WORK TO THE RIGHT MODEL (Baseten, admitted by evaluation)", "magenta")
    warm_tuned(ctx)
    arms = evaluate.default_arms((ctx.outputs.get("basetenModels") or ["openai/gpt-oss-120b"])[0])
    approvals = []
    admitted_by: dict[str, set[str]] = {}
    for use_case in ("triage", "howto"):
        ev = _evaluation(ctx, use_case)
        rows = []
        for name, arm in sorted(ev["arms"].items(), key=lambda kv: (kv[0] != "incumbent", kv[0] != "tuned", kv[0])):
            comp = ev["comparisons"].get(name, {})
            rows.append([name, _short(arm["model"]), f"{arm['passes']}/{arm['n']}", f"[{arm['pass_ci95'][0]:.2f}, {arm['pass_ci95'][1]:.2f}]", f"${arm['cost_per_1k_usd']:.3f}" if arm["cost_per_1k_usd"] is not None else "-", f"{arm['latency_p50_ms']:.0f}", comp.get("difference_ci95", "-"), comp.get("cost_ratio", "-"), "ADMIT" if comp.get("admit") else ("incumbent" if name == "incumbent" else "no")])
        table(f"Pre-run evaluation {ev['evaluation_id']} ({ev['status']})", ["Arm", "Model", "Pass", "95% CI", "Per 1k req", "p50 ms", "Diff CI (pts)", "Cost ratio", "Decision"], rows)
        if use_case == "triage":
            stage(ctx)
        if "baseten" in ev.get("admitted", []):
            approvals.append(rules.approval_from_evaluation(ev, "baseten", arms))
        admitted_by[use_case] = set(ev.get("admitted", []))
        if use_case == "triage" and "decision" in admitted_by[use_case]:
            note("Triage is a classification, so the gate also tried a model built for it: Baseten's decision model answers labelled questions "
                 "with probabilities instead of generating text. It passes at a fraction of the generalists' price, so v3 sends triage to it, "
                 "with the gateway route below as its fallback.")
    note("Rule: admit only when the 95% lower bound of the pass-rate difference is at least -5 points and cost is at most 0.5x the incumbent's.")
    if {"baseten", "haiku"} <= admitted_by.get("howto", set()):
        note("For how-to answers, which need generated text, two small generalists pass at about the same price per token: one native gateway "
             "rule puts gpt-oss on Baseten in front and Claude Haiku on Bedrock behind it, so that lane has two independent providers. The same "
             "rule mechanism is triage's fallback. The gate re-runs whenever a price or a model changes.")
    elif "baseten" in admitted_by.get("howto", set()):
        note("Baseten passes the gate; the rule falls back to the incumbent on Bedrock.")
    pause(ctx, "Press Enter for the rule diff (approve --dry-run)...")
    live_rules = _live_rules(ctx)
    plan = rules.plan(live_rules, approvals)
    for want in plan.create + [b for _, b in plan.update]:
        route = want["actions"][0]["routeToTarget"]["staticRoute"]
        fb = route.get("fallback", {}).get("targetFallback", [{}])[0]
        alias = want['conditions'][0]['matchModels']['anyOf'][0]['value']
        role = " (fallback for the decision model)" if "triage" in alias else ""
        box(("Native gateway rule (create)" if want in plan.create else "Native gateway rule (update)") + role, f"matchModels  {want['conditions'][0]['matchModels']['anyOf'][0]['value']}\nroute to     {route['targetName']} / {route['model']}\nfallback     {fb.get('targetName')} / {fb.get('model')} on 429, 5XX, connection error, first byte > {route.get('fallback', {}).get('firstByteTimeoutMilliseconds')} ms\nbreaker      {route.get('fallback', {}).get('circuitBreaker', {}).get('mode')}", "magenta")
    print(f"  dry run: {plan.changes} rule change(s)")
    if plan.changes and (ctx.approve or not ctx.live):
        pause(ctx, "Press Enter to approve (writes the rules)...", keep_screen=True)
        ctx.store().save_approvals(approvals)
        if ctx.live:
            done = rules.GatewayRules(ctx.session().client("bedrock-agentcore-control"), ctx.outputs["gatewayId"]).apply(plan)
        else:
            path = stack_mod.LOCAL_DIR / "routing" / "mock-gateway-rules.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps([dict(rules.render(a), ruleId=f"mock-{i}") for i, a in enumerate(approvals)], indent=2))
            done = {"create": len(plan.create), "update": len(plan.update)}
        print(f"  approved; rules written: {done}")
    elif plan.changes:
        note("Live mode: pass --approve to write the rules from the driver, or run `python -m module13 route approve --use-case triage --stack ...`.")


def section_4_v3(ctx: Context) -> None:
    if "v2-cached" not in ctx.results:
        ctx.run("v2-cached", DEMO["ticket"], DEMO["tenant"], DEMO["customer_index"], label="v2-cached")
    header("4 · v3: THE SAME TASK WITH TRIAGE ON BASETEN", "magenta")
    record = ctx.run("v3-routed", DEMO["ticket"], DEMO["tenant"], DEMO["customer_index"], label="v3-routed")
    show_calls(record)
    stage(ctx)
    howto = ctx.run("v3-routed", "T-HOWTO-SSO", DEMO["tenant"], DEMO["customer_index"], label="v3-howto")
    howto_v2 = ctx.run("v2-cached", "T-HOWTO-SSO", DEMO["tenant"], DEMO["customer_index"], label="v2-howto")
    triage = next((c for c in record["calls"] if c["role"] == "triage"), {})
    note(f"Triage served by {(triage.get('served_model') or '').split('/', 1)[-1]} in {triage.get('latency_ms', 0):.0f} ms"
         + (f" (fell back: {triage.get('extra', {}).get('fallback_from')})" if triage.get("served_via_fallback") else "") + ".")
    compare({"v2-cached": ctx.results["v2-cached"], "v3-routed": record}, "Billing dispute: triage on Baseten's decision model, investigation stays on the frontier model")
    compare({"v2 how-to": howto_v2, "v3 how-to": howto}, "How-to question: the whole task moved to the small-model lane")


def _tuned_report(ctx: Context) -> dict[str, Any]:
    if ctx.live and ctx.outputs.get("modelsBucketName"):
        try:
            body = ctx.session().client("s3").get_object(Bucket=ctx.outputs["modelsBucketName"], Key="models/triage-qwen3-4b/v1/m13_report.json")["Body"].read()
            return json.loads(body)
        except Exception:  # noqa: BLE001 - fall back to the recorded report
            pass
    return json.loads((ROOT / "module13" / "fixtures" / "finetune_report_v1.json").read_text())


def _tuned_evaluation(ctx: Context) -> dict[str, Any] | None:
    found = ctx.store().evaluation("triage:tuned")
    if found or ctx.live:
        return found
    arms = evaluate.default_arms("openai/gpt-oss-120b", tuned_model_arn="mock")
    result = evaluate.run("triage", [arms["incumbent"], arms["tuned"], arms["baseten"], arms["haiku"]], lambda arm: mock_model.FakeGatewayMessages(arm.price_model if arm.target == "bedrock-import" else arm.model))
    ctx.store().save_evaluation(result)
    return result


def show_tuned(ctx: Context) -> None:
    """Beat 4, second half: a small model trained for this one job, admitted by the same gate, priced for steady volume."""
    show_tuned_train(ctx)
    stage(ctx)
    show_tuned_volume(ctx)


def show_tuned_train(ctx: Context) -> None:
    header("4 · OR OWN THE MODEL: TRAINED FOR THIS ONE JOB (Modal trains, Bedrock serves)", "magenta")
    r = _tuned_report(ctx)
    box("Trained on Modal, outside the AWS account",
        f"Base {r['base_model']} (Apache 2.0), LoRA fine-tune on one {r['gpu']} GPU: {r['train_examples']} synthetic support tickets, {r['epochs']:g} epochs, "
        f"{r['train_seconds'] / 60:.0f} minutes of training, about ${r['estimated_gpu_usd']:.2f} of GPU time.\n"
        "Synthetic data only: Modal reads it from, and writes the merged weights to, a private bucket in this account through its OIDC identity (no stored keys).\n"
        "Amazon Bedrock Custom Model Import serves the weights: no instances, scales to zero, billed per active minute (1 Custom Model Unit).", "magenta")
    table("The training run's own report (golden set never trained on)", ["Model", "Golden set (40)", "Validation (108 held out)", "Missed"],
          [["Base model", f"{r['base_golden']['class_accuracy']:.1%}", "-", "; ".join(m["message"][:48] for m in r["base_golden"].get("misses", [])) or "-"],
           ["Fine-tuned", f"{r['golden']['class_accuracy']:.1%}", f"{r['validation']['class_accuracy']:.1%} class, {r['validation']['class_and_priority_accuracy']:.1%} with priority", "-"]])
    stage(ctx)
    ev = _tuned_evaluation(ctx)
    if ev:
        rows = []
        for name, arm in sorted(ev["arms"].items(), key=lambda kv: (kv[0] != "incumbent", kv[0] != "tuned", kv[0])):
            comp = ev["comparisons"].get(name, {})
            rows.append([name, _short(arm["model"]), f"{arm['passes']}/{arm['n']}", f"[{arm['pass_ci95'][0]:.2f}, {arm['pass_ci95'][1]:.2f}]", f"{arm['latency_p50_ms']:.0f}", comp.get("difference_ci95", "-"), "ADMIT" if comp.get("admit") else ("incumbent" if name == "incumbent" else "no")])
        table(f"The same gate, same golden set: {ev['evaluation_id']}", ["Arm", "Model", "Pass", "95% CI", "p50 ms", "Diff CI (pts)", "Decision"], rows)
        note("Latency for the tuned model is a direct InvokeModel call; the other arms go through the gateway.")



def show_tuned_volume(ctx: Context) -> None:
    from module13.support import pricing

    header("4 · WHEN TO OWN THE MODEL: PRICE, VOLUME AND CONTROL", "magenta")
    entry = config.prices()["models"]["bedrock-import/m13-triage-qwen3-4b"]
    rows = []
    for model, label, tokens_in, tokens_out in (("us.anthropic.claude-sonnet-5-5", "Claude Sonnet 5.5 (v1, v2)", 242, 15),
                                                ("us.anthropic.claude-haiku-5-5", "Claude Haiku 5.5 (fallback)", 242, 15),
                                                ("openai/gpt-oss-120b", "gpt-oss-120b on Baseten (fallback)", 242, 15),
                                                (evaluate.DECISION_MODEL, "Baseten decision model (v3)", DECISION_TOKENS_IN, 2)):
        other = pricing.price_entry(model)
        per = (tokens_in * other["input"] + tokens_out * other["output"]) / 1e6
        even = pricing.break_even_requests_per_second(entry, per)
        rows.append([label, f"${per * 1000:.4f}", f"{even:.1f} a second" if even <= 80 else f"{even:.0f} a second (beyond one copy)"])
    table("Per-token models vs one tuned copy billed by the minute ($4.71 an hour while active)", ["Triage on", "Per 1,000 triage", "Tuned model is cheaper above"], rows)
    note(f"The tuned model per 1,000 triage: ${pricing.time_billed_per_request(entry, 10) * 1000:.3f} at a steady 10 a second, "
         f"${pricing.time_billed_per_request(entry, 80) * 1000:.4f} at 80 (one copy measured 80 a second).")
    note("On price, the purpose-built classifier wins triage at every volume one tuned copy can serve, so it runs v3. The tuned model's case is "
         "ownership: weights in your account under your IAM, tags and budgets, portable between hosts, and cheaper than the per-token "
         "generalists above about 40 a second. Same gate either way.")
    pause(ctx, "Press Enter to run the same task on v3-tuned...")
    record = ctx.run("v3-tuned", DEMO["ticket"], DEMO["tenant"], DEMO["customer_index"], label="v3-tuned")
    show_calls(record)
    triage = next((c for c in record["calls"] if c["role"] == "triage"), {})
    note(f"Triage served by {triage.get('served_model') or triage.get('model_id')} in {triage.get('latency_ms', 0):.0f} ms"
         + (f" (fell back: {triage.get('extra', {}).get('fallback_from')})" if triage.get("served_via_fallback") else "")
         + "; its cost is priced at the reference volume of 50 a second (module13/config/prices.json).")


def _history(ctx: Context, days: int = 7) -> list[dict[str, Any]]:
    if not ctx.live:
        return []
    from module13.finout.feed import read_records

    s3 = ctx.session().client("s3")
    today = datetime.now(timezone.utc).date()
    records = []
    for back in range(days + 1):
        records += read_records(s3, ctx.outputs["dataBucketName"], (today - timedelta(days=back)).isoformat())
    return [r for r in records if r.get("run_id", "").startswith("seed")]


def section_5(ctx: Context) -> None:
    section_5_bill(ctx)
    pause(ctx, "Press Enter for the release gate...")
    section_5_gate(ctx)
    pause(ctx, "Press Enter for the circuit breaker...")
    section_5_breaker(ctx)
    pause(ctx)


def section_5_bill(ctx: Context) -> None:
    header("5 · GOVERN COST AS THE SYSTEM GROWS (AWS Cost Explorer, Budgets, Anomaly Detection, Omni gate, TaskBudget)", "blue")
    history = _history(ctx)
    if history:
        agg: dict[tuple, list[float]] = defaultdict(lambda: [0.0, 0, 0])
        for r in history:
            key = (r["started_at"][:10], r.get("harness") or r["harness_version"])
            agg[key][0] += r["summary"]["cost_usd"]
            agg[key][1] += 1 if r["resolved"] else 0
            agg[key][2] += 1
        table("Cost per resolved task by day, from the task records (seeded traffic)", ["Day", "Harness", "Tasks", "Resolved", "Cost", "Per resolved task"], [[d, h, v[2], v[1], usd(v[0]), usd(v[0] / v[1]) if v[1] else "-"] for (d, h), v in sorted(agg.items())])
    else:
        note("Offline: the seeded history exists only in the deployed demo account (see docs/SEED_AND_TRAFFIC_PLAN.md).")
    stage(ctx)
    show_cost_explorer(ctx)
    stage(ctx)
    show_governance(ctx)


def section_5_gate(ctx: Context) -> None:
    header("5 · BEFORE THE RELEASE: THE CLOUDWATCH OMNI RELEASE GATE", "blue")
    show_release_gate(ctx)


def section_5_breaker(ctx: Context) -> None:
    header("5 · AT RUNTIME: THE TASKBUDGET CIRCUIT BREAKER", "blue")
    box(
        "A bad release, on the real model",
        "v2-regressed is v2 after a release we break on purpose: get_payment_records now also returns the account's full ledger\n"
        "(about 11,000 tokens) and the same config change dropped the 2,000-token result ceiling. Every later model call re-reads it.\n"
        "The billing-dispute budget comes from history: p99 x 1.5 of 84 resolved live tasks (`python -m module13 budgets suggest`).",
        "blue",
    )
    record = ctx.run("v2-regressed", DEMO["ticket"], DEMO["tenant"], DEMO["customer_index"], label="regressed")
    s = record["summary"]
    budget = s.get("budget") or {}
    ledger = [t for t in record["tool_calls"] if t["name"] == "get_payment_records"]
    limits = config.budgets()["limits"]["billing_dispute"]
    table("TaskBudget (guide Listing 6)", ["Measure", "Value"], [
        ["Outcome", s["outcome"]],
        ["Tripped on", budget.get("reason", "-")],
        ["Turns when stopped", f"{budget.get('turns', s['turns'])} (limit {limits['max_turns']})"],
        ["Input tokens when stopped", f"{budget.get('input_tokens', 0):,} (limit {limits['max_input_tokens']:,})"],
        ["Payment records result", f"{ledger[0]['result_tokens_est']:,} tokens" if ledger else "-"],
        ["Cost of this task", usd(s["cost_usd"])],
        ["Reply", record["reply"][:90]],
    ])
    note("Measured without the budget (two live runs): the regressed task still resolves, but reads 85,000 input tokens and costs $0.081, "
         "about 5x v2's $0.017. Without a budget that release quietly multiplies cost per resolved task; with one it fails loudly in the "
         "first minutes: TaskBudgetExceeded rises on the dashboard, tasks go to people, and you roll back the harness version.")


def section_6(ctx: Context) -> None:
    header("6 · CLOSE: COST PER RESOLVED TASK AT EACH STEP", "cyan")
    for k in ("v1-baseline", "v2-cached", "v3-routed"):
        if k in ctx.results:
            continue
        try:
            ctx.run(k, DEMO["ticket"], DEMO["tenant"], DEMO["customer_index"], label=k)
        except Exception as error:  # noqa: BLE001 - v3 needs its approved gateway route
            if k != "v3-routed":
                raise
            note(f"v3-routed did not run ({type(error).__name__}): it needs the Baseten target and the approved routes from section 4.")
    shown = {k: ctx.results[k] for k in ("v1-baseline", "v2-cached", "v3-routed") if k in ctx.results}
    compare(shown, "The demo task, resolved at every step")
    show_native_cost(ctx, shown)
    stage(ctx)
    show_mix(ctx)
    show_quality(ctx)


def show_native_cost(ctx: Context, records: dict[str, dict[str, Any]], wait_s: float = 180.0) -> None:
    """AgentCore agent cost visibility's own estimate for the same sessions, next to the task records."""
    if not ctx.live:
        note("Live mode adds AgentCore agent cost visibility: AgentCore's own per-session cost estimate for the same tasks.")
        return
    from module13.traffic.runner import session_id

    group = f"/aws/bedrock-agentcore/runtimes/{ctx.outputs.get('runtimeId')}-DEFAULT"
    wanted = {session_id(r["task_id"]): label for label, r in records.items()}
    expected = {session_id(r["task_id"]): sum(1 for c in r["calls"] if c["provider"] == "bedrock") for r in records.values()}
    logs = ctx.session().client("logs")
    query = ("filter ispresent(attributes.aws.cost.total) and kind = 'CLIENT' | stats sum(attributes.aws.cost.total) as model_usd, count() as calls by attributes.session.id as session")
    deadline = time.monotonic() + wait_s
    found: dict[str, tuple[float, int]] = {}
    def complete() -> bool:
        return all(sid in found and found[sid][1] >= expected[sid] for sid in wanted)

    while time.monotonic() < deadline and not complete():
        qid = logs.start_query(logGroupName=group, startTime=int(time.time()) - 6 * 3600,  # a long rehearsal can run past an hour
                                 endTime=int(time.time()) + 60, queryString=query)["queryId"]
        while True:
            res = logs.get_query_results(queryId=qid)
            if res["status"] in ("Complete", "Failed", "Cancelled", "Timeout"):
                break
            time.sleep(1)
        for row in res.get("results", []):
            cell = {c["field"]: c["value"] for c in row}
            if cell.get("session") in wanted:
                found[cell["session"]] = (float(cell["model_usd"]), int(cell["calls"]))
        if not complete():
            print(f"\r  waiting for AgentCore's spans ({len(found)} of {len(wanted)} sessions so far)...", end="", flush=True)
            time.sleep(10)
    print("\r" + " " * 70 + "\r", end="", flush=True)
    rows = []
    for sid, label in wanted.items():
        ours = records[label]["summary"]["cost_by_provider"].get("bedrock", 0.0)
        if sid in found:
            native, calls = found[sid]
            share = f"{calls} of {expected[sid]}"
            rows.append([label, usd(ours), usd(native), share, f"{(native - ours) / ours * 100:+.1f}%" if ours and calls >= expected[sid] else "spans still arriving"])
        else:
            rows.append([label, usd(ours), "pending", "-", "-"])
    table("AgentCore agent cost visibility: AgentCore's own estimate for the same sessions (Bedrock model calls)", ["Harness", "Task record (Bedrock)", "AgentCore estimate", "Priced calls", "Difference"], rows)
    note("Estimated at public list prices on each span; Runtime compute (about $0.0003 a task) arrives 15 to 35 minutes after a session ends. Baseten calls are outside AWS, so they appear only in our records.")


def show_release_gate(ctx: Context, latest: int = 5) -> None:
    """CloudWatch Omni experiment runs: each harness version gated before it takes traffic."""
    if not ctx.live:
        note("Live mode shows the CloudWatch Omni experiment m13-release-gate: one run per harness version, Passed or Failed before release.")
        return
    from module13 import release_gate as rg

    omni = ctx.session().client("cloudwatchomni", region_name=ctx.region)
    experiment = next((e for e in omni.list_experiments().get("items", []) if e.get("name") == rg.EXPERIMENT_NAME), None)
    if experiment is None:
        note("No release-gate experiment yet: run `python -m module13 gate --stack ... --harness v2-cached --yes`.")
        return
    runs = sorted(omni.list_experiment_runs(experimentId=experiment["experimentId"]).get("items", []), key=lambda r: str(r.get("createdAt")), reverse=True)
    seen: set[str] = set()
    rows = []
    for r in runs:
        harness = (r.get("metadata") or {}).get("harness", "?")
        if harness in seen or r.get("ruleName") != rg.RULE["name"]:
            continue
        seen.add(harness)
        rows.append([harness, r.get("targetVersion", "-"), str(r.get("verdict", "-")).title(), f"{r.get('passed', 0)} of {r.get('casesTotal', 0)}", r.get("verdictReason", "-"), "last passing run" if r.get("controlRunId") else "-"])
        if len(rows) >= latest:
            break
    box("Before the release: a CloudWatch Omni experiment gates every harness version",
        f"{len(rg.CASES)} fixed support tasks run on the candidate through the Runtime. Scored by code, not a judge: within its cost budget\n"
        "(p99 x 1.5 of the current release) and resolved. Omni compares each run with the last passing run and returns the verdict;\n"
        "the pipeline step exits non-zero on Failed. Command: python -m module13 gate --stack <stack> --harness <name> --yes", "blue")
    table(f"Experiment {rg.EXPERIMENT_NAME}: latest run per harness", ["Harness", "Version", "Verdict", "Cases passed", "Reason", "Compared with"], rows)
    note("The bad release fails the gate before it ships. If one slips through anyway, TaskBudget stops it at runtime:")


def show_cost_explorer(ctx: Context, days: int = 7) -> None:
    """The bill side: AWS Cost Explorer by service for the workload's cost allocation tag (or the whole isolated account until tag data arrives)."""
    if not ctx.live:
        note("Live mode adds AWS Cost Explorer: daily cost by service for the Workload cost allocation tag.")
        return
    ce = ctx.session().client("ce", region_name="us-east-1")
    end = datetime.now(timezone.utc).date() + timedelta(days=1)
    start = end - timedelta(days=days)
    workload = ctx.outputs.get("workloadTag", "")
    query = {"TimePeriod": {"Start": start.isoformat(), "End": end.isoformat()}, "Granularity": "DAILY", "Metrics": ["UnblendedCost"], "GroupBy": [{"Type": "DIMENSION", "Key": "SERVICE"}]}
    try:
        result = ce.get_cost_and_usage(**query, Filter={"Tags": {"Key": "Workload", "Values": [workload]}})
        scope = f"tag Workload = {workload}"
        if not any(day["Groups"] for day in result["ResultsByTime"]):
            result = ce.get_cost_and_usage(**query)
            scope = "the whole demo account (isolated; tagged cost appears from the day after tag activation)"
    except Exception as error:  # noqa: BLE001 - the panel is informational
        note(f"Cost Explorer not readable ({type(error).__name__}).")
        return
    totals: dict[str, float] = defaultdict(float)
    by_day: dict[str, dict[str, float]] = defaultdict(dict)
    for day in result["ResultsByTime"]:
        for g in day["Groups"]:
            amount = float(g["Metrics"]["UnblendedCost"]["Amount"])
            if amount >= 0.005:
                totals[g["Keys"][0]] += amount
                by_day[day["TimePeriod"]["Start"]][g["Keys"][0]] = amount
    top = [k for k, _ in sorted(totals.items(), key=lambda kv: -kv[1])][:4]
    short = {k: k.replace("Amazon ", "").replace("AWS ", "")[:22] for k in top}
    rows = [[d] + [usd(by_day[d].get(k, 0.0)) if by_day[d].get(k) else "-" for k in top] + [usd(sum(by_day[d].values()))] for d in sorted(by_day)]
    if rows:
        table(f"AWS Cost Explorer, daily cost by service ({scope})", ["Day"] + [short[k] for k in top] + ["All services"], rows)
    note("The bill and the task records agree on the trend; the task records add what the bill cannot: cost per resolved task by harness, tenant and step. "
         "Partner spend (Modal training, Baseten Model APIs) is billed outside AWS and appears in the partners' own usage APIs; a FinOps platform such as Finout can join both.")


def show_governance(ctx: Context) -> None:
    """AWS-native guards on the same spend: AI cost budgets (account and agent role), AWS Budgets, Cost Anomaly Detection."""
    if not ctx.live:
        note("Live mode adds the AWS-native guards: AI cost budgets for the account and the agent's IAM role, the workload budget and Cost Anomaly Detection.")
        return
    from module13 import governance as gv
    session = ctx.session()
    budgets = session.client("budgets", region_name="us-east-1")
    account = ctx.outputs.get("accountId")
    def today(b: dict) -> str:
        spend = float(b["spend_usd"] or 0)
        if spend == 0 and b["name"].endswith("-agent-daily"):
            return f"no attributed spend yet of ${float(b['limit_usd']):.2f} (IAM principal data can lag up to 24 hours)"
        return f"${spend:.2f} of ${float(b['limit_usd']):.2f} today"

    rows = [[b["name"], today(b), b["health"] or "-"] for b in gv.status(budgets, account, ctx.outputs.get("resourcePrefix", "m13-demo"))]
    workload = ctx.outputs.get("workloadTag", "")
    try:
        for b in budgets.describe_budgets(AccountId=account).get("Budgets", []):
            if b["BudgetName"].startswith(workload) and b.get("CalculatedSpend"):
                spend = b["CalculatedSpend"].get("ActualSpend", {}).get("Amount", "0")
                forecast = (b["CalculatedSpend"].get("ForecastedSpend") or {}).get("Amount")
                now = (f"${float(spend):.2f} of ${float(b['BudgetLimit']['Amount']):.0f} this month" + (f", forecast ${float(forecast):.2f}" if forecast else "")) if float(spend) > 0 else \
                      f"no tagged spend yet of ${float(b['BudgetLimit']['Amount']):.0f} (cost allocation tags count from activation, up to 24 hours)"
                rows.append([b["BudgetName"], now, "tag Workload"])
    except Exception as error:  # noqa: BLE001 - the panel is informational
        note(f"AWS Budgets not readable ({type(error).__name__}).")
    try:
        monitors = session.client("ce", region_name="us-east-1").get_anomaly_monitors().get("AnomalyMonitors", [])
        for m in monitors:
            if m.get("MonitorName") == workload:
                rows.append(["Cost Anomaly Detection: " + m["MonitorName"], "monitor on tag Workload, alerts at $2 impact", m.get("MonitorType", "")])
    except Exception as error:  # noqa: BLE001
        note(f"Cost Anomaly Detection not readable ({type(error).__name__}).")
    if rows:
        table("AWS-native guards on the same spend (AI cost budgets update within minutes)", ["Guard", "Now", "Scope"], rows)
    note("AI cost budgets alert at 50, 80 and 100 percent. In an AWS Organizations management account the account budget can also block new Bedrock requests at 100 percent (a service control policy on member accounts).")


def show_quality(ctx: Context, days: int = 8) -> None:
    """AgentCore Evaluations scores by day: the harness changed under them, quality should not."""
    if not ctx.live:
        note("Live mode adds AgentCore Evaluations scores by day (online evaluation on the Runtime's traces).")
        return
    service = f"{ctx.outputs.get('runtimeName')}.DEFAULT"
    cw = ctx.session().client("cloudwatch")
    # Complete UTC days only: today's partial day holds the demo's own runs, including the deliberately regressed one.
    end = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    start = end - timedelta(days=days)  # buckets start at UTC midnight
    evaluators = ("Builtin.GoalSuccessRate", "Builtin.Correctness", "Builtin.Helpfulness", "Builtin.InstructionFollowing", "Builtin.ToolSelectionAccuracy")
    by_day: dict[str, dict[str, str]] = defaultdict(dict)
    for name in evaluators:
        points = cw.get_metric_statistics(Namespace="Bedrock-AgentCore/Evaluations", MetricName=name, Dimensions=[{"Name": "service.name", "Value": service}], StartTime=start, EndTime=end, Period=86400, Statistics=["Average", "SampleCount"])["Datapoints"]
        for p in points:
            by_day[p["Timestamp"].astimezone(timezone.utc).date().isoformat()][name] = f"{p['Average']:.2f} (n={int(p['SampleCount'])})"
    if not by_day:
        note("No AgentCore Evaluations results yet (they arrive some minutes after a session ends).")
        return
    table("AgentCore Evaluations: mean score by day (built-in evaluators, sampled sessions)", ["Day"] + [e.split(".", 1)[1] for e in evaluators], [[d] + [by_day[d].get(e, "-") for e in evaluators] for d in sorted(by_day)])


def show_mix(ctx: Context) -> None:
    """Cost per resolved task over the whole task mix, where routing pays most (how-to questions move entirely)."""
    totals: dict[str, list[float]] = defaultdict(lambda: [0.0, 0, 0])
    if ctx.live:
        for r in _history(ctx):
            t = totals[r["harness"]]
            t[0] += r["summary"]["cost_usd"]
            t[1] += 1 if r["resolved"] else 0
            t[2] += 1
        source = "seeded history in the data bucket"
    else:
        mix = config.tenants()["task_mix"]
        weights = {"billing_dispute": ["T-BILL-DUP", "T-BILL-DUP-2", "T-BILL-SEAT"], "how_to": ["T-HOWTO-API", "T-HOWTO-SSO", "T-HOWTO-EXPORT"], "account_question": ["T-ACCT-PLAN"]}
        for harness in ("v1-baseline", "v2-cached", "v3-routed"):
            for cls, share in mix.items():
                for i in range(round(share * 20)):
                    ticket = weights[cls][i % len(weights[cls])]
                    r = run_task(ctx.env, harness_name=harness, tenant_id="bluefin-logistics", ticket_id=ticket, customer_index=i % 5).to_dict()
                    t = totals[harness]
                    t[0] += r["summary"]["cost_usd"]
                    t[1] += 1 if r["resolved"] else 0
                    t[2] += 1
        source = "20 stand-in tasks per harness in the configured mix (40% billing, 45% how-to, 15% account)"
    if not totals:
        note("No seeded history found yet.")
        return
    base = None
    rows = []
    for harness in ("v1-baseline", "v2-cached", "v3-routed"):
        if harness not in totals:
            continue
        cost, resolved, tasks = totals[harness]
        per = cost / resolved if resolved else 0.0
        base = base or per
        rows.append([harness, tasks, resolved, usd(cost), usd(per), pct(per / base) if base else "-"])
    table(f"Cost per resolved task across the mix ({source})", ["Harness", "Tasks", "Resolved", "Cost", "Per resolved task", "vs v1"], rows)


SECTIONS = (section_1, section_2, section_3, section_4, section_5, section_6)
PARTS = {4: {"route": section_4_route, "v3": section_4_v3, "tuned": show_tuned, "tuned-train": show_tuned_train, "tuned-volume": show_tuned_volume}, 5: {"bill": section_5_bill, "gate": section_5_gate, "breaker": section_5_breaker}}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Module 13: Optimization and Scaling")
    parser.add_argument("--section", type=int, choices=range(1, 7))
    parser.add_argument("--part", choices=sorted({k for v in PARTS.values() for k in v}), help="one part of section 4 (route, v3, tuned) or 5 (bill, gate, breaker)")
    parser.add_argument("--no-pause", action="store_true")
    parser.add_argument("--pace", type=float, help="no prompts: hold each part this many seconds, then clear the screen (for recordings)")
    parser.add_argument("--stack")
    parser.add_argument("--outputs", type=Path)
    parser.add_argument("--approve", action="store_true", help="live mode: write the gateway rules in section 4")
    parser.add_argument("--profile", default=os.environ.get("AWS_PROFILE"))
    parser.add_argument("--region", default=os.environ.get("AWS_REGION", "us-east-1"))
    parser.add_argument("--debug", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        outputs = stack_mod.load_outputs(args.stack, str(args.outputs) if args.outputs else None, args.profile)
        ctx = Context(no_pause=args.no_pause, outputs=outputs, profile=args.profile, region=str(outputs.get("region") or args.region), approve=args.approve, pace=args.pace)
        if not ctx.live:
            mock_model.CACHE.clear()
        if args.part:
            if args.part not in PARTS.get(args.section or 0, {}):
                raise DemoError(f"--part {args.part} needs --section {next(n for n, v in PARTS.items() if args.part in v)}")
            PARTS[args.section][args.part](ctx)
        elif args.section:
            SECTIONS[args.section - 1](ctx)
        else:
            for section in SECTIONS:
                section(ctx)
        return 0
    except KeyboardInterrupt:
        print("\nDemo interrupted.", file=sys.stderr)
        return 130
    except Exception as error:  # noqa: BLE001
        if args.debug:
            raise
        print(f"\nModule 13 demo stopped: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
