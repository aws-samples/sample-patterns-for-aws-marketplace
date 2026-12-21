# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Deploy the Module 13 optimization and scaling demo.

Phase 1 (no ``imageDigest`` yet): data bucket, unit-economics log group,
application inference profiles, the AgentCore Gateway with a Bedrock target and
(when ``basetenApiKey`` is set) a Baseten target, the runtime image build, the
Finout feed function (its daily schedule is off unless ``enableFinoutFeed``), and
the CloudWatch dashboard.

Phase 2 (``python -m module13 image build`` sets ``imageDigest``): the
AgentCore Runtime that runs the support agent.

Optional, off by default: the Finout read-only role (``finoutPrincipalArn`` and
``finoutExternalId``), a CUR 2.0 export for Finout (``createCurExport``), and
the AWS Budgets and Cost Anomaly Detection guards from the guide's Listing 5
(``enableCostGuards``); the fine-tune path (``modalWorkspaceId``,
``basetenOidcSubject``, ``enableBedrockImport``): a private models bucket, the
Modal trainer and Baseten weights roles (OIDC, no stored keys), and the Bedrock
Custom Model Import role. ``tunedModelArn`` (set by ``python -m module13 tuned
import --set-config``) lets the Runtime call the imported triage model.

Bedrock model invocation logging is account-wide per Region, so this stack
does not switch it on. It only prepares the destination (the data bucket's
``invocation-logs/`` prefix, a Glue database and an Athena workgroup);
``python -m module13 logging enable`` points the account setting at it, saving
the previous setting, and ``logging disable`` restores it.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path

import pulumi
import pulumi_aws as aws
import pulumiverse_time as time_provider

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from module13.infrastructure.pulumi import policies  # noqa: E402
from module13.infrastructure.pulumi.dashboard import dashboard_body  # noqa: E402

PROJECT = "module13-optimization-scaling"
MODULE_DIR = ROOT / "module13"
FRONTIER = "us.anthropic.claude-sonnet-5-5"
GLOBAL_FRONTIER = "global.anthropic.claude-sonnet-5-5"  # v3 investigator: Bedrock global cross-Region inference
FALLBACK = "us.anthropic.claude-haiku-5-5"
INVOCATION_LOG_PREFIX = "invocation-logs"
ROLES = ("investigator", "triage")
TIERS = ("enterprise", "self-serve")


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9-]+", "-", value.lower()).strip("-") or "default"


config = pulumi.Config()
stack = _slug(pulumi.get_stack())
label = re.sub(r"^module13-?", "", stack).strip("-") or stack  # stack module13-demo -> resources m13-demo-*
region = aws.get_region().region
account_id = aws.get_caller_identity().account_id
partition = aws.get_partition().partition
prefix = f"m13-{label}"
workload = f"agentic-{prefix}"
tags = {"Project": PROJECT, "Stack": pulumi.get_stack(), "ManagedBy": "pulumi", "Workload": workload}

log_retention = config.get_int("logRetentionDays") or 30
tuned_model_arn = config.get("tunedModelArn") or ""  # set by `python -m module13 tuned import --set-config`
baseten_key = config.get_secret("basetenApiKey")
baseten_models = [m.strip() for m in (config.get("basetenModels") or "openai/gpt-oss-120b").split(",") if m.strip()]
baseten_endpoint = config.get("basetenEndpoint") or "https://inference.baseten.co"
baseten_provider_path = config.get("basetenProviderPath")
triage_transport = config.get("triageTransport") or "gateway"
image_digest = config.get("imageDigest")
enable_gateway_logs = config.get_bool("enableGatewayLogs")
enable_gateway_logs = True if enable_gateway_logs is None else enable_gateway_logs

# --------------------------------------------------------------------------- data bucket
data_bucket = aws.s3.Bucket("data-bucket", bucket=f"{prefix}-data-{account_id}-{region}", force_destroy=config.get_bool("forceDestroyData") or False, tags=tags)
aws.s3.BucketOwnershipControls("data-bucket-ownership", bucket=data_bucket.id, rule={"object_ownership": "BucketOwnerEnforced"})
aws.s3.BucketPublicAccessBlock("data-bucket-public-access", bucket=data_bucket.id, block_public_acls=True, block_public_policy=True, ignore_public_acls=True, restrict_public_buckets=True)
aws.s3.BucketVersioning("data-bucket-versioning", bucket=data_bucket.id, versioning_configuration={"status": "Enabled"})
aws.s3.BucketServerSideEncryptionConfiguration("data-bucket-encryption", bucket=data_bucket.id, rules=[{"apply_server_side_encryption_by_default": {"sse_algorithm": "AES256"}, "bucket_key_enabled": True}])
aws.s3.BucketLifecycleConfiguration(
    "data-bucket-lifecycle",
    bucket=data_bucket.id,
    rules=[
        {"id": "task-records", "status": "Enabled", "filter": {"prefix": "tasks/"}, "expiration": {"days": 90}},
        {"id": "runtime-source", "status": "Enabled", "filter": {"prefix": "build/"}, "noncurrent_version_expiration": {"noncurrent_days": 7}},
        {"id": "invocation-logs", "status": "Enabled", "filter": {"prefix": "invocation-logs/"}, "expiration": {"days": 30}},
        {"id": "athena-results", "status": "Enabled", "filter": {"prefix": "athena-results/"}, "expiration": {"days": 7}},
        {"id": "noncurrent", "status": "Enabled", "filter": {}, "noncurrent_version_expiration": {"noncurrent_days": 30}},
    ],
)
aws.s3.BucketPolicy(
    "data-bucket-tls-only",
    bucket=data_bucket.id,
    policy=data_bucket.arn.apply(lambda arn: json.dumps(policies.data_bucket_policy(arn, account_id=account_id, region=region, log_prefix=INVOCATION_LOG_PREFIX), sort_keys=True)),
)
# Where `python -m module13 logging enable` sends Bedrock invocation logs (metadata and token counts only), and
# the Athena pieces that price them per resolved task (`python -m module13 athena install`).
analytics_db = aws.glue.CatalogDatabase("analytics-db", name=f"{prefix.replace('-', '_')}_analytics", description="Module 13: invocation logs and task records")
athena_workgroup = aws.athena.Workgroup(
    "analytics-workgroup",
    name=f"{prefix}-analytics",
    force_destroy=True,
    configuration={
        "enforce_workgroup_configuration": True,
        "result_configuration": {"output_location": data_bucket.bucket.apply(lambda b: f"s3://{b}/athena-results/"), "encryption_configuration": {"encryption_option": "SSE_S3"}},
    },
    tags=tags,
)

unit_log_group = aws.cloudwatch.LogGroup("unit-economics-logs", name=f"/aws/module13/{label}/unit-economics", retention_in_days=log_retention, tags=tags)
ops_log_group = aws.cloudwatch.LogGroup("operations-logs", name=f"/aws/module13/{label}/operations", retention_in_days=log_retention, tags=tags)

# --------------------------------------------------------------------------- application inference profiles (guide Listing 4)
system_profile_arn = f"arn:{partition}:bedrock:{region}:{account_id}:inference-profile/{FRONTIER}"
profiles: dict[str, aws.bedrock.InferenceProfile] = {}
for role in ROLES:
    for tier in TIERS:
        key = f"{role}:{tier}"
        profiles[key] = aws.bedrock.InferenceProfile(
            f"profile-{role}-{tier}",
            name=f"{prefix}-{role}-{tier}",
            description=f"Module 13 {role} on Claude Sonnet 5.5 for {tier} tenants",
            model_source={"copy_from": system_profile_arn},
            tags={**tags, "AgentRole": role, "TenantTier": tier},
        )
global_profile_arn = f"arn:{partition}:bedrock:{region}:{account_id}:inference-profile/{GLOBAL_FRONTIER}"
for tier in TIERS:
    profiles[f"investigator:{tier}:global"] = aws.bedrock.InferenceProfile(
        f"profile-investigator-{tier}-global",
        name=f"{prefix}-investigator-{tier}-global",
        description=f"Module 13 investigator on Claude Sonnet 5.5 global cross-Region inference for {tier} tenants",
        model_source={"copy_from": global_profile_arn},
        tags={**tags, "AgentRole": "investigator", "TenantTier": tier, "InferenceScope": "global"},
    )
profile_arns = pulumi.Output.all(**{k: v.arn for k, v in profiles.items()})

# --------------------------------------------------------------------------- Baseten API key (token vault for the gateway, Secrets Manager for billing and the direct fallback)
api_key_provider = None
baseten_secret = None
if baseten_key is not None:
    api_key_provider = aws.bedrock.AgentcoreApiKeyCredentialProvider("baseten-api-key", name=f"{prefix}-baseten", api_key_wo=baseten_key, api_key_wo_version=config.get_int("basetenApiKeyVersion") or 1, tags=tags)
    baseten_secret = aws.secretsmanager.Secret("baseten-secret", name=f"{prefix}/baseten", description="Baseten API key for the billing export and the direct-call fallback", recovery_window_in_days=7, tags=tags)
    aws.secretsmanager.SecretVersion("baseten-secret-value", secret_id=baseten_secret.id, secret_string=baseten_key)

# --------------------------------------------------------------------------- AgentCore Gateway with inference targets
gateway_role = aws.iam.Role(
    "gateway-role",
    name=f"{prefix}-gateway",
    assume_role_policy=json.dumps(policies.service_trust("bedrock-agentcore.amazonaws.com", account_id, f"arn:{partition}:bedrock-agentcore:{region}:{account_id}:gateway/*")),
    tags=tags,
)
gateway_policy = aws.iam.RolePolicy(
    "gateway-permissions",
    role=gateway_role.id,
    policy=pulumi.Output.all(
        api_key_provider.credential_provider_arn if api_key_provider else None,
        api_key_provider.api_key_secret_arns if api_key_provider else None,
    ).apply(
        lambda v: json.dumps(
            policies.gateway_policy(
                partition=partition,
                region=region,
                account_id=account_id,
                base_models=[FRONTIER, FALLBACK],
                api_key_provider_arn=v[0],
                api_key_secret_arns=[s["secret_arn"] if isinstance(s, dict) else s.secret_arn for s in (v[1] or [])],
            ),
            sort_keys=True,
        )
    ),
)
gateway = aws.bedrock.AgentcoreGateway(
    "gateway",
    name=f"{prefix}-inference",
    description="Module 13 inference gateway: Bedrock and Baseten targets, native routing rules",
    authorizer_type="AWS_IAM",
    role_arn=gateway_role.arn,
    tags=tags,
    opts=pulumi.ResourceOptions(depends_on=[gateway_policy]),
)
# On a new account the gateway's first assume-role of a seconds-old role fails ("Failed to assume the gateway
# execution role to discover models") and leaves a FAILED target behind. Waiting for IAM propagation avoids it.
gateway_role_ready = time_provider.Sleep("gateway-role-propagation", create_duration="20s", opts=pulumi.ResourceOptions(depends_on=[gateway_role, gateway_policy]))
bedrock_target = aws.bedrock.AgentcoreGatewayTarget(
    "target-bedrock",
    gateway_identifier=gateway.gateway_id,
    name="bedrock",
    description="Claude on Amazon Bedrock through the Anthropic Messages API (incumbent and fallback)",
    credential_provider_configuration={"gateway_iam_role": {"service": "bedrock", "region": region}},
    target_configuration={"inference": {"provider": {"endpoint": f"https://bedrock-runtime.{region}.amazonaws.com", "operations": [{"path": "/v1/messages", "provider_path": "/anthropic/v1/messages", "models": [{"model": FRONTIER}, {"model": FALLBACK}]}]}}},
    opts=pulumi.ResourceOptions(depends_on=[gateway_role_ready]),
)
baseten_target = None
if api_key_provider is not None:
    operation = {"path": "/v1/messages", "models": [{"model": m} for m in baseten_models]}
    if baseten_provider_path:
        operation["provider_path"] = baseten_provider_path
    baseten_target = aws.bedrock.AgentcoreGatewayTarget(
        "target-baseten",
        gateway_identifier=gateway.gateway_id,
        name="baseten",
        description="Small model on Baseten Model APIs (Anthropic Messages-compatible endpoint), API key from the AgentCore token vault",
        credential_provider_configuration={"api_key": {"provider_arn": api_key_provider.credential_provider_arn, "credential_location": "HEADER", "credential_parameter_name": "Authorization", "credential_prefix": "Bearer "}},
        target_configuration={"inference": {"provider": {"endpoint": baseten_endpoint, "operations": [operation]}}},
        opts=pulumi.ResourceOptions(depends_on=[gateway_policy, gateway_role_ready]),
    )

if enable_gateway_logs:
    gateway_log_group = aws.cloudwatch.LogGroup("gateway-logs", name=f"/aws/vendedlogs/bedrock-agentcore/{prefix}-gateway", retention_in_days=log_retention, tags=tags)
    gateway_log_source = aws.cloudwatch.LogDeliverySource("gateway-log-source", name=f"{prefix}-gateway-app", log_type="APPLICATION_LOGS", resource_arn=gateway.gateway_arn, tags=tags)
    gateway_log_destination = aws.cloudwatch.LogDeliveryDestination("gateway-log-destination", name=f"{prefix}-gateway-cwl", delivery_destination_configuration={"destination_resource_arn": gateway_log_group.arn}, tags=tags)
    aws.cloudwatch.LogDelivery("gateway-log-delivery", delivery_source_name=gateway_log_source.name, delivery_destination_arn=gateway_log_destination.arn, tags=tags)

# --------------------------------------------------------------------------- runtime image build (Module 12 pattern: CodeBuild from an S3 source archive)
repository = aws.ecr.Repository("runtime-image", name=f"{prefix}-runtime", image_tag_mutability="IMMUTABLE", image_scanning_configuration={"scan_on_push": True}, encryption_configurations=[{"encryption_type": "AES256"}], force_delete=True, tags=tags)
aws.ecr.LifecyclePolicy("runtime-image-lifecycle", repository=repository.name, policy=json.dumps({"rules": [{"rulePriority": 1, "description": "Keep the newest ten images", "selection": {"tagStatus": "any", "countType": "imageCountMoreThan", "countNumber": 10}, "action": {"type": "expire"}}]}))

SOURCE_FILES = sorted(
    p for p in MODULE_DIR.rglob("*")
    if p.is_file() and "__pycache__" not in p.parts and ".local" not in p.parts and "infrastructure" not in p.parts and "docs" not in p.parts and p.suffix in (".py", ".json", ".jsonl", ".md", ".txt")
)
source_digest = hashlib.sha256()
for path in SOURCE_FILES + [MODULE_DIR / "runtime" / "Dockerfile"]:
    source_digest.update(str(path.relative_to(ROOT)).encode() + b"\0" + path.read_bytes() + b"\0")
image_tag = config.get("imageTag") or f"support-{label}-{source_digest.hexdigest()[:12]}"
archive = {"Dockerfile": pulumi.FileAsset(str(MODULE_DIR / "runtime" / "Dockerfile")), "requirements.txt": pulumi.FileAsset(str(MODULE_DIR / "runtime" / "requirements.txt"))}
for path in SOURCE_FILES:
    archive[str(path.relative_to(ROOT))] = pulumi.FileAsset(str(path))
source_key = "build/runtime-source.zip"
runtime_source = aws.s3.BucketObject("runtime-source", bucket=data_bucket.id, key=source_key, source=pulumi.AssetArchive(archive), tags=tags)

build_role = aws.iam.Role("image-build-role", name=f"{prefix}-image-build", assume_role_policy=json.dumps(policies.service_trust("codebuild.amazonaws.com", account_id)), tags=tags)
build_policy = aws.iam.RolePolicy(
    "image-build-permissions",
    role=build_role.id,
    policy=pulumi.Output.all(repository.arn, data_bucket.arn, ops_log_group.arn).apply(
        lambda v: json.dumps(
            policies.document(
                [
                    policies.statement("EcrLogin", "ecr:GetAuthorizationToken", "*"),
                    policies.statement("PushImage", ["ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:CompleteLayerUpload", "ecr:DescribeImages", "ecr:InitiateLayerUpload", "ecr:PutImage", "ecr:UploadLayerPart", "ecr:GetDownloadUrlForLayer"], v[0]),
                    policies.statement("ReadSource", ["s3:GetObject", "s3:GetObjectVersion"], f"{v[1]}/{source_key}"),
                    policies.statement("BuildLogs", ["logs:CreateLogStream", "logs:PutLogEvents"], f"{v[2]}:*"),
                ]
            ),
            sort_keys=True,
        )
    ),
)
build_project = aws.codebuild.Project(
    "image-build",
    name=f"{prefix}-image-build",
    service_role=build_role.arn,
    artifacts={"type": "NO_ARTIFACTS"},
    source={
        "type": "S3",
        "location": data_bucket.bucket.apply(lambda b: f"{b}/{source_key}"),
        "buildspec": "\n".join(
            [
                "version: 0.2",
                "phases:",
                "  pre_build:",
                "    commands:",
                '      - export ECR_REGISTRY=$(echo "$ECR_REPOSITORY" | cut -d/ -f1)',
                '      - aws ecr get-login-password | docker login --username AWS --password-stdin "$ECR_REGISTRY"',
                "  build:",
                "    commands:",
                '      - docker build --pull --provenance=false --sbom=false -t "$ECR_REPOSITORY:$IMAGE_TAG" . || docker build --pull -t "$ECR_REPOSITORY:$IMAGE_TAG" .',
                "  post_build:",
                "    commands:",
                '      - docker push "$ECR_REPOSITORY:$IMAGE_TAG"',
            ]
        ),
    },
    environment={
        "compute_type": "BUILD_GENERAL1_SMALL",
        "image": "aws/codebuild/amazonlinux-aarch64-standard:3.0",
        "type": "ARM_CONTAINER",
        "privileged_mode": True,
        "environment_variables": [{"name": "ECR_REPOSITORY", "value": repository.repository_url}, {"name": "IMAGE_TAG", "value": image_tag}],
    },
    logs_config={"cloudwatch_logs": {"group_name": ops_log_group.name, "status": "ENABLED"}},
    build_timeout=20,
    tags=tags,
    opts=pulumi.ResourceOptions(depends_on=[build_policy, runtime_source]),
)

# --------------------------------------------------------------------------- AgentCore Runtime (phase 2)
runtime_name = f"m13_{label.replace('-', '_')}_support"
runtime_role = aws.iam.Role("runtime-role", name=f"{prefix}-runtime", assume_role_policy=json.dumps(policies.service_trust("bedrock-agentcore.amazonaws.com", account_id, f"arn:{partition}:bedrock-agentcore:{region}:{account_id}:*")), tags=tags)
runtime_policy = aws.iam.RolePolicy(
    "runtime-permissions",
    role=runtime_role.id,
    policy=pulumi.Output.all(profile_arns, gateway.gateway_arn, data_bucket.arn, unit_log_group.arn, baseten_secret.arn if baseten_secret else None).apply(
        lambda v: json.dumps(
            policies.runtime_policy(
                partition=partition,
                region=region,
                account_id=account_id,
                profile_arns=list(v[0].values()),
                base_models=[FRONTIER, GLOBAL_FRONTIER],
                gateway_arn=v[1],
                data_bucket_arn=v[2],
                unit_log_group_arn=v[3],
                runtime_name=runtime_name,
                baseten_secret_arn=v[4],  # decision-model triage (v3) and the direct-call fallback read the key
                tuned_model_arn=tuned_model_arn or None,
            ),
            sort_keys=True,
        )
    ),
)
aws.iam.RolePolicy(
    "runtime-image-pull",
    role=runtime_role.id,
    policy=repository.arn.apply(lambda arn: json.dumps(policies.document([policies.statement("PullImage", ["ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"], arn)]))),
)
gateway_resource_policy = aws.bedrock.AgentcoreResourcePolicy(
    "gateway-resource-policy",
    resource_arn=gateway.gateway_arn,
    policy=pulumi.Output.all(gateway.gateway_arn, runtime_role.arn).apply(
        # The service rejects an account-root principal here. Same-account operators (route evaluate) are
        # allowed by their own IAM permissions; this policy names the Runtime role explicitly.
        lambda v: json.dumps({"Version": "2012-10-17", "Statement": [{"Sid": "RuntimeInvoke", "Effect": "Allow", "Principal": {"AWS": v[1]}, "Action": "bedrock-agentcore:InvokeGateway", "Resource": v[0]}]}, sort_keys=True)
    ),
)

runtime = None
if image_digest:
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_digest):
        raise pulumi.RunError("imageDigest must be sha256:<64 hex characters>")
    runtime = aws.bedrock.AgentcoreAgentRuntime(
        "runtime",
        agent_runtime_name=runtime_name,
        description="Module 13 Lumen Cloud support agent (Strands) with per-task unit economics",
        agent_runtime_artifact={"container_configuration": {"container_uri": repository.repository_url.apply(lambda url: f"{url}@{image_digest}")}},
        role_arn=runtime_role.arn,
        environment_variables={
            "M13_PROFILE_ARNS": profile_arns.apply(lambda v: json.dumps(v, sort_keys=True)),
            "M13_GATEWAY_URL": gateway.gateway_url,
            "M13_UNIT_LOG_GROUP": unit_log_group.name,
            "M13_TASK_BUCKET": data_bucket.bucket,
            "M13_BASETEN_MODELS": ",".join(baseten_models),
            "M13_TRIAGE_TRANSPORT": triage_transport,
            "M13_BASETEN_SECRET_ARN": baseten_secret.arn if baseten_secret else "",
            "M13_TUNED_MODEL_ARN": tuned_model_arn,
            # AgentCore agent cost visibility: copy the tenant from invoke baggage onto every span.
            "OTEL_BAGGAGE_SPAN_ATTRIBUTE_KEYS": "aws.tenant.id",
        },
        network_configuration={"network_mode": "PUBLIC"},
        protocol_configuration={"server_protocol": "HTTP"},
        lifecycle_configurations=[{"idle_runtime_session_timeout": 120, "max_lifetime": 900}],
        tags=tags,
        opts=pulumi.ResourceOptions(depends_on=[runtime_policy, gateway_resource_policy]),
    )

# --------------------------------------------------------------------------- AgentCore tracing (Runtime and Gateway spans, needed for cost visibility)
traced: dict[str, pulumi.Output[str]] = {"gateway": gateway.gateway_arn}
if runtime is not None:
    traced["runtime"] = runtime.agent_runtime_arn
xray_destination = aws.cloudwatch.LogDeliveryDestination("trace-destination", name=f"{prefix}-xray", delivery_destination_type="XRAY", tags=tags)
for key, arn in traced.items():
    source = aws.cloudwatch.LogDeliverySource(f"{key}-trace-source", name=f"{prefix}-{key}-traces", log_type="TRACES", resource_arn=arn, tags=tags)
    aws.cloudwatch.LogDelivery(f"{key}-trace-delivery", delivery_source_name=source.name, delivery_destination_arn=xray_destination.arn, tags=tags, opts=pulumi.ResourceOptions(depends_on=[source, xray_destination]))

# --------------------------------------------------------------------------- AgentCore Evaluations (online, on the Runtime's traces)
online_eval = None
if runtime is not None and (config.get_bool("enableOnlineEvals") is not False):
    runtime_log_group = runtime.agent_runtime_id.apply(lambda rid: f"/aws/bedrock-agentcore/runtimes/{rid}-DEFAULT")
    eval_role = aws.iam.Role("evaluation-role", name=f"{prefix}-evaluations", assume_role_policy=json.dumps(policies.evaluation_trust(account_id, region, partition)), tags=tags)
    eval_policy = aws.iam.RolePolicy("evaluation-permissions", role=eval_role.id, policy=runtime_log_group.apply(lambda lg: json.dumps(policies.evaluation_policy(partition=partition, region=region, account_id=account_id, runtime_log_group=lg), sort_keys=True)))
    eval_ready = time_provider.Sleep("evaluation-role-propagation", create_duration="20s", opts=pulumi.ResourceOptions(depends_on=[eval_role, eval_policy]))
    online_eval = aws.bedrock.AgentcoreOnlineEvaluationConfig(
        "online-evaluation",
        online_evaluation_config_name=f"{prefix.replace('-', '_')}_quality",
        description="Answer quality per task across harness versions (AgentCore built-in evaluators)",
        data_source_config={"cloudwatch_logs": {"log_group_names": [runtime_log_group], "service_names": [f"{runtime_name}.DEFAULT"]}},
        evaluators=[{"evaluator_id": e} for e in policies.EVALUATORS],
        rule={"sampling_config": {"sampling_percentage": float(config.get("evalSamplingPercent") or 100)}, "session_config": {"session_timeout_minutes": 5}},
        evaluation_execution_role_arn=eval_role.arn,
        enable_on_create=True,
        tags=tags,
        opts=pulumi.ResourceOptions(depends_on=[eval_ready]),
    )

# --------------------------------------------------------------------------- daily Finout feed (deployed, schedule off unless enableFinoutFeed=true)
feed_log_group = aws.cloudwatch.LogGroup("feed-logs", name=f"/aws/lambda/{prefix}-finout-feed", retention_in_days=log_retention, tags=tags)
feed_role = aws.iam.Role("feed-role", name=f"{prefix}-finout-feed", assume_role_policy=json.dumps(policies.service_trust("lambda.amazonaws.com", account_id)), tags=tags)
feed_policy = aws.iam.RolePolicy(
    "feed-permissions",
    role=feed_role.id,
    policy=pulumi.Output.all(data_bucket.arn, feed_log_group.arn, baseten_secret.arn if baseten_secret else None).apply(lambda v: json.dumps(policies.feed_policy(data_bucket_arn=v[0], log_group_arn=v[1], baseten_secret_arn=v[2]), sort_keys=True)),
)
feed_function = aws.lambda_.Function(
    "finout-feed",
    name=f"{prefix}-finout-feed",
    description="Daily Finout telemetry and Baseten custom-cost export",
    role=feed_role.arn,
    runtime="python3.13",
    architectures=["arm64"],
    handler="feed.handler",
    code=pulumi.AssetArchive({"feed.py": pulumi.FileAsset(str(MODULE_DIR / "finout" / "feed.py"))}),
    timeout=120,
    memory_size=256,
    environment={"variables": {"M13_DATA_BUCKET": data_bucket.bucket, "M13_BASETEN_SECRET_ARN": baseten_secret.arn if baseten_secret else "", "M13_BASETEN_DEDICATED": "true" if config.get_bool("basetenDedicated") else "false"}},
    tags=tags,
    opts=pulumi.ResourceOptions(depends_on=[feed_policy, feed_log_group]),
)
scheduler_role = aws.iam.Role("feed-scheduler-role", name=f"{prefix}-feed-scheduler", assume_role_policy=json.dumps(policies.service_trust("scheduler.amazonaws.com", account_id)), tags=tags)
aws.iam.RolePolicy("feed-scheduler-invoke", role=scheduler_role.id, policy=feed_function.arn.apply(lambda arn: json.dumps(policies.document([policies.statement("InvokeFeed", "lambda:InvokeFunction", arn)]))))
aws.scheduler.Schedule(
    "feed-schedule",
    name=f"{prefix}-finout-feed",
    schedule_expression=config.get("feedSchedule") or "cron(30 2 * * ? *)",
    schedule_expression_timezone="UTC",
    # Off by default: Finout is narration only in this demo. Set enableFinoutFeed=true once a Finout account is connected.
    state="ENABLED" if config.get_bool("enableFinoutFeed") else "DISABLED",
    flexible_time_window={"mode": "OFF"},
    target={"arn": feed_function.arn, "role_arn": scheduler_role.arn, "input": json.dumps({})},
)

# --------------------------------------------------------------------------- in-cloud seeding (one-time schedules, one per seeding day)
seed_schedule = json.loads(config.get("seedSchedule") or "{}")  # {"1": "2026-12-03T15:00:00", ...} in UTC
routed_concurrency = config.get_int("seedConcurrencyRouted")  # v3 days only: Baseten's unverified limit is 15 requests a minute


def _seed_input(day: int) -> dict:
    from module13.traffic.plan import SCHEDULE

    event = {"day": day}
    if routed_concurrency and SCHEDULE.get(day) == "v3-routed":
        event["concurrency"] = routed_concurrency
    return event
seeder = None
if runtime is not None:
    seeder_logs = aws.cloudwatch.LogGroup("seeder-logs", name=f"/aws/lambda/{prefix}-seeder", retention_in_days=log_retention, tags=tags)
    seeder_role = aws.iam.Role("seeder-role", name=f"{prefix}-seeder", assume_role_policy=json.dumps(policies.service_trust("lambda.amazonaws.com", account_id)), tags=tags)
    seeder_policy = aws.iam.RolePolicy("seeder-permissions", role=seeder_role.id, policy=pulumi.Output.all(runtime.agent_runtime_arn, seeder_logs.arn).apply(lambda v: json.dumps(policies.seeder_policy(runtime_arn=v[0], log_group_arn=v[1]), sort_keys=True)))
    seeder_files = {"module13/__init__.py": MODULE_DIR / "__init__.py", "module13/support/__init__.py": MODULE_DIR / "support" / "__init__.py", "module13/support/config.py": MODULE_DIR / "support" / "config.py", "module13/traffic/__init__.py": MODULE_DIR / "traffic" / "__init__.py", "module13/traffic/plan.py": MODULE_DIR / "traffic" / "plan.py", "module13/traffic/runner.py": MODULE_DIR / "traffic" / "runner.py", "module13/traffic/seed_handler.py": MODULE_DIR / "traffic" / "seed_handler.py"}
    for folder in ("config", "fixtures"):
        for path in sorted((MODULE_DIR / folder).glob("*.json*")):
            seeder_files[f"module13/{folder}/{path.name}"] = path
    seeder = aws.lambda_.Function(
        "seeder",
        name=f"{prefix}-seeder",
        description="Sends one seeding day of Module 13 tasks to the AgentCore Runtime",
        role=seeder_role.arn,
        runtime="python3.13",
        architectures=["arm64"],
        handler="module13.traffic.seed_handler.handler",
        code=pulumi.AssetArchive({k: pulumi.FileAsset(str(v)) for k, v in seeder_files.items()}),
        timeout=900,
        memory_size=256,
        environment={"variables": {"M13_RUNTIME_ARN": runtime.agent_runtime_arn, "M13_SEED_CONCURRENCY": "4"}},
        tags=tags,
        opts=pulumi.ResourceOptions(depends_on=[seeder_policy, seeder_logs]),
    )
    seeder_scheduler_role = aws.iam.Role("seeder-scheduler-role", name=f"{prefix}-seeder-scheduler", assume_role_policy=json.dumps(policies.service_trust("scheduler.amazonaws.com", account_id)), tags=tags)
    aws.iam.RolePolicy("seeder-scheduler-invoke", role=seeder_scheduler_role.id, policy=seeder.arn.apply(lambda arn: json.dumps(policies.document([policies.statement("InvokeSeeder", "lambda:InvokeFunction", arn)]))))
    for day, when in sorted(seed_schedule.items(), key=lambda kv: int(kv[0])):
        aws.scheduler.Schedule(
            f"seed-day-{day}",
            name=f"{prefix}-seed-day-{day}",
            description=f"Module 13 seeding day {day}",
            schedule_expression=f"at({when})",
            schedule_expression_timezone="UTC",
            flexible_time_window={"mode": "OFF"},
            target={"arn": seeder.arn, "role_arn": seeder_scheduler_role.arn, "input": json.dumps(_seed_input(int(day))), "retry_policy": {"maximum_retry_attempts": 0}},
        )

# --------------------------------------------------------------------------- CUR 2.0 export for Finout (optional)
cur_bucket = None
if config.get_bool("createCurExport"):
    cur_bucket = aws.s3.Bucket("cur-bucket", bucket=f"{prefix}-cur-{account_id}", force_destroy=False, tags=tags)
    aws.s3.BucketPublicAccessBlock("cur-bucket-public-access", bucket=cur_bucket.id, block_public_acls=True, block_public_policy=True, ignore_public_acls=True, restrict_public_buckets=True)
    aws.s3.BucketServerSideEncryptionConfiguration("cur-bucket-encryption", bucket=cur_bucket.id, rules=[{"apply_server_side_encryption_by_default": {"sse_algorithm": "AES256"}}])
    cur_policy = aws.s3.BucketPolicy(
        "cur-bucket-policy",
        bucket=cur_bucket.id,
        policy=cur_bucket.arn.apply(
            lambda arn: json.dumps(
                {
                    "Version": "2012-10-17",
                    "Statement": [
                        {"Sid": "DataExportsWrite", "Effect": "Allow", "Principal": {"Service": ["billingreports.amazonaws.com", "bcm-data-exports.amazonaws.com"]}, "Action": ["s3:PutObject", "s3:GetBucketPolicy"], "Resource": [arn, f"{arn}/*"], "Condition": {"StringEquals": {"aws:SourceAccount": account_id}, "ArnLike": {"aws:SourceArn": [f"arn:{partition}:cur:us-east-1:{account_id}:definition/*", f"arn:{partition}:bcm-data-exports:us-east-1:{account_id}:export/*"]}}},
                        {"Sid": "DenyInsecureTransport", "Effect": "Deny", "Principal": "*", "Action": "s3:*", "Resource": [arn, f"{arn}/*"], "Condition": {"Bool": {"aws:SecureTransport": "false"}}},
                    ],
                }
            )
        ),
    )
    # CUR 2.0 queries name their columns; read the current column list for the table options Finout asks for.
    import boto3

    cur_options = {"TIME_GRANULARITY": "HOURLY", "INCLUDE_RESOURCES": "TRUE", "INCLUDE_SPLIT_COST_ALLOCATION_DATA": "TRUE", "INCLUDE_MANUAL_DISCOUNT_COMPATIBILITY": "TRUE"}
    cur_columns = sorted(c["Name"] for c in boto3.client("bcm-data-exports", region_name="us-east-1").get_table(TableName="COST_AND_USAGE_REPORT", TableProperties=cur_options)["Schema"])
    aws.bcmdata.Export(
        "cur-export",
        export={
            "name": f"{prefix}-cur2",
            "description": "Hourly CUR 2.0 for Finout (resource IDs, split cost allocation)",
            "data_queries": [{"query_statement": f"SELECT {', '.join(cur_columns)} FROM COST_AND_USAGE_REPORT",  # nosec B608 - column names from the Data Exports API schema, no user input
                          "table_configurations": {"COST_AND_USAGE_REPORT": cur_options}}],
            "destination_configurations": [{"s3_destinations": [{"s3_bucket": cur_bucket.bucket, "s3_prefix": "cur2", "s3_region": region, "s3_output_configurations": [{"overwrite": "OVERWRITE_REPORT", "format": "PARQUET", "compression": "PARQUET", "output_type": "CUSTOM"}]}]}],
            "refresh_cadences": [{"frequency": "SYNCHRONOUS"}],
        },
        tags=tags,
        # The column list is read live and the service normalizes the query; never replace the export for that.
        opts=pulumi.ResourceOptions(depends_on=[cur_policy], ignore_changes=["export"], delete_before_replace=True),
    )

# --------------------------------------------------------------------------- Finout read-only access (optional)
finout_principal = config.get("finoutPrincipalArn")
finout_external_id = config.get_secret("finoutExternalId")  # one ID, or a comma-separated list (CUR cost center and S3 endpoint)
finout_role = None
if finout_principal and finout_external_id is not None:
    finout_role = aws.iam.Role("finout-read-role", name=f"{prefix}-finout-read", assume_role_policy=finout_external_id.apply(lambda ext: json.dumps(policies.finout_trust(finout_principal, ext))), tags=tags)
    aws.iam.RolePolicy("finout-read-feed", role=finout_role.id, policy=pulumi.Output.all(data_bucket.arn, cur_bucket.arn if cur_bucket else None).apply(lambda v: json.dumps(policies.finout_read_policy(v[0], cur_bucket_arn=v[1]))))
# --------------------------------------------------------------------------- budgets and anomaly detection (guide Listing 5, optional)
finops_topic = None
if config.get_bool("enableCostGuards"):
    alert_email = config.get("alertEmail")  # optional: alerts always reach the SNS topic; email needs one confirmation click
    finops_topic = aws.sns.Topic("finops-topic", name=f"{prefix}-finops", kms_master_key_id="alias/aws/sns", tags=tags)
    aws.sns.TopicPolicy(
        "finops-topic-policy",
        arn=finops_topic.arn,
        policy=finops_topic.arn.apply(lambda arn: json.dumps({"Version": "2012-10-17", "Statement": [{"Sid": "BudgetsAndAnomalies", "Effect": "Allow", "Principal": {"Service": ["budgets.amazonaws.com", "costalerts.amazonaws.com"]}, "Action": "SNS:Publish", "Resource": arn, "Condition": {"StringEquals": {"aws:SourceAccount": account_id}}}]})),
    )
    if alert_email:
        aws.sns.TopicSubscription("finops-email", topic=finops_topic.arn, protocol="email", endpoint=alert_email)
    aws.budgets.Budget(
        "model-budget",
        name=f"{workload}-models-monthly",
        budget_type="COST",
        limit_amount=str(config.get_int("monthlyBudgetUsd") or 100),
        limit_unit="USD",
        time_unit="MONTHLY",
        cost_filters=[{"name": "TagKeyValue", "values": [f"user:Workload${workload}"]}],
        notifications=[{"comparison_operator": "GREATER_THAN", "threshold": 80, "threshold_type": "PERCENTAGE", "notification_type": "FORECASTED", "subscriber_sns_topic_arns": [finops_topic.arn]}],
    )
    monitor = aws.costexplorer.AnomalyMonitor("anomaly-monitor", name=workload, monitor_type="CUSTOM", monitor_specification=json.dumps({"And": None, "CostCategories": None, "Dimensions": None, "Not": None, "Or": None, "Tags": {"Key": "user:Workload", "MatchOptions": ["EQUALS"], "Values": [workload]}}, separators=(",", ":")), tags=tags)  # normalized form the provider stores; anything else is a perpetual replace
    aws.costexplorer.AnomalySubscription(
        "anomaly-subscription",
        name=f"{workload}-anomalies",
        frequency="IMMEDIATE",
        monitor_arn_lists=[monitor.arn],
        subscribers=[{"type": "SNS", "address": finops_topic.arn}],
        threshold_expression={"dimension": {"key": "ANOMALY_TOTAL_IMPACT_ABSOLUTE", "match_options": ["GREATER_THAN_OR_EQUAL"], "values": [str(config.get_int("anomalyAlertUsd") or 5)]}},
        tags=tags,
    )

# --------------------------------------------------------------------------- fine-tuned triage model (Modal trains, Baseten serves)
# Synthetic training data and the fine-tuned weights live in a private bucket in this account. Modal reaches it
# through its OIDC identity (no stored keys, only this workspace's fine-tune app), Baseten through its OIDC
# identity at build time (read-only, models/ only).
modal_workspace = config.get("modalWorkspaceId")
baseten_oidc_subject = config.get("basetenOidcSubject")  # "v=1:org=<org>:team=<team>:*"
models_bucket = None
modal_trainer_role = None
baseten_weights_role = None
if modal_workspace or baseten_oidc_subject:
    models_bucket = aws.s3.Bucket("models-bucket", bucket=f"{prefix}-models-{account_id}-{region}", force_destroy=config.get_bool("forceDestroyData") or False, tags=tags)
    aws.s3.BucketOwnershipControls("models-bucket-ownership", bucket=models_bucket.id, rule={"object_ownership": "BucketOwnerEnforced"})
    aws.s3.BucketPublicAccessBlock("models-bucket-public-access", bucket=models_bucket.id, block_public_acls=True, block_public_policy=True, ignore_public_acls=True, restrict_public_buckets=True)
    aws.s3.BucketServerSideEncryptionConfiguration("models-bucket-encryption", bucket=models_bucket.id, rules=[{"apply_server_side_encryption_by_default": {"sse_algorithm": "AES256"}, "bucket_key_enabled": True}])
    aws.s3.BucketLifecycleConfiguration("models-bucket-lifecycle", bucket=models_bucket.id, rules=[{"id": "abort-uploads", "status": "Enabled", "filter": {}, "abort_incomplete_multipart_upload": {"days_after_initiation": 2}}])
    aws.s3.BucketPolicy("models-bucket-tls-only", bucket=models_bucket.id, policy=models_bucket.arn.apply(lambda arn: json.dumps({"Version": "2012-10-17", "Statement": [{"Sid": "DenyInsecureTransport", "Effect": "Deny", "Principal": "*", "Action": "s3:*", "Resource": [arn, f"{arn}/*"], "Condition": {"Bool": {"aws:SecureTransport": "false"}}}]})))
if modal_workspace:
    modal_oidc = aws.iam.OpenIdConnectProvider("modal-oidc", url="https://oidc.modal.com", client_id_lists=["oidc.modal.com"], tags=tags)
    modal_trainer_role = aws.iam.Role(
        "modal-trainer-role",
        name=f"{prefix}-modal-trainer",
        max_session_duration=3600,
        assume_role_policy=modal_oidc.arn.apply(lambda arn: json.dumps(policies.oidc_web_identity_trust(arn, "oidc.modal.com", "oidc.modal.com", f"modal:workspace_id:{modal_workspace}:environment_name:main:app_name:{prefix}-triage-finetune:*"))),
        tags=tags,
    )
    aws.iam.RolePolicy("modal-trainer-permissions", role=modal_trainer_role.id, policy=models_bucket.arn.apply(lambda arn: json.dumps(policies.modal_trainer_policy(arn))))
if baseten_oidc_subject:
    baseten_oidc = aws.iam.OpenIdConnectProvider("baseten-oidc", url="https://oidc.baseten.co", client_id_lists=["oidc.baseten.co"], tags=tags)
    baseten_weights_role = aws.iam.Role(
        "baseten-weights-role",
        name=f"{prefix}-baseten-weights",
        assume_role_policy=baseten_oidc.arn.apply(lambda arn: json.dumps(policies.oidc_web_identity_trust(arn, "oidc.baseten.co", "oidc.baseten.co", baseten_oidc_subject))),
        tags=tags,
    )
    aws.iam.RolePolicy("baseten-weights-permissions", role=baseten_weights_role.id, policy=models_bucket.arn.apply(lambda arn: json.dumps(policies.baseten_weights_policy(arn))))

bedrock_import_role = None
if models_bucket is not None and config.get_bool("enableBedrockImport"):
    # Bedrock Custom Model Import serves the same merged weights serverlessly (scale to zero, billed in 5-minute windows).
    bedrock_import_role = aws.iam.Role("bedrock-import-role", name=f"{prefix}-bedrock-import", assume_role_policy=json.dumps(policies.bedrock_import_trust(account_id, region, partition)), tags=tags)
    aws.iam.RolePolicy("bedrock-import-permissions", role=bedrock_import_role.id, policy=models_bucket.arn.apply(lambda arn: json.dumps(policies.bedrock_import_policy(arn, account_id))))
# --------------------------------------------------------------------------- CloudWatch Omni experiments (release gate)
experiments_log_group = f"/aws/cloudwatch/experiments/{prefix}-release-gate"
experiments_role = aws.iam.Role("experiments-role", name=f"{prefix}-experiments", assume_role_policy=json.dumps(policies.experiments_trust(account_id, region, partition)), tags=tags)
aws.iam.RolePolicy(
    "experiments-permissions",
    role=experiments_role.id,
    policy=(runtime.agent_runtime_arn if runtime is not None else pulumi.Output.from_input("")).apply(
        lambda arn: json.dumps(policies.experiments_policy(partition=partition, region=region, account_id=account_id, results_log_group=experiments_log_group, runtime_arn=arn or None), sort_keys=True)
    ),
)
aws.cloudwatch.LogGroup("experiments-results", name=experiments_log_group, retention_in_days=log_retention, tags=tags)

# --------------------------------------------------------------------------- dashboard
dashboard = aws.cloudwatch.Dashboard("unit-economics-dashboard", dashboard_name=f"{prefix}-unit-economics", dashboard_body=json.dumps(dashboard_body(region=region, namespace="Agentic/UnitEconomics", log_group=f"/aws/module13/{label}/unit-economics", service_name=f"{runtime_name}.DEFAULT" if runtime is not None else None)))

# --------------------------------------------------------------------------- outputs
pulumi.export("project", PROJECT)
pulumi.export("stack", pulumi.get_stack())
pulumi.export("accountId", account_id)
pulumi.export("region", region)
pulumi.export("workloadTag", workload)
pulumi.export("resourcePrefix", prefix)
pulumi.export("dataBucketName", data_bucket.bucket)
pulumi.export("invocationLogPrefix", INVOCATION_LOG_PREFIX)
pulumi.export("analyticsDatabase", analytics_db.name)
pulumi.export("athenaWorkgroup", athena_workgroup.name)
pulumi.export("unitLogGroupName", unit_log_group.name)
pulumi.export("profileArns", profile_arns)
pulumi.export("gatewayId", gateway.gateway_id)
pulumi.export("gatewayArn", gateway.gateway_arn)
pulumi.export("gatewayUrl", gateway.gateway_url)
pulumi.export("gatewayTargets", ["bedrock"] + (["baseten"] if baseten_target else []))
pulumi.export("basetenModels", baseten_models)
pulumi.export("basetenSecretArn", baseten_secret.arn if baseten_secret else "")
pulumi.export("triageTransport", triage_transport)
pulumi.export("imageBuildProject", build_project.name)
pulumi.export("imageRepositoryUrl", repository.repository_url)
pulumi.export("imageRepositoryName", repository.name)
pulumi.export("imageTag", image_tag)
pulumi.export("runtimeRoleArn", runtime_role.arn)
pulumi.export("runtimeArn", runtime.agent_runtime_arn if runtime else "")
pulumi.export("runtimeName", runtime_name)
pulumi.export("runtimeId", runtime.agent_runtime_id if runtime else "")
pulumi.export("onlineEvaluationConfigId", online_eval.online_evaluation_config_id if online_eval else "")
pulumi.export("feedFunctionName", feed_function.name)
pulumi.export("seederFunctionName", seeder.name if seeder else "")
pulumi.export("seedSchedule", seed_schedule)
pulumi.export("dashboardName", dashboard.dashboard_name)
pulumi.export("finoutReadRoleArn", finout_role.arn if finout_role else "")
pulumi.export("modelsBucketName", models_bucket.bucket if models_bucket else "")
pulumi.export("modalTrainerRoleArn", modal_trainer_role.arn if modal_trainer_role else "")
pulumi.export("basetenWeightsRoleArn", baseten_weights_role.arn if baseten_weights_role else "")
pulumi.export("tunedModelArn", tuned_model_arn)
pulumi.export("bedrockImportRoleArn", bedrock_import_role.arn if bedrock_import_role else "")
pulumi.export("experimentsRoleArn", experiments_role.arn)
pulumi.export("experimentsLogGroup", experiments_log_group)
pulumi.export("finopsTopicArn", finops_topic.arn if finops_topic else "")
pulumi.export("curBucketName", cur_bucket.bucket if cur_bucket else "")
