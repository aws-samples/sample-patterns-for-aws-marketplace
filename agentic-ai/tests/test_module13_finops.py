# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Module 13 Finout feed, traffic plan, EMF records, IAM documents and dashboard (offline)."""
from __future__ import annotations

import csv
import io
import json

from module13.finout import feed
from module13.infrastructure.pulumi import policies
from module13.infrastructure.pulumi.dashboard import dashboard_body
from module13.support.task import Environment, run_task
from module13.support.unit_metrics import DIMENSIONS, CloudWatchEmfWriter, emf_record
from module13.traffic import plan


def _records(n=3, mode="live"):
    env = Environment(mode="mock", print_emf=False, run_id="seed-day1")
    out = []
    for i, ticket in enumerate(["T-BILL-DUP", "T-HOWTO-API", "T-BILL-RUNAWAY"][:n]):
        record = run_task(env, harness_name="v2-regressed" if ticket == "T-BILL-RUNAWAY" else "v3-routed", tenant_id="juniper-retail", ticket_id=ticket, customer_index=i).to_dict()
        record["mode"] = mode
        out.append(record)
    return out


def _rows(body: bytes):
    return list(csv.DictReader(io.StringIO(body.decode())))


def test_telemetry_files_follow_finouts_format():
    files = feed.aggregate(_records(), "2026-11-20")
    assert set(files) == {f"finout/telemetry/{name}/2026-11-20.csv" for name in ("resolved_tasks", "tasks", "model_cost_share")}
    for key, body in files.items():
        header = body.decode().splitlines()[0]
        columns = [c.strip('"') for c in header.split(",")]
        assert columns[0] == "date" and all(" " not in c for c in columns)
        assert len(columns) - 2 <= 10, "at most ten metadata columns"
        for row in _rows(body):
            assert row["date"] == "2026-11-20" and float(row[columns[-1]]) > 0
    resolved = _rows(files["finout/telemetry/resolved_tasks/2026-11-20.csv"])
    assert sum(int(r["resolved_tasks"]) for r in resolved) == 2, "the budget-stopped task is not resolved"
    providers = {r["provider"] for r in _rows(files["finout/telemetry/model_cost_share/2026-11-20.csv"])}
    assert providers == {"bedrock", "baseten"}


def test_only_seed_and_demo_runs_reach_finout():
    records = _records()
    for r in records:
        r["run_id"] = "cli"
    assert all(len(_rows(body)) == 0 for body in feed.aggregate(records, "2026-11-20").values())
    assert any(len(_rows(body)) for body in feed.aggregate(records, "2026-11-20", ()).values())


def test_mock_records_never_reach_finout():
    files = feed.aggregate(_records(mode="mock"), "2026-11-20")
    assert all(len(_rows(body)) == 0 for body in files.values())


def test_baseten_cost_export_pages_and_dedicated():
    pages = [
        {"items": [{"date": "2026-11-20", "results": [{"model": "openai/gpt-oss-120b", "api_key_prefixes": ["abc"], "subtotal": "0.0123"}, {"model": "x", "subtotal": "0"}]}], "pagination": {"has_more": True, "cursor": "c1"}},
        {"items": [{"date": "2026-11-20", "results": [{"model": "zai-org/GLM-5.3-Flash", "api_key_prefixes": None, "subtotal": "0.5"}]}], "pagination": {"has_more": False}},
    ]
    calls = []

    def get(path, params):
        calls.append((path, params))
        if path == "/v1/billing/usage_summary":
            return {"dedicated_usage": {"subtotal": 2, "credits_used": 0, "total": 2, "minutes": 60, "breakdown": [{"billable_resource": {"id": "d1", "kind": "MODEL_DEPLOYMENT", "is_deleted": False, "model_name": "qwen3-4b-triage", "environment_name": "production"}, "subtotal": 2, "daily": [{"date": "2026-11-20", "subtotal": "1.25"}]}]}}
        return pages.pop(0)

    body = feed.baseten_costs("2026-11-20", "key", include_dedicated=True, get=get)
    rows = _rows(body)
    assert [r["Model"] for r in rows] == ["openai/gpt-oss-120b", "zai-org/GLM-5.3-Flash", "qwen3-4b-triage"]
    assert rows[1]["ApiKeyPrefix"] == "unattributed" and rows[2]["Cost"] == "1.25000000"
    assert list(rows[0]) == ["UsageDate", "Cost", "Vendor", "Service", "Model", "ApiKeyPrefix"]
    assert calls[1][1] == [("cursor", "c1")]
    assert ("end_date", "2026-11-21") in calls[0][1]


def test_plan_is_deterministic_and_has_one_surge():
    assert [t.to_dict() for t in plan.day_plan(4)] == [t.to_dict() for t in plan.day_plan(4)]
    day4 = plan.summary(4)
    day3 = plan.summary(3)
    assert day4["by_tenant"]["juniper-retail"] == 3 * day3["by_tenant"]["juniper-retail"]
    assert day4["by_ticket"].get("T-BILL-RUNAWAY") and not day3["by_ticket"].get("T-BILL-RUNAWAY")
    assert {t.harness for t in plan.day_plan(5)} == {"v3-routed"}
    ids = [t.task_id for d in plan.SCHEDULE for t in plan.day_plan(d)]
    assert len(ids) == len(set(ids))


def test_recording_arc_repeats_the_story_with_its_own_surge():
    assert [plan.SCHEDULE[d] for d in range(7, 16)] == ["v1-baseline"] * 2 + ["v2-cached"] * 2 + ["v3-routed"] * 5
    assert plan.summary(10)["by_tenant"]["juniper-retail"] == 3 * plan.summary(9)["by_tenant"]["juniper-retail"]
    assert not plan.summary(11)["by_ticket"].get("T-BILL-RUNAWAY")


def test_emf_record_keeps_tenant_out_of_dimensions():
    record = run_task(Environment(mode="mock", print_emf=False), harness_name="v2-cached", tenant_id="orbit-labs", ticket_id="T-ACCT-PLAN")
    doc = emf_record(record)
    dims = {d for group in doc["_aws"]["CloudWatchMetrics"][0]["Dimensions"] for d in group}
    assert "TenantId" not in dims and doc["TenantId"] == "orbit-labs"
    assert dims == {d for group in DIMENSIONS for d in group}
    for metric in doc["_aws"]["CloudWatchMetrics"][0]["Metrics"]:
        assert isinstance(doc[metric["Name"]], (int, float))


def test_emf_writer_adds_the_emf_header():
    registered = {}

    class Events:
        def register(self, name, handler):
            registered[name] = handler

    class Logs:
        meta = type("M", (), {"events": Events()})()
        exceptions = type("E", (), {"ResourceAlreadyExistsException": KeyError})
        put = []

        def create_log_stream(self, **kw):
            pass

        def put_log_events(self, **kw):
            self.put.append(kw)

    logs = Logs()
    writer = CloudWatchEmfWriter(logs, "/aws/module13/test/unit-economics", "s1")
    request = type("R", (), {"headers": {}})()
    registered["before-sign.cloudwatch-logs.PutLogEvents"](request)
    assert request.headers["x-amzn-logs-format"] == "json/emf"
    writer.write({"_aws": {"Timestamp": 1}, "x": 1})
    assert json.loads(logs.put[0]["logEvents"][0]["message"])["x"] == 1


def _resources(doc):
    out = []
    for s in doc["Statement"]:
        r = s["Resource"]
        out += r if isinstance(r, list) else [r]
    return out


def test_runtime_policy_is_scoped():
    doc = policies.runtime_policy(partition="aws", region="us-east-1", account_id="111122223333", profile_arns=["arn:aws:bedrock:us-east-1:111122223333:application-inference-profile/p1"], base_models=["us.anthropic.claude-sonnet-5-5"], gateway_arn="arn:aws:bedrock-agentcore:us-east-1:111122223333:gateway/g", data_bucket_arn="arn:aws:s3:::b", unit_log_group_arn="arn:aws:logs:us-east-1:111122223333:log-group:/x", runtime_name="m13_demo_support", baseten_secret_arn=None)
    stars = [s for s in doc["Statement"] if s["Resource"] == "*"]
    # Actions that take no resource: ECR auth, X-Ray ingestion, and PutMetricData (pinned to its namespace).
    assert sorted(s["Sid"] for s in stars) == ["EcrAuth", "ObservabilityMetrics", "ObservabilityTraces"]
    assert next(s for s in stars if s["Sid"] == "ObservabilityMetrics")["Condition"]["StringEquals"]["cloudwatch:namespace"] == "bedrock-agentcore"
    assert not any("secretsmanager" in str(s["Action"]) for s in doc["Statement"])
    assert "arn:aws:s3:::b/tasks/*" in _resources(doc)


def test_gateway_policy_adds_api_key_access_only_with_a_provider():
    plain = policies.gateway_policy(partition="aws", region="us-east-1", account_id="1", base_models=["us.anthropic.claude-haiku-5-5"], api_key_provider_arn=None, api_key_secret_arns=[])
    assert [s["Sid"] for s in plain["Statement"]] == ["BedrockTargetInvokeProfiles", "BedrockTargetInvokeModelsViaProfiles"]
    models = plain["Statement"][1]
    assert all(":foundation-model/" in r for r in models["Resource"])
    assert models["Condition"]["StringLike"]["bedrock:InferenceProfileArn"] == plain["Statement"][0]["Resource"], "foundation models only through the profiles"
    keyed = policies.gateway_policy(partition="aws", region="us-east-1", account_id="1", base_models=[], api_key_provider_arn="arn:p", api_key_secret_arns=["arn:s"])
    assert {s["Sid"] for s in keyed["Statement"]} >= {"WorkloadToken", "BasetenApiKey", "BasetenApiKeySecret"}
    assert all(s.get("Resource") for s in keyed["Statement"]), "no statement with an empty resource list"


def test_finout_access_is_read_only_and_prefix_scoped():
    doc = policies.finout_read_policy("arn:aws:s3:::bucket")
    actions = {a for s in doc["Statement"] for a in (s["Action"] if isinstance(s["Action"], list) else [s["Action"]])}
    assert not any(a.startswith("s3:Put") or a.startswith("s3:Delete") or a == "s3:*" for a in actions)
    assert "arn:aws:s3:::bucket/finout/*" in _resources(doc) and "arn:aws:s3:::bucket/*" not in _resources(doc)
    with_cur = policies.finout_read_policy("arn:aws:s3:::bucket", cur_bucket_arn="arn:aws:s3:::cur")
    assert "arn:aws:s3:::cur/cur2/*" in _resources(with_cur) and "arn:aws:s3:::cur/*" not in _resources(with_cur)
    trust = policies.finout_trust("arn:aws:iam::999999999999:root", "ext-123")
    assert trust["Statement"][0]["Condition"]["StringEquals"]["sts:ExternalId"] == "ext-123"


def test_dashboard_divides_cost_by_resolved():
    body = dashboard_body(region="us-east-1", namespace="Agentic/UnitEconomics", log_group="/aws/module13/x/unit-economics")
    text = json.dumps(body)
    assert "cost / resolved" in text and "TenantId" in text
    json.loads(text)


def test_athena_view_maps_profile_arns_and_prices_from_prices_json():
    from module13 import athena

    sql = athena.render("v_m13_cost_per_resolved_task.sql", database="db", data_bucket="b", profile_arns=["arn:aws:bedrock:us-east-1:1:application-inference-profile/p2", "arn:aws:bedrock:us-east-1:1:application-inference-profile/p1"])
    assert "('arn:aws:bedrock:us-east-1:1:application-inference-profile/p1', 'us.anthropic.claude-sonnet-5-5'), ('arn:aws:bedrock:us-east-1:1:application-inference-profile/p2'" in sql
    assert "('us.anthropic.claude-sonnet-5-5', 2.2, 11.0, 0.11, 2.75)" in sql and "gpt-oss" not in sql
    assert "{{" not in sql and "--" not in sql.split("AS", 1)[0]
    table = athena.render("m13_task_records.sql", database="db", data_bucket="bucket-x", profile_arns=[])
    assert "s3://bucket-x/tasks/" in table and "{{" not in table
    logs = athena.render("invocation_logs.sql", database="db", data_bucket="bucket-x", profile_arns=[], account="111122223333", region="us-east-1")
    assert "s3://bucket-x/invocation-logs/AWSLogs/111122223333/BedrockModelInvocationLogs/${log_region}/${datehour}/" in logs and "{{" not in logs


def test_logging_enable_snapshots_once_and_disable_restores():
    from module13 import invocation_logging as il

    class S3:
        class exceptions:
            class NoSuchKey(Exception):
                pass

        def __init__(self):
            self.objects = {}

        def get_object(self, Bucket, Key):
            if Key not in self.objects:
                raise self.exceptions.NoSuchKey()
            return {"Body": io.BytesIO(self.objects[Key])}

        def put_object(self, Bucket, Key, Body, ContentType):
            self.objects[Key] = Body

        def delete_object(self, Bucket, Key):
            self.objects.pop(Key, None)

    class Bedrock:
        def __init__(self, config):
            self.config, self.deleted = config, False

        def get_model_invocation_logging_configuration(self):
            return {"loggingConfig": self.config} if self.config else {}

        def put_model_invocation_logging_configuration(self, loggingConfig):
            self.config = loggingConfig

        def delete_model_invocation_logging_configuration(self):
            self.config, self.deleted = None, True

    previous = {"s3Config": {"bucketName": "other", "keyPrefix": "x"}, "textDataDeliveryEnabled": True}
    bedrock, s3 = Bedrock(dict(previous)), S3()
    il.enable(bedrock, s3, "data", "invocation-logs")
    assert bedrock.config["s3Config"] == {"bucketName": "data", "keyPrefix": "invocation-logs"} and bedrock.config["textDataDeliveryEnabled"] is False
    il.enable(bedrock, s3, "data", "invocation-logs")  # a second enable keeps the first snapshot
    assert il.disable(bedrock, s3, "data")["restored"] == previous and bedrock.config == previous and not s3.objects
    empty = Bedrock(None)
    il.enable(empty, s3, "data", "invocation-logs")
    il.disable(empty, s3, "data")
    assert empty.deleted and empty.config is None


def test_data_bucket_policy_scopes_bedrock_log_delivery():
    from module13.infrastructure.pulumi import policies

    doc = policies.data_bucket_policy("arn:aws:s3:::b", account_id="111122223333", region="us-east-1", log_prefix="invocation-logs")
    allow = [st for st in doc["Statement"] if st["Effect"] == "Allow"]
    assert len(allow) == 1 and allow[0]["Principal"] == {"Service": "bedrock.amazonaws.com"} and allow[0]["Action"] == "s3:PutObject"
    assert allow[0]["Resource"] == "arn:aws:s3:::b/invocation-logs/AWSLogs/111122223333/BedrockModelInvocationLogs/*"
    assert allow[0]["Condition"] == {"StringEquals": {"aws:SourceAccount": "111122223333"}, "ArnLike": {"aws:SourceArn": "arn:aws:bedrock:us-east-1:111122223333:*"}}


def test_baseten_costs_group_by_values_the_api_accepts():
    seen = []

    def get(path, params):
        seen.append((path, params))
        return {"items": [{"date": "2026-12-07", "results": [{"model": "openai/gpt-oss-120b", "api_key_prefixes": ["b10_x"], "subtotal": "0.0192"}]}], "pagination": {"has_more": False}}

    body = feed.baseten_costs("2026-12-07", "k", get=get).decode()
    # Verified live 2026-12-07: group_by accepts api_key_prefix, user, model, service_tier or team (api_key is a 400).
    assert {v for k, v in seen[0][1] if k == "group_by"} == {"model", "api_key_prefix"}
    assert '"2026-12-07","0.01920000","Baseten","Model APIs","openai/gpt-oss-120b","b10_x"' in body
