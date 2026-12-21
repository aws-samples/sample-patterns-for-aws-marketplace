# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Module 13 Pulumi program under Pulumi mocks: phase 1, phase 2, and the Baseten target (offline)."""
from __future__ import annotations

import json
import runpy
from pathlib import Path

import pytest

pulumi = pytest.importorskip("pulumi")
pytest.importorskip("pulumi_aws")

PROGRAM = Path(__file__).resolve().parents[1] / "module13" / "infrastructure" / "pulumi" / "__main__.py"
ACCOUNT, REGION = "111122223333", "us-east-1"


class Mocks(pulumi.runtime.Mocks):
    def __init__(self) -> None:
        self.resources: list[tuple[str, str, dict]] = []

    def new_resource(self, args):
        inputs = dict(args.inputs)
        name = args.name
        outs = {**inputs, "arn": f"arn:aws:mock:{REGION}:{ACCOUNT}:{args.typ.split(':')[-1].lower()}/{name}"}
        typ = args.typ
        if typ == "aws:s3/bucket:Bucket":
            outs["bucket"] = inputs.get("bucket", name)
            outs["arn"] = f"arn:aws:s3:::{outs['bucket']}"
        if typ == "aws:bedrock/agentcoreGateway:AgentcoreGateway":
            outs.update(gatewayId="gw-mock-0123456789", gatewayArn=f"arn:aws:bedrock-agentcore:{REGION}:{ACCOUNT}:gateway/gw-mock-0123456789", gatewayUrl=f"https://gw-mock-0123456789.gateway.bedrock-agentcore.{REGION}.amazonaws.com/mcp")
        if typ == "aws:bedrock/agentcoreApiKeyCredentialProvider:AgentcoreApiKeyCredentialProvider":
            outs.update(credentialProviderArn=f"arn:aws:bedrock-agentcore:{REGION}:{ACCOUNT}:token-vault/default/apikeycredentialprovider/{inputs.get('name')}", apiKeySecretArns=[{"secretArn": f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:bedrock-agentcore-x"}])
        if typ == "aws:ecr/repository:Repository":
            outs["repositoryUrl"] = f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com/{inputs.get('name')}"
        if typ == "aws:bedrock/agentcoreAgentRuntime:AgentcoreAgentRuntime":
            outs["agentRuntimeArn"] = f"arn:aws:bedrock-agentcore:{REGION}:{ACCOUNT}:runtime/{inputs.get('agentRuntimeName')}-abc"
        self.resources.append((typ, name, inputs))
        return [f"{name}-id", outs]

    def call(self, args):
        token = args.token
        if token == "aws:index/getCallerIdentity:getCallerIdentity":
            return {"accountId": ACCOUNT, "arn": f"arn:aws:iam::{ACCOUNT}:user/test", "userId": "AID"}
        if token == "aws:index/getRegion:getRegion":
            return {"region": REGION, "name": REGION, "id": REGION}
        if token == "aws:index/getPartition:getPartition":
            return {"partition": "aws", "dnsSuffix": "amazonaws.com", "id": "aws"}
        return {}


def _clear_config() -> None:
    store = pulumi.runtime.config.CONFIG.get()
    for key in [k for k in store if k.startswith("module13-optimization-scaling:")]:
        del store[key]


def _run(config: dict[str, str]) -> Mocks:
    mocks = Mocks()
    pulumi.runtime.set_mocks(mocks, project="module13-optimization-scaling", stack="module13-test", preview=False)
    _clear_config()
    for key, value in config.items():
        pulumi.runtime.set_config(f"module13-optimization-scaling:{key}", value)

    @pulumi.runtime.test
    def program():
        runpy.run_path(str(PROGRAM), run_name="__main__")

    program()
    return mocks


@pytest.fixture(autouse=True)
def _reset_config():
    yield
    _clear_config()


def _types(mocks: Mocks) -> list[str]:
    return [t for t, _, _ in mocks.resources]


def test_phase_one_has_no_runtime_and_no_baseten_target():
    mocks = _run({})
    types = _types(mocks)
    assert "aws:bedrock/agentcoreGateway:AgentcoreGateway" in types
    # investigator and triage for two tiers (US geo), plus a global investigator profile per tier for v3
    assert types.count("aws:bedrock/inferenceProfile:InferenceProfile") == 6
    assert "aws:bedrock/agentcoreAgentRuntime:AgentcoreAgentRuntime" not in types
    targets = [i for t, _, i in mocks.resources if t == "aws:bedrock/agentcoreGatewayTarget:AgentcoreGatewayTarget"]
    assert [t["name"] for t in targets] == ["bedrock"]
    op = targets[0]["targetConfiguration"]["inference"]["provider"]["operations"][0]
    assert op["path"] == "/v1/messages" and op["providerPath"] == "/anthropic/v1/messages"


def test_phase_two_with_baseten_creates_target_runtime_and_scoped_policies():
    mocks = _run({"imageDigest": "sha256:" + "a" * 64, "basetenApiKey": "test-key-not-real"})
    by_type: dict[str, list[dict]] = {}
    for t, _, i in mocks.resources:
        by_type.setdefault(t, []).append(i)
    runtime = by_type["aws:bedrock/agentcoreAgentRuntime:AgentcoreAgentRuntime"][0]
    env = runtime["environmentVariables"]
    assert set(env) >= {"M13_PROFILE_ARNS", "M13_GATEWAY_URL", "M13_UNIT_LOG_GROUP", "M13_TASK_BUCKET", "M13_BASETEN_SECRET_ARN"}
    runtime_doc = next(json.loads(i["policy"]) for t, n, i in mocks.resources if t == "aws:iam/rolePolicy:RolePolicy" and n == "runtime-permissions")
    key = [s for s in runtime_doc["Statement"] if s["Sid"] == "BasetenApiKey"]
    assert key and key[0]["Action"] == "secretsmanager:GetSecretValue" and "*" not in str(key[0]["Resource"]), "v3 triage reads only the Baseten secret"
    assert runtime["agentRuntimeArtifact"]["containerConfiguration"]["containerUri"].endswith("@sha256:" + "a" * 64)
    targets = {t["name"]: t for t in by_type["aws:bedrock/agentcoreGatewayTarget:AgentcoreGatewayTarget"]}
    baseten = targets["baseten"]
    assert baseten["targetConfiguration"]["inference"]["provider"]["endpoint"] == "https://inference.baseten.co"
    cred = baseten["credentialProviderConfiguration"]["apiKey"]
    assert cred["credentialParameterName"] == "Authorization" and cred["credentialPrefix"] == "Bearer "
    provider = by_type["aws:bedrock/agentcoreApiKeyCredentialProvider:AgentcoreApiKeyCredentialProvider"][0]
    assert "apiKeyWo" in provider and "apiKey" not in provider, "the key is write-only, never stored in state"
    policies = {i.get("role"): json.loads(i["policy"]) for t, _, i in mocks.resources if t == "aws:iam/rolePolicy:RolePolicy" and isinstance(i.get("policy"), str)}
    for doc in policies.values():
        for statement in doc["Statement"]:
            if statement["Resource"] == "*":
                # Actions that take no resource ARN, each from AWS's documented role policy.
                # DescribeLogGroups takes no log group resource (CloudWatch Omni experiments docs: "use * because they don't take a log group resource")
                    assert statement.get("Sid") in {"EcrAuth", "EcrLogin", "ObservabilityTraces", "ObservabilityMetrics", "ReadTraces", "FinoutTagKeys", "DescribeLogGroups"}, statement


def test_bucket_is_private_and_tls_only():
    mocks = _run({})
    bpa = [i for t, _, i in mocks.resources if t == "aws:s3/bucketPublicAccessBlock:BucketPublicAccessBlock"]
    assert bpa and all(i["blockPublicAcls"] and i["blockPublicPolicy"] and i["ignorePublicAcls"] and i["restrictPublicBuckets"] for i in bpa)
    policy = next(json.loads(i["policy"]) for t, _, i in mocks.resources if t == "aws:s3/bucketPolicy:BucketPolicy")
    assert policy["Statement"][0]["Effect"] == "Deny" and policy["Statement"][0]["Condition"]["Bool"]["aws:SecureTransport"] == "false"


def test_finout_feed_schedule_is_off_by_default_and_on_when_enabled():
    def state(mocks):
        return next(i for t, n, i in mocks.resources if t == "aws:scheduler/schedule:Schedule" and n == "feed-schedule")["state"]
    assert state(_run({})) == "DISABLED"
    assert state(_run({"enableFinoutFeed": "true"})) == "ENABLED"


def test_tuned_model_arn_reaches_runtime_env_and_only_that_model_is_invokable():
    arn = f"arn:aws:bedrock:{REGION}:{ACCOUNT}:imported-model/abc123"
    mocks = _run({"imageDigest": "sha256:" + "a" * 64, "tunedModelArn": arn, "modalWorkspaceId": "ac-test", "enableBedrockImport": "true"})
    runtime = next(i for t, _, i in mocks.resources if t == "aws:bedrock/agentcoreAgentRuntime:AgentcoreAgentRuntime")
    assert runtime["environmentVariables"]["M13_TUNED_MODEL_ARN"] == arn
    statements = [s for t, n, i in mocks.resources if t == "aws:iam/rolePolicy:RolePolicy" and n == "runtime-permissions" for s in json.loads(i["policy"])["Statement"]]
    tuned = [s for s in statements if s["Sid"] == "InvokeTunedTriageModel"]
    assert tuned == [{"Sid": "InvokeTunedTriageModel", "Effect": "Allow", "Action": "bedrock:InvokeModel", "Resource": arn}]
    trust = next(json.loads(i["assumeRolePolicy"]) for t, n, i in mocks.resources if t == "aws:iam/role:Role" and n == "bedrock-import-role")
    assert trust["Statement"][0]["Condition"]["StringEquals"]["aws:SourceAccount"] == ACCOUNT
