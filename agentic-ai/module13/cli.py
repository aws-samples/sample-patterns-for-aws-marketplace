# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Operator commands for Module 13: ``python -m module13 <command>``.

Every command that spends money or changes the stack prints what it will do and
stops unless ``--yes`` is given. ``--mock``
runs the same code against the offline stand-ins and needs no account.

    task run         run one support task (mock, local process, or the deployed Runtime)
    image build      build the Runtime image in CodeBuild and set imageDigest
    route evaluate   replay a golden set on the incumbent and candidates through the Gateway
    route plan       show the native gateway rules the approvals need (no changes)
    route approve    approve an admitted candidate; --dry-run shows the rule diff
    route reset      remove the approvals and every rule this module owns
    feed run         write one day's Finout telemetry and Baseten cost files
    observability enable  turn on CloudWatch Transaction Search (account setting) for AgentCore Observability
    logging enable   point Bedrock invocation logging at the data bucket (saves the old setting; `disable` restores it)
    athena install   create the invocation-log and task-record tables and the cost-per-resolved-task view
    athena query     print cost per resolved task by day and harness from invocation logs
    traffic plan     print a seeding day's task plan
    traffic run      send a seeding day's tasks to the Runtime
    budgets suggest  recompute TaskBudget limits from recorded tasks (p99 x 1.5)
    demo reset       put the stack back to the start-of-demo state
    tuned data       synthetic training tickets (Claude Haiku on Bedrock) to the models bucket
    tuned train      the LoRA fine-tune on Modal, from the stack outputs (modal run)
    tuned status     the fine-tuned triage model: Bedrock import, price, Modal training report
    tuned import     import the Modal-trained weights into Bedrock (Custom Model Import); --set-config
    tuned warm       one call so the next one skips the cold start
    tuned breakeven  the steady volume above which the tuned model is cheaper per triage
    teardown         remove gateway rules and the imported model, then the Pulumi stack (plan unless --yes)
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any

from . import stack as stack_mod
from .support import config


def _session(args: argparse.Namespace):
    import boto3

    return boto3.Session(profile_name=args.profile or None, region_name=args.region)


def _outputs(args: argparse.Namespace, required: bool = True) -> dict[str, Any]:
    outputs = stack_mod.load_outputs(getattr(args, "stack", None), getattr(args, "outputs", None), args.profile)
    if required and not outputs:
        raise stack_mod.StackError("pass --stack (or --outputs) for the deployed stack, or --mock")
    return outputs


def _print(value: Any) -> None:
    print(json.dumps(value, indent=2, sort_keys=False, default=str))


def _confirm(args: argparse.Namespace, what: str) -> bool:
    if args.yes:
        return True
    print(f"\n{what}\nNothing was changed. Re-run with --yes to proceed.")
    return False


def _store(args: argparse.Namespace, outputs: dict[str, Any]) -> stack_mod.RoutingStore:
    if getattr(args, "mock", False) or not outputs:
        return stack_mod.RoutingStore()
    return stack_mod.RoutingStore(_session(args).client("s3"), outputs.get("dataBucketName"))


# --------------------------------------------------------------------------- task
def cmd_task_run(args: argparse.Namespace) -> int:
    from .support.environment import build_environment, settings_from_outputs
    from .support.task import Environment, run_task

    if args.target == "runtime":
        from .traffic.runner import runtime_invoker

        outputs = _outputs(args)
        if not outputs.get("runtimeArn"):
            raise stack_mod.StackError("the stack has no Runtime yet; run `python -m module13 image build --stack ...` first")
        invoke = runtime_invoker(outputs["runtimeArn"], _session(args), outputs.get("region", args.region))
        request = {"harness": args.harness, "tenant_id": args.tenant, "ticket_id": args.ticket, "customer_index": args.customer, "run_id": args.run_id, "task_id": f"task-{os.urandom(8).hex()}", "model_backend": "stand-in" if args.stand_in else "bedrock"}
        if args.max_turns:
            request["budget_override"] = {"max_turns": args.max_turns}
        result = invoke(request)
        _print(result["summary"] if args.summary else result)
        return 0
    if args.mock:
        env = Environment(mode="mock", run_id=args.run_id, print_emf=False)
    else:
        outputs = _outputs(args, required=False)
        env = build_environment(settings_from_outputs(outputs) if outputs else {}, mode="live", session=_session(args), region=args.region, run_id=args.run_id, stream="cli", print_emf=False)
    record = run_task(env, harness_name=args.harness, tenant_id=args.tenant, ticket_id=args.ticket, customer_index=args.customer, budget_override={"max_turns": args.max_turns} if args.max_turns else None)
    _print(record.summary() if args.summary else record.to_dict())
    return 0


# --------------------------------------------------------------------------- image
def cmd_image_build(args: argparse.Namespace) -> int:
    outputs = _outputs(args)
    session = _session(args)
    project, repo, tag = outputs["imageBuildProject"], outputs["imageRepositoryName"], outputs["imageTag"]
    ecr = session.client("ecr")
    try:
        found = ecr.describe_images(repositoryName=repo, imageIds=[{"imageTag": tag}])["imageDetails"]
    except ecr.exceptions.ImageNotFoundException:
        found = []
    if found:
        digest = found[0]["imageDigest"]
        print(f"image {repo}:{tag} already exists ({digest}); not rebuilding")
    else:
        if not _confirm(args, f"Will start CodeBuild project {project} to build and push {repo}:{tag} (about 3 to 5 minutes, a few cents)."):
            return 0
        codebuild = session.client("codebuild")
        build_id = codebuild.start_build(projectName=project)["build"]["id"]
        print(f"started {build_id}")
        while True:
            build = codebuild.batch_get_builds(ids=[build_id])["builds"][0]
            status = build["buildStatus"]
            if status != "IN_PROGRESS":
                break
            print(f"  {build.get('currentPhase', '?')} ...", flush=True)
            time.sleep(15)
        if status != "SUCCEEDED":
            raise stack_mod.StackError(f"image build {build_id} ended {status}; see the operations log group")
        digest = ecr.describe_images(repositoryName=repo, imageIds=[{"imageTag": tag}])["imageDetails"][0]["imageDigest"]
    print(f"imageDigest = {digest}")
    if args.stack and args.set_config:
        stack_mod.set_config(args.stack, "imageDigest", digest, args.profile)
        print(f"set imageDigest on stack {args.stack}; now run `pulumi -C module13/infrastructure/pulumi up --stack {args.stack}`")
    return 0


# --------------------------------------------------------------------------- route
def _arms(args: argparse.Namespace, outputs: dict[str, Any]):
    from .routing.evaluate import default_arms

    models = outputs.get("basetenModels") or ["openai/gpt-oss-120b"]
    return default_arms(args.baseten_model or models[0], tuned_model_arn=outputs.get("tunedModelArn") or ("mock" if args.mock else None))


def _senders(args: argparse.Namespace, outputs: dict[str, Any]):
    from .support.mock_model import FakeGatewayMessages
    from .support.models import gateway_sender

    if args.mock:
        from .support.decision import mock_sender

        return lambda arm: mock_sender() if arm.target == "baseten-decision" else FakeGatewayMessages(arm.price_model if arm.target == "bedrock-import" else arm.model)
    session = _session(args)
    send = gateway_sender(outputs["gatewayUrl"], outputs.get("region", args.region), session)

    def for_arm(arm):
        if arm.target == "bedrock-import":
            from .finetune.bedrock_import import messages_sender

            return messages_sender(session.client("bedrock-runtime"), arm.model, arm.price_model)
        if arm.target == "baseten-decision":
            from .support.decision import sender as decision_sender

            secrets = session.client("secretsmanager")
            key: list[str] = []

            def api_key() -> str:
                if not key:
                    key.append(secrets.get_secret_value(SecretId=outputs["basetenSecretArn"])["SecretString"])
                return key[0]
            return decision_sender(api_key)
        return send
    return for_arm


def cmd_route_evaluate(args: argparse.Namespace) -> int:
    from .routing import evaluate

    outputs = {} if args.mock else _outputs(args)
    arms_all = _arms(args, outputs)
    if args.use_case != "triage" and {"decision", "tuned"} & set(args.candidate or []):
        raise stack_mod.StackError("the decision and tuned candidates classify tickets: use them with --use-case triage")
    arms = [arms_all["incumbent"]] + [arms_all[c] for c in args.candidate]
    items = config.golden(evaluate.USE_CASES[args.use_case]["golden"])
    if args.n:
        items = items[: args.n]
    estimate = evaluate.estimate(args.use_case, arms, items)
    _print({"estimate": estimate})
    if not args.mock and not _confirm(args, f"Will make {estimate['calls']} model calls through the gateway (estimated ${estimate['estimate_usd']:.4f})."):
        return 0
    result = evaluate.run(args.use_case, arms, _senders(args, outputs), items=items, margin_points=args.margin, max_cost_ratio=args.max_cost_ratio, sleep_s=args.sleep)
    if args.n:
        # A partial run (a smoke check) never replaces the full evaluation that `route approve` and the demo read.
        result["latest_key"] = f"{result['latest_key']}:partial"
    location = _store(args, outputs).save_evaluation(result)
    _print({k: result[k] for k in ("evaluation_id", "use_case", "status", "decision_rule", "arms", "comparisons", "admitted")})
    print(f"saved {location}")
    return 0


def _rules_client(args: argparse.Namespace, outputs: dict[str, Any]):
    from .routing.rules import GatewayRules

    return GatewayRules(_session(args).client("bedrock-agentcore-control"), outputs["gatewayId"])


def _live_rules(args: argparse.Namespace, outputs: dict[str, Any]) -> list[dict[str, Any]]:
    if args.mock:
        path = stack_mod.LOCAL_DIR / "routing" / "mock-gateway-rules.json"
        return json.loads(path.read_text()) if path.exists() else []
    return _rules_client(args, outputs).list()


def _apply(args: argparse.Namespace, outputs: dict[str, Any], the_plan) -> dict[str, int]:
    if args.mock:
        from .routing.rules import render

        rules = [dict(r, ruleId=f"mock-{i}", status="ACTIVE") for i, r in enumerate([render(a) for a in _store(args, outputs).approvals()])]
        path = stack_mod.LOCAL_DIR / "routing" / "mock-gateway-rules.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(rules, indent=2))
        return {"create": len(the_plan.create), "update": len(the_plan.update), "delete": len(the_plan.delete)}
    return _rules_client(args, outputs).apply(the_plan)


def cmd_route_plan(args: argparse.Namespace) -> int:
    from .routing.rules import plan

    outputs = {} if args.mock else _outputs(args)
    the_plan = plan(_live_rules(args, outputs), _store(args, outputs).approvals())
    _print(the_plan.to_dict())
    print(f"{the_plan.changes} change(s) needed")
    return 0


def cmd_route_approve(args: argparse.Namespace) -> int:
    from .routing.rules import approval_from_evaluation, plan

    outputs = {} if args.mock else _outputs(args)
    store = _store(args, outputs)
    evaluation = store.evaluation(args.use_case, args.evaluation_id)
    if evaluation is None:
        raise stack_mod.StackError(f"no evaluation for {args.use_case}; run `route evaluate` first")
    approval = approval_from_evaluation(evaluation, args.candidate, _arms(args, outputs), args.fallback, approved_by=os.environ.get("USER", "operator"))
    approvals = [a for a in store.approvals() if a["use_case"] != args.use_case] + [approval]
    the_plan = plan(_live_rules(args, outputs), approvals)
    comparison = evaluation["comparisons"][args.candidate]
    print(f"evaluation {evaluation['evaluation_id']}: {args.candidate} non-inferior={comparison['non_inferior']} (difference {comparison['difference_points']} points, 95% CI {comparison['difference_ci95']}), cost ratio {comparison['cost_ratio']}")
    _print({"approval": approval, "rule_diff": the_plan.to_dict()})
    if args.dry_run:
        print(f"dry run: {the_plan.changes} rule change(s) would be written; nothing was changed")
        return 0
    store.save_approvals(approvals)
    done = _apply(args, outputs, the_plan)
    print(f"approved; gateway rules written: {done}")
    return 0


def cmd_route_reset(args: argparse.Namespace) -> int:
    from .routing.rules import plan

    outputs = {} if args.mock else _outputs(args)
    store = _store(args, outputs)
    the_plan = plan(_live_rules(args, outputs), [])
    _print({"delete": the_plan.to_dict()["delete"], "approvals": store.approvals()})
    if not args.mock and not _confirm(args, f"Will delete {len(the_plan.delete)} owned gateway rule(s) and clear the approvals."):
        return 0
    store.save_approvals([])
    _apply(args, outputs, the_plan)
    print("routing reset: no owned rules, no approvals")
    return 0


# --------------------------------------------------------------------------- feed
def cmd_feed_run(args: argparse.Namespace) -> int:
    day = args.date or (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
    date.fromisoformat(day)
    outputs = _outputs(args)
    client = _session(args).client("lambda")
    response = client.invoke(FunctionName=outputs["feedFunctionName"], Payload=json.dumps({"date": day}).encode())
    payload = json.loads(response["Payload"].read() or b"{}")
    _print(payload)
    return 0 if "errorMessage" not in payload else 1


# --------------------------------------------------------------------------- traffic
def cmd_traffic_plan(args: argparse.Namespace) -> int:
    from .traffic import plan

    days = [args.day] if args.day else sorted(plan.SCHEDULE)
    _print([plan.summary(d, scale=args.scale) for d in days])
    return 0


def cmd_traffic_run(args: argparse.Namespace) -> int:
    from .traffic import plan, runner

    tasks = plan.day_plan(args.day, scale=args.scale, harness=args.harness)
    if args.limit:
        tasks = tasks[: args.limit]
    run_id = args.run_id or f"seed-day{args.day}"
    if args.mock:
        from .support.task import Environment, run_task

        env = Environment(mode="mock", run_id=run_id, print_emf=False)

        def invoke(request: dict[str, Any]) -> dict[str, Any]:
            return run_task(env, harness_name=request["harness"], tenant_id=request["tenant_id"], ticket_id=request["ticket_id"], customer_index=request["customer_index"], task_id=request["task_id"]).to_dict()

        concurrency = 1
    else:
        outputs = _outputs(args)
        if not outputs.get("runtimeArn"):
            raise stack_mod.StackError("the stack has no Runtime yet")
        estimate = {"v1-baseline": 0.055, "v2-cached": 0.02, "v3-routed": 0.012, "v2-regressed": 0.03}.get(tasks[0].harness if tasks else "", 0.05) * len(tasks)
        if not _confirm(args, f"Will send {len(tasks)} {tasks[0].harness if tasks else ''} tasks to {outputs['runtimeArn']} (about ${estimate:.2f} of model spend, measured per-task averages)."):
            return 0
        invoke = runner.runtime_invoker(outputs["runtimeArn"], _session(args), outputs.get("region", args.region))
        concurrency = args.concurrency

    def report(task, result, error) -> None:
        if error:
            print(f"  FAIL {task.sequence:03d} {task.tenant_id} {task.ticket_id}: {error}", flush=True)
        else:
            s = result["summary"]
            print(f"  {task.sequence:03d} {task.tenant_id:18s} {task.ticket_id:15s} {s['outcome']:16s} turns={s['turns']:<2} hit={s['cache_hit_ratio']:.2f} ${s['cost_usd']:.4f}", flush=True)

    _print(runner.run(tasks, invoke, run_id=run_id, concurrency=concurrency, on_result=report))
    return 0


# --------------------------------------------------------------------------- observability
def cmd_observability_enable(args: argparse.Namespace) -> int:
    """Turn on CloudWatch Transaction Search (account setting) so AgentCore Observability and Evaluations see spans."""
    session = _session(args)
    account = session.client("sts").get_caller_identity()["Account"]
    region = session.region_name or args.region
    xray = session.client("xray")
    current = xray.get_trace_segment_destination()
    print(f"trace segment destination: {current.get('Destination')} ({current.get('Status')})")
    if current.get("Destination") == "CloudWatchLogs":
        return 0
    policy = {
        "Version": "2012-10-17",
        "Statement": [{
            "Sid": "TransactionSearchXRayAccess", "Effect": "Allow", "Principal": {"Service": "xray.amazonaws.com"}, "Action": "logs:PutLogEvents",
            "Resource": [f"arn:aws:logs:{region}:{account}:log-group:aws/spans:*", f"arn:aws:logs:{region}:{account}:log-group:/aws/application-signals/data:*"],
            "Condition": {"ArnLike": {"aws:SourceArn": f"arn:aws:xray:{region}:{account}:*"}, "StringEquals": {"aws:SourceAccount": account}},
        }],
    }
    if not _confirm(args, f"Will turn on Transaction Search in {account} {region}: a CloudWatch Logs resource policy for X-Ray and trace segments to CloudWatch Logs (account-wide)."):
        return 0
    session.client("logs").put_resource_policy(policyName="TransactionSearchXRayAccess", policyDocument=json.dumps(policy))
    xray.update_trace_segment_destination(Destination="CloudWatchLogs")
    print("Transaction Search enabled (status turns ACTIVE within a few minutes)")
    return 0


# --------------------------------------------------------------------------- athena
def cmd_athena(args: argparse.Namespace) -> int:
    from . import athena

    outputs = _outputs(args)
    client = _session(args).client("athena")
    database = args.database or outputs.get("analyticsDatabase")
    workgroup = args.workgroup or outputs.get("athenaWorkgroup")
    if not database or not workgroup:
        raise stack_mod.StackError("the stack has no analyticsDatabase/athenaWorkgroup outputs yet; run `pulumi up` first")
    kw = {"workgroup": workgroup, "database": database}
    if args.sub == "install":
        for name in athena.STATEMENTS:
            sql = athena.render(name, database=database, data_bucket=outputs["dataBucketName"], profile_arns=outputs.get("profileArns") or {},
                                account=outputs["accountId"], region=outputs.get("region", args.region), log_prefix=outputs.get("invocationLogPrefix", "invocation-logs"))
            athena.run(client, sql, **kw)
            print(f"installed {name}")
        return 0
    rows = athena.run(client, f'SELECT * FROM "{database}"."v_m13_cost_per_resolved_task" ORDER BY day, harness_version', **kw)
    for row in rows:
        print(" | ".join(str(v) for v in row))
    return 0


# --------------------------------------------------------------------------- invocation logging
def cmd_logging(args: argparse.Namespace) -> int:
    from . import invocation_logging as il
    outputs = _outputs(args)
    session = _session(args)
    bedrock, s3 = session.client("bedrock"), session.client("s3")
    bucket, prefix = outputs["dataBucketName"], outputs.get("invocationLogPrefix", "invocation-logs")
    state = il.status(bedrock, bucket, prefix)
    if args.sub == "status":
        _print(state)
        return 0
    if args.sub == "enable":
        if state["enabled_here"]:
            print(f"invocation logging already goes to s3://{bucket}/{prefix}/")
            return 0
        what = (f"Will replace this account's Bedrock model invocation logging setting in {session.region_name} (one per account and Region)\n"
                f"  now:  {json.dumps(state['current'])}\n  with: metadata and token counts only (no prompt or completion text) to s3://{bucket}/{prefix}/\n"
                f"The current setting is saved to s3://{bucket}/{il.SNAPSHOT_KEY}; `logging disable` restores it.")
        if not _confirm(args, what):
            return 0
        _print(il.enable(bedrock, s3, bucket, prefix))
        return 0
    if not _confirm(args, "Will restore the saved Bedrock model invocation logging setting (or delete the setting if there was none)."):
        return 0
    _print(il.disable(bedrock, s3, bucket))
    return 0


# --------------------------------------------------------------------------- release gate (CloudWatch Omni experiments)
def cmd_gate(args: argparse.Namespace) -> int:
    from . import release_gate as rg
    from .traffic.runner import runtime_invoker, session_id
    outputs = _outputs(args)
    session = _session(args)
    omni = session.client("cloudwatchomni", region_name=outputs.get("region", args.region))
    harness = config.harness(args.harness)
    runtime_arn = outputs["runtimeArn"]
    if not _confirm(args, f"Will run {len(rg.CASES)} release-gate cases on {args.harness} ({harness['version']}) through the Runtime (about $0.10 to $0.50) and report them to the Omni experiment {rg.EXPERIMENT_NAME}."):
        return 0
    experiment_id = rg.find_or_create_experiment(
        omni, runtime_arn=runtime_arn, service_name=f"{outputs['runtimeName']}.DEFAULT", role_arn=outputs["experimentsRoleArn"],
        results_log_group=outputs["experimentsLogGroup"], trace_log_groups=[f"/aws/bedrock-agentcore/runtimes/{outputs['runtimeId']}-DEFAULT", "aws/spans"])
    invoke = runtime_invoker(runtime_arn, session, outputs.get("region", args.region))
    printer = (lambda r: print(f"  {r.case_id:26} {(r.record or {}).get('outcome', 'error'):16} {' '.join(f'{e['evaluatorId']}={e['score']}' for e in r.scores())}{'  ' + r.error if r.error else ''}", flush=True))
    out = rg.run_gate(omni, invoke, session_id, experiment_id=experiment_id, endpoint_arn=f"{runtime_arn}/runtime-endpoint/DEFAULT", harness=args.harness, harness_version=harness["version"], on_case=printer)
    run = out["run"]
    verdict = str(run.get("verdict") or "NONE").upper()
    _print({"experiment": rg.EXPERIMENT_NAME, "experiment_id": out["experiment_id"], "run_id": out["run_id"], "harness": args.harness, "verdict": verdict,
            "reason": run.get("verdictReason") or run.get("reason"), "compared_with_last_passing_run": out["with_control"]})
    return 0 if verdict == "PASSED" else 1


# --------------------------------------------------------------------------- AI cost governance
def cmd_governance(args: argparse.Namespace) -> int:
    from . import governance as gv
    outputs = _outputs(args)
    session = _session(args)
    client = session.client("budgets", region_name="us-east-1")
    account, prefix = outputs["accountId"], outputs["resourcePrefix"]
    if args.sub == "status":
        _print({"ai_cost_budgets": gv.status(client, account, prefix)})
        return 0
    if args.sub == "disable":
        if not _confirm(args, f"Will delete the AI cost budgets named {prefix}-ai-* in {account}."):
            return 0
        _print({"deleted": gv.disable(client, account, prefix)})
        return 0
    wanted = gv.budgets(prefix, account, outputs["runtimeRoleArn"], daily_usd=args.daily_usd, agent_daily_usd=args.agent_daily_usd)
    notes = gv.notifications(outputs.get("finopsTopicArn") or None, args.email)
    plan = [f"{b['BudgetName']}: ${b['BudgetLimit']['Amount']} a day, token-priced Bedrock inference" + (" signed by the Runtime role" if "agent" in b["BudgetName"] else " in the account") for b in wanted]
    if not _confirm(args, "Will create or update these AI cost budgets (alerts at 50, 80 and 100 percent; no blocking in a standalone account):\n  " + "\n  ".join(plan)):
        return 0
    _print(gv.enable(client, account, wanted, notes))
    return 0


# --------------------------------------------------------------------------- budgets
def cmd_budgets_suggest(args: argparse.Namespace) -> int:
    from .finout.feed import read_records
    from .routing.stats import percentile

    outputs = _outputs(args)
    s3 = _session(args).client("s3")
    today = datetime.now(timezone.utc).date()
    records = []
    for back in range(args.days):
        records += read_records(s3, outputs["dataBucketName"], (today - timedelta(days=back)).isoformat())
    by_class: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    for r in records:
        if not r.get("resolved"):
            continue
        s = r["summary"]
        by_class[r["task_class"]]["turns"].append(s["turns"])
        by_class[r["task_class"]]["in"].append(s["input_tokens"] + s["cache_read_tokens"] + s["cache_write_tokens"])
        by_class[r["task_class"]]["out"].append(s["output_tokens"])
        by_class[r["task_class"]]["sec"].append(s["task_seconds"])
    suggestion = {}
    for cls, v in by_class.items():
        suggestion[cls] = {
            "resolved_tasks": len(v["turns"]),
            "max_turns": int(percentile(v["turns"], 0.99) * 1.5) + 1,
            "max_input_tokens": int(percentile(v["in"], 0.99) * 1.5),
            "max_output_tokens": int(percentile(v["out"], 0.99) * 1.5),
            "max_seconds": int(percentile(v["sec"], 0.99) * 1.5) + 5,
        }
    _print({"days": args.days, "records": len(records), "suggested_limits": suggestion, "current": config.budgets()["limits"]})
    return 0


# --------------------------------------------------------------------------- demo / teardown
def cmd_demo_reset(args: argparse.Namespace) -> int:
    args.yes = True if args.mock else args.yes
    code = cmd_route_reset(args)
    _warn_routed_seeding(args)
    return code


def _warn_routed_seeding(args: argparse.Namespace) -> None:
    """Scheduled v3 seeding days route through the gateway rules that a reset removes."""
    if args.mock:
        return
    from .traffic.plan import SCHEDULE

    now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")
    pending = sorted(int(day) for day, when in (_outputs(args).get("seedSchedule") or {}).items() if when > now and SCHEDULE.get(int(day), "").startswith("v3"))
    if pending:
        print(f"note: seeding days {', '.join(map(str, pending))} run on v3-routed and need the routes. After the session, run "
              f"`python -m module13 route approve --use-case triage --stack {args.stack}` and `--use-case howto`.")


# --------------------------------------------------------------------------- tuned (fine-tuned triage model on Bedrock Custom Model Import)
def cmd_tuned(args: argparse.Namespace) -> int:
    from .finetune import bedrock_import as bi
    from .support import pricing

    outputs = _outputs(args)
    session = _session(args)
    bedrock = session.client("bedrock")
    prefix = outputs.get("resourcePrefix", "m13-demo")
    entry = config.prices()["models"]["bedrock-import/m13-triage-qwen3-4b"]
    if args.sub == "data":
        from .finetune import data as ft_data

        bucket = outputs.get("modelsBucketName")
        if not bucket:
            raise stack_mod.StackError("the stack has no models bucket: set modalWorkspaceId and run `pulumi up`")
        count = len(ft_data.requests())
        if not _confirm(args, f"Will make {count} Claude Haiku calls on Bedrock to write synthetic tickets (measured: about $0.08 a generation) and upload train, validation and golden JSONL to s3://{bucket}/finetune/data/{args.data_version}/."):
            return 0
        examples, usage = ft_data.build(ft_data.converse_generator(session), on_batch=lambda req, kept: print(f"  {req['task_class']:<17} {req['priority']:<7} batch {req['batch']}: kept {kept}", flush=True))
        train, validation = ft_data.split(examples)
        s3 = session.client("s3")
        golden = "".join(json.dumps(g) + "\n" for g in config.golden("triage")).encode()
        for name, body in (("train", ft_data.to_jsonl(train)), ("validation", ft_data.to_jsonl(validation)), ("golden", golden)):
            s3.put_object(Bucket=bucket, Key=f"finetune/data/{args.data_version}/{name}.jsonl", Body=body, ContentType="application/x-ndjson")
        _print({"train": len(train), "validation": len(validation), "golden": len(config.golden("triage")), "usage": usage})
        return 0
    if args.sub == "train":
        if not (outputs.get("modalTrainerRoleArn") and outputs.get("modelsBucketName")):
            raise stack_mod.StackError("set modalWorkspaceId on the stack and run `pulumi up` (creates the models bucket and the Modal trainer role)")
        command = ["modal", "run", str(stack_mod.MODULE_DIR / "finetune" / "train_modal.py"), "--role-arn", outputs["modalTrainerRoleArn"], "--bucket", outputs["modelsBucketName"], "--data-version", args.data_version, "--model-version", args.model_version, "--epochs", str(args.epochs)]
        if not _confirm(args, f"Will run the fine-tune on Modal (one L4, measured about 15 minutes and $0.20 of GPU time; billed to your Modal workspace) and write the weights to models/triage-qwen3-4b/{args.model_version}/."):
            return 0
        return subprocess.run(command, check=False).returncode  # nosec B603 - fixed argv from stack outputs
    found = bi.find(bedrock, prefix, args.model_version)
    if args.sub == "status":
        report = None
        try:
            body = session.client("s3").get_object(Bucket=outputs["modelsBucketName"], Key=f"{bi.SOURCE_PREFIX}/{args.model_version}/m13_report.json")["Body"].read()
            report = json.loads(body)
        except Exception:  # noqa: BLE001 - the report is optional
            pass
        _print({
            "imported_model": found and {k: found.get(k) for k in ("modelArn", "modelName", "modelArchitecture", "customModelUnits", "creationTime")},
            "configured_on_stack": outputs.get("tunedModelArn") or None,
            "price": {"usd_per_minute_while_active": entry["usd_per_cmu_minute"] * (found or {}).get("customModelUnits", {}).get("customModelUnitsPerModelCopy", entry["cmu_per_copy"]), "billing": "active 5-minute windows from the first call; scales to zero after 5 idle minutes", "storage_usd_per_month": entry["storage_usd_per_cmu_month"]},
            "training_report": report and {k: report.get(k) for k in ("base_model", "gpu", "train_examples", "epochs", "base_golden", "golden", "validation", "wall_seconds", "estimated_gpu_usd")},
        })
        return 0
    if args.sub == "import":
        if found:
            print(f"already imported: {found['modelArn']}")
            arn = found["modelArn"]
        else:
            if not _confirm(args, f"Will copy s3://{outputs['modelsBucketName']}/{bi.SOURCE_PREFIX}/{args.model_version}/ to {bi.bedrock_prefix(args.model_version)}/ (server-side) and run a Bedrock model import job (free; about 15 minutes; storage ${entry['storage_usd_per_cmu_month']} per CMU-month while the model exists)."):
                return 0
            if not outputs.get("bedrockImportRoleArn"):
                raise stack_mod.StackError("set enableBedrockImport=true on the stack and run `pulumi up` first")
            print(f"copied: {', '.join(bi.prepare(session.client('s3'), outputs['modelsBucketName'], args.model_version))}")
            job = bi.start(bedrock, bucket=outputs["modelsBucketName"], version=args.model_version, role_arn=outputs["bedrockImportRoleArn"], prefix=prefix, tags={"Workload": outputs.get("workloadTag", prefix)})
            print(f"started {job}; waiting")
            done = bi.wait(bedrock, job)
            if done["status"] != "Completed":
                raise stack_mod.StackError(f"import {job} ended {done['status']}: {done.get('failureMessage')}")
            arn = done["importedModelArn"]
        print(f"tunedModelArn = {arn}")
        if args.stack and args.set_config:
            stack_mod.set_config(args.stack, "tunedModelArn", arn, args.profile)
            print(f"set tunedModelArn on stack {args.stack}; now run `pulumi -C module13/infrastructure/pulumi up --stack {args.stack}`")
        return 0
    if found is None:
        raise stack_mod.StackError(f"no imported model {bi.model_name(prefix, args.model_version)}; run `python -m module13 tuned import`")
    if args.sub == "warm":
        if not _confirm(args, f"Will send one triage request to {found['modelName']}, which starts an active billing window (about ${5 * entry['usd_per_cmu_minute']:.2f} for 5 minutes on 1 CMU) and may wait up to 2 minutes for a cold start."):
            return 0
        response, seconds = bi.invoke(session.client("bedrock-runtime"), found["modelArn"], config.prompt("triage.md"), "I was charged twice for my December invoice.", 64, retries=12)
        _print({"seconds": round(seconds, 1), "answer": bi.message_text(response), "usage": response.get("usage")})
        return 0
    if args.sub == "delete":
        if not _confirm(args, f"Will delete the imported model {found['modelArn']} (the weights in S3 stay)."):
            return 0
        bedrock.delete_imported_model(modelIdentifier=found["modelArn"])
        print(f"deleted {found['modelArn']}")
        if args.stack and outputs.get("tunedModelArn") == found["modelArn"]:
            stack_mod.set_config(args.stack, "tunedModelArn", "", args.profile)
            print("cleared tunedModelArn; run `pulumi up` so the Runtime stops using it (v3-tuned then falls back to the v3 route)")
        return 0
    if args.sub == "breakeven":
        rows = []
        for model in ("us.anthropic.claude-sonnet-5-5", "us.anthropic.claude-haiku-5-5", "openai/gpt-oss-120b"):
            other = pricing.price_entry(model)
            per = (args.input_tokens * other["input"] + args.output_tokens * other["output"]) / 1e6
            rows.append({"model": model, "per_triage_usd": round(per, 8), "tuned_cheaper_above_requests_per_second": round(pricing.break_even_requests_per_second(entry, per), 2)})
        _print({"tuned_per_triage_usd_by_volume": {f"{rps}/s": round(pricing.time_billed_per_request(entry, rps), 8) for rps in (1, 10, 50, 80)}, "compared_with": rows, "assumes": f"{args.input_tokens} input and {args.output_tokens} output tokens a triage (measured), one copy, 1 CMU"})
        return 0
    return 2


def cmd_teardown(args: argparse.Namespace) -> int:
    from .routing.rules import plan

    outputs = _outputs(args)
    steps = [
        f"delete every gateway rule owned by Module 13 on {outputs.get('gatewayId')} (rules are not in Pulumi state)",
        "restore the account's Bedrock invocation logging setting saved by `logging enable` (or delete it if there was none), if it points at this stack",
        "delete the AI cost budgets created by `governance enable`, and the CloudWatch Omni release-gate experiment with its runs",
        f"pulumi destroy --stack {args.stack} (Runtime, Gateway, targets, profiles, feed, dashboard, image repository)",
        "the data bucket is kept unless forceDestroyData=true or --purge-data (it holds task records and Finout files)",
        "delete the imported triage model (Bedrock Custom Model Import is not in Pulumi state); the weights go with the models bucket",
        "outside AWS: revoke the Baseten API key, stop or delete the Modal app, and (if connected) delete the Finout sources",
    ]
    _print({"teardown_plan": steps})
    if args.dry_run or not _confirm(args, "Will run the steps above."):
        return 0
    rules = _rules_client(args, outputs)
    the_plan = plan(rules.list(), [])
    print(f"deleting {len(the_plan.delete)} owned rule(s)")
    rules.apply(the_plan)
    from . import governance as gv
    from . import invocation_logging as il
    session = _session(args)
    prefix = outputs.get("resourcePrefix") or f"m13-{args.stack.removeprefix('module13-')}"
    print(f"deleting AI cost budgets: {gv.disable(session.client('budgets', region_name='us-east-1'), outputs['accountId'], prefix)}")
    from . import release_gate as rg
    omni = session.client("cloudwatchomni", region_name=outputs.get("region", args.region))
    for item in omni.list_experiments().get("items", []):
        if item.get("name") == rg.EXPERIMENT_NAME:
            omni.delete_experiment(experimentId=item["experimentId"])
            print(f"deleted experiment {rg.EXPERIMENT_NAME} ({item['experimentId']})")
    bedrock, s3_client = session.client("bedrock"), session.client("s3")
    from .finetune import bedrock_import as bi
    for model in bedrock.list_imported_models(nameContains=f"{prefix}-triage-").get("modelSummaries", []):
        bedrock.delete_imported_model(modelIdentifier=model["modelArn"])
        print(f"deleted imported model {model['modelName']}")
    if il.status(bedrock, outputs["dataBucketName"], outputs.get("invocationLogPrefix", "invocation-logs"))["enabled_here"]:
        print(f"restoring invocation logging: {il.disable(bedrock, s3_client, outputs['dataBucketName'])}")
    if args.purge_data:
        s3 = _session(args).resource("s3")
        s3.Bucket(outputs["dataBucketName"]).object_versions.delete()
        stack_mod.set_config(args.stack, "forceDestroyData", "true", args.profile)
    env = os.environ.copy()
    if args.profile:
        env["AWS_PROFILE"] = args.profile
    if args.purge_data:
        subprocess.run(["pulumi", "-C", str(stack_mod.PULUMI_DIR), "up", "--yes", "--stack", args.stack, "--skip-preview"], check=True, env=env)  # nosec B603 B607
    subprocess.run(["pulumi", "-C", str(stack_mod.PULUMI_DIR), "destroy", "--yes", "--stack", args.stack], check=True, env=env)  # nosec B603 B607
    return 0


# --------------------------------------------------------------------------- parser
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m module13", description=__doc__.split("\n\n")[0])
    parser.add_argument("--profile", default=os.environ.get("AWS_PROFILE"))
    parser.add_argument("--region", default=os.environ.get("AWS_REGION", "us-east-1"))
    parser.add_argument("--debug", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p: argparse.ArgumentParser, *, mock: bool = True, yes: bool = False) -> None:
        p.add_argument("--stack")
        p.add_argument("--outputs")
        if mock:
            p.add_argument("--mock", action="store_true", help="offline stand-ins; no account needed")
        if yes:
            p.add_argument("--yes", action="store_true")

    task = sub.add_parser("task").add_subparsers(dest="sub", required=True)
    run = task.add_parser("run")
    common(run)
    run.add_argument("--harness", default="v2-cached", choices=config.harness_names())
    run.add_argument("--tenant", default="northwind-health")
    run.add_argument("--ticket", default="T-BILL-DUP")
    run.add_argument("--customer", type=int, default=0)
    run.add_argument("--target", choices=("local", "runtime"), default="local")
    run.add_argument("--stand-in", action="store_true", help="Runtime target: use the deterministic stand-in model")
    run.add_argument("--max-turns", type=int)
    run.add_argument("--run-id", default="cli")
    run.add_argument("--summary", action="store_true")
    run.set_defaults(func=cmd_task_run)

    image = sub.add_parser("image").add_subparsers(dest="sub", required=True)
    build = image.add_parser("build")
    common(build, mock=False, yes=True)
    build.add_argument("--set-config", action="store_true", help="write imageDigest into the stack config")
    build.set_defaults(func=cmd_image_build)

    route = sub.add_parser("route").add_subparsers(dest="sub", required=True)
    ev = route.add_parser("evaluate")
    common(ev, yes=True)
    ev.add_argument("--use-case", choices=("triage", "howto"), required=True)
    ev.add_argument("--candidate", action="append", choices=("baseten", "haiku", "decision", "tuned"), default=None, help="decision: Baseten's decision model (System One API, triage only); tuned: the Modal-trained triage model on Bedrock Custom Model Import (triage only)")
    ev.add_argument("--baseten-model")
    ev.add_argument("--n", type=int)
    ev.add_argument("--sleep", type=float, default=0.0, help="seconds between requests (Baseten unverified accounts allow 15 a minute)")
    ev.add_argument("--margin", type=float, default=5.0)
    ev.add_argument("--max-cost-ratio", type=float, default=0.5)
    ev.set_defaults(func=cmd_route_evaluate)
    pl = route.add_parser("plan")
    common(pl)
    pl.set_defaults(func=cmd_route_plan)
    ap = route.add_parser("approve")
    common(ap)
    ap.add_argument("--use-case", choices=("triage", "howto"), required=True)
    ap.add_argument("--candidate", default="baseten", choices=("baseten", "haiku"))
    ap.add_argument("--fallback", choices=("incumbent", "haiku"))
    ap.add_argument("--evaluation-id")
    ap.add_argument("--baseten-model")
    ap.add_argument("--dry-run", action="store_true")
    ap.set_defaults(func=cmd_route_approve)
    rs = route.add_parser("reset")
    common(rs, yes=True)
    rs.set_defaults(func=cmd_route_reset)

    feed = sub.add_parser("feed").add_subparsers(dest="sub", required=True)
    fr = feed.add_parser("run")
    common(fr, mock=False)
    fr.add_argument("--date")
    fr.set_defaults(func=cmd_feed_run)

    traffic = sub.add_parser("traffic").add_subparsers(dest="sub", required=True)
    tp = traffic.add_parser("plan")
    tp.add_argument("--day", type=int)
    tp.add_argument("--scale", type=float, default=1.0)
    tp.set_defaults(func=cmd_traffic_plan)
    tr = traffic.add_parser("run")
    common(tr, yes=True)
    tr.add_argument("--day", type=int, required=True)
    tr.add_argument("--scale", type=float, default=1.0)
    tr.add_argument("--harness", choices=config.harness_names())
    tr.add_argument("--limit", type=int)
    tr.add_argument("--concurrency", type=int, default=4)
    tr.add_argument("--run-id")
    tr.set_defaults(func=cmd_traffic_run)

    obs = sub.add_parser("observability").add_subparsers(dest="sub", required=True)
    oe = obs.add_parser("enable")
    oe.add_argument("--yes", action="store_true")
    oe.set_defaults(func=cmd_observability_enable)

    log_cmd = sub.add_parser("logging", help="point Bedrock invocation logging at the stack's data bucket, and restore it").add_subparsers(dest="sub", required=True)
    for name in ("enable", "disable", "status"):
        p = log_cmd.add_parser(name)
        common(p, mock=False)
        p.add_argument("--yes", action="store_true")
        p.set_defaults(func=cmd_logging)
    gate = sub.add_parser("gate", help="CloudWatch Omni experiment release gate for a harness version (exit 0 only when it passes)")
    common(gate, mock=False)
    gate.add_argument("--harness", required=True)
    gate.add_argument("--yes", action="store_true")
    gate.set_defaults(func=cmd_gate)
    gov = sub.add_parser("governance", help="AI cost budgets for the account and for the agent's IAM role").add_subparsers(dest="sub", required=True)
    for name in ("enable", "status", "disable"):
        p = gov.add_parser(name)
        common(p, mock=False)
        p.add_argument("--yes", action="store_true")
        p.add_argument("--daily-usd", type=float, default=10.0)
        p.add_argument("--agent-daily-usd", type=float, default=8.0)
        p.add_argument("--email", help="also email alerts here (the address must be verified once)")
        p.set_defaults(func=cmd_governance)
    athena_cmd = sub.add_parser("athena", help="cost per resolved task from invocation logs (after `logging enable`)").add_subparsers(dest="sub", required=True)
    for name in ("install", "query"):
        p = athena_cmd.add_parser(name)
        common(p, mock=False)
        p.add_argument("--database", default=None, help="defaults to the stack's analyticsDatabase output")
        p.add_argument("--workgroup", default=None, help="defaults to the stack's athenaWorkgroup output")
        p.set_defaults(func=cmd_athena)

    budgets = sub.add_parser("budgets").add_subparsers(dest="sub", required=True)
    bs = budgets.add_parser("suggest")
    common(bs, mock=False)
    bs.add_argument("--days", type=int, default=7)
    bs.set_defaults(func=cmd_budgets_suggest)

    demo = sub.add_parser("demo").add_subparsers(dest="sub", required=True)
    dr = demo.add_parser("reset")
    common(dr, yes=True)
    dr.set_defaults(func=cmd_demo_reset)

    tuned = sub.add_parser("tuned", help="the Modal-trained triage model on Bedrock Custom Model Import").add_subparsers(dest="sub", required=True)
    for name, text in (("data", "write synthetic training tickets with Claude Haiku and upload them"), ("train", "run the LoRA fine-tune on Modal (modal run)"), ("status", "imported model, price and the training report"), ("import", "copy the weights and run the import job"), ("warm", "one call, so the next one skips the cold start"), ("delete", "delete the imported model"), ("breakeven", "steady volume above which the tuned model is cheaper per triage")):
        p = tuned.add_parser(name, help=text)
        common(p, mock=False, yes=name in ("data", "train", "import", "warm", "delete"))
        p.add_argument("--model-version", default="v1")
        if name in ("data", "train"):
            p.add_argument("--data-version", default="v1")
        if name == "train":
            p.add_argument("--epochs", type=float, default=2.0)
        if name == "import":
            p.add_argument("--set-config", action="store_true", help="set tunedModelArn on the stack")
        if name == "breakeven":
            p.add_argument("--input-tokens", type=int, default=242)
            p.add_argument("--output-tokens", type=int, default=15)
        p.set_defaults(func=cmd_tuned)

    td = sub.add_parser("teardown")
    common(td, mock=False, yes=True)
    td.add_argument("--dry-run", action="store_true")
    td.add_argument("--purge-data", action="store_true")
    td.set_defaults(func=cmd_teardown)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "candidate", "x") is None:
        args.candidate = ["baseten"]
    try:
        return int(args.func(args) or 0)
    except stack_mod.StackError as error:
        print(f"module13: {error}", file=sys.stderr)
        return 2
    except Exception as error:  # noqa: BLE001
        if args.debug:
            raise
        print(f"module13: {type(error).__name__}: {error}", file=sys.stderr)
        return 1
