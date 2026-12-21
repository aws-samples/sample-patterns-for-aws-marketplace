# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""IAM policy documents for the Module 13 stack, as plain functions so tests can check them offline."""
from __future__ import annotations

from typing import Any


def statement(sid: str, actions: list[str] | str, resources: list[str] | str, condition: dict[str, Any] | None = None) -> dict[str, Any]:
    value: dict[str, Any] = {"Sid": sid, "Effect": "Allow", "Action": actions, "Resource": resources}
    if condition:
        value["Condition"] = condition
    return value


def document(statements: list[dict[str, Any]]) -> dict[str, Any]:
    return {"Version": "2012-10-17", "Statement": statements}


def service_trust(service: str, account_id: str, source_arn: str | None = None) -> dict[str, Any]:
    condition: dict[str, Any] = {"StringEquals": {"aws:SourceAccount": account_id}}
    if source_arn:
        condition["ArnLike"] = {"aws:SourceArn": source_arn}
    return document([{"Effect": "Allow", "Principal": {"Service": service}, "Action": "sts:AssumeRole", "Condition": condition}])


def bedrock_invoke_statements(sid: str, partition: str, region: str, account_id: str, profile_arns: list[str], base_models: list[str]) -> list[dict[str, Any]]:
    """Invoke the inference profiles, and the foundation models behind them only through one of those profiles."""
    resources = bedrock_model_resources(partition, region, account_id, profile_arns, base_models)
    profiles = [r for r in resources if ":inference-profile/" in r or ":application-inference-profile/" in r]
    models = [r for r in resources if ":foundation-model/" in r]
    actions = ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"]
    if not profiles:
        return []
    out = [statement(f"{sid}Profiles", actions, profiles)]
    if models:
        out.append(statement(f"{sid}ModelsViaProfiles", actions, models, {"StringLike": {"bedrock:InferenceProfileArn": profiles}}))
    return out


def bedrock_model_resources(partition: str, region: str, account_id: str, profile_arns: list[str], base_models: list[str]) -> list[str]:
    """The application inference profiles, the system profiles they copy, and the foundation models behind them.

    A US cross-Region profile can route to us-east-1, us-east-2 and us-west-2, so
    the foundation model is allowed in each of those Regions, but only through a
    profile (the condition is added by the caller's statement).
    """
    resources = list(profile_arns)
    for model in base_models:
        resources.append(f"arn:{partition}:bedrock:{region}:{account_id}:inference-profile/{model}")
        bare = model.split(".", 1)[1] if model.startswith(("us.", "global.")) else model
        if model.startswith("global."):
            # Global cross-Region inference: the model in the source Region and the Region-less global model resource.
            resources += [f"arn:{partition}:bedrock:{region}::foundation-model/{bare}", f"arn:{partition}:bedrock:::foundation-model/{bare}"]
            continue
        for r in ("us-east-1", "us-east-2", "us-west-2"):
            resources.append(f"arn:{partition}:bedrock:{r}::foundation-model/{bare}")
    return list(dict.fromkeys(resources))


def runtime_policy(*, partition: str, region: str, account_id: str, profile_arns: list[str], base_models: list[str], gateway_arn: str, data_bucket_arn: str, unit_log_group_arn: str, runtime_name: str, baseten_secret_arn: str | None, tuned_model_arn: str | None = None) -> dict[str, Any]:
    statements = [
        *bedrock_invoke_statements("InvokeModels", partition, region, account_id, profile_arns, base_models),
        statement("InvokeModule13Gateway", "bedrock-agentcore:InvokeGateway", gateway_arn),
        statement("WriteTaskRecords", "s3:PutObject", f"{data_bucket_arn}/tasks/*"),
        statement("WriteUnitEconomics", ["logs:CreateLogStream", "logs:PutLogEvents"], f"{unit_log_group_arn}:*"),
        statement("EcrAuth", "ecr:GetAuthorizationToken", "*"),
        statement(
            "RuntimeServiceLogs",
            ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:DescribeLogStreams", "logs:PutLogEvents", "logs:PutResourcePolicy"],
            [
                f"arn:{partition}:logs:{region}:{account_id}:log-group:/aws/bedrock-agentcore/runtimes/{runtime_name}-*",
                f"arn:{partition}:logs:{region}:{account_id}:log-group:/aws/bedrock-agentcore/runtimes/{runtime_name}-*:*",
            ],
        ),
        # AgentCore Observability (ADOT): spans through X-Ray into Transaction Search, and service metrics.
        statement("ObservabilityLogGroups", "logs:DescribeLogGroups", f"arn:{partition}:logs:{region}:{account_id}:log-group:*"),
        statement("ObservabilityTraces", ["xray:PutTraceSegments", "xray:PutTelemetryRecords", "xray:GetSamplingRules", "xray:GetSamplingTargets"], "*"),
        statement("ObservabilityMetrics", "cloudwatch:PutMetricData", "*", {"StringEquals": {"cloudwatch:namespace": "bedrock-agentcore"}}),
    ]
    if baseten_secret_arn:
        statements.append(statement("BasetenApiKey", "secretsmanager:GetSecretValue", baseten_secret_arn))
    if tuned_model_arn:
        statements.append(statement("InvokeTunedTriageModel", "bedrock:InvokeModel", tuned_model_arn))
    return document(statements)


def gateway_policy(*, partition: str, region: str, account_id: str, base_models: list[str], api_key_provider_arn: str | None, api_key_secret_arns: list[str]) -> dict[str, Any]:
    statements = [
        *bedrock_invoke_statements("BedrockTargetInvoke", partition, region, account_id, [], base_models),
    ]
    if api_key_provider_arn:
        statements += [
            statement(
                "WorkloadToken",
                "bedrock-agentcore:GetWorkloadAccessToken",
                [
                    f"arn:{partition}:bedrock-agentcore:{region}:{account_id}:workload-identity-directory/default",
                    f"arn:{partition}:bedrock-agentcore:{region}:{account_id}:workload-identity-directory/default/workload-identity/*",
                ],
            ),
            statement(
                "BasetenApiKey",
                "bedrock-agentcore:GetResourceApiKey",
                [
                    f"arn:{partition}:bedrock-agentcore:{region}:{account_id}:token-vault/default",
                    api_key_provider_arn,
                    f"arn:{partition}:bedrock-agentcore:{region}:{account_id}:workload-identity-directory/default",
                    f"arn:{partition}:bedrock-agentcore:{region}:{account_id}:workload-identity-directory/default/workload-identity/*",
                ],
            ),
        ]
        if api_key_secret_arns:
            statements.append(statement("BasetenApiKeySecret", "secretsmanager:GetSecretValue", api_key_secret_arns))
    return document(statements)


def feed_policy(*, data_bucket_arn: str, log_group_arn: str, baseten_secret_arn: str | None) -> dict[str, Any]:
    statements = [
        statement("ListTaskRecords", "s3:ListBucket", data_bucket_arn, {"StringLike": {"s3:prefix": ["tasks/*"]}}),
        statement("ReadTaskRecords", "s3:GetObject", f"{data_bucket_arn}/tasks/*"),
        statement("WriteFinoutFiles", "s3:PutObject", f"{data_bucket_arn}/finout/*"),
        statement("FeedLogs", ["logs:CreateLogStream", "logs:PutLogEvents"], f"{log_group_arn}:*"),
    ]
    if baseten_secret_arn:
        statements.append(statement("BasetenBilling", "secretsmanager:GetSecretValue", baseten_secret_arn))
    return document(statements)


def data_bucket_policy(data_bucket_arn: str, *, account_id: str, region: str, log_prefix: str) -> dict[str, Any]:
    """TLS only, plus Bedrock invocation-log delivery to one prefix, from this account and Region only."""
    return {
        "Version": "2012-10-17",
        "Statement": [
            {"Sid": "DenyInsecureTransport", "Effect": "Deny", "Principal": "*", "Action": "s3:*", "Resource": [data_bucket_arn, f"{data_bucket_arn}/*"], "Condition": {"Bool": {"aws:SecureTransport": "false"}}},
            {
                "Sid": "BedrockInvocationLogDelivery",
                "Effect": "Allow",
                "Principal": {"Service": "bedrock.amazonaws.com"},
                "Action": "s3:PutObject",
                "Resource": f"{data_bucket_arn}/{log_prefix}/AWSLogs/{account_id}/BedrockModelInvocationLogs/*",
                "Condition": {"StringEquals": {"aws:SourceAccount": account_id}, "ArnLike": {"aws:SourceArn": f"arn:aws:bedrock:{region}:{account_id}:*"}},
            },
        ],
    }


def finout_read_policy(data_bucket_arn: str, cur_bucket_arn: str | None = None) -> dict[str, Any]:
    """Narrower than Finout's documented example: read-only, the finout/ prefix of the data bucket, and the CUR bucket."""
    statements = [
        statement("FinoutListFeed", "s3:ListBucket", data_bucket_arn, {"StringLike": {"s3:prefix": ["finout/*", "finout"]}}),
        statement("FinoutReadFeed", ["s3:GetObject"], f"{data_bucket_arn}/finout/*"),
        statement("FinoutBucketLocation", "s3:GetBucketLocation", data_bucket_arn),
        statement("FinoutTagKeys", "tag:GetTagKeys", "*"),
    ]
    if cur_bucket_arn:
        statements += [
            statement("FinoutListCur", "s3:ListBucket", cur_bucket_arn, {"StringLike": {"s3:prefix": ["cur2/*", "cur2"]}}),
            statement("FinoutCurLocation", "s3:GetBucketLocation", cur_bucket_arn),
            statement("FinoutReadCur", "s3:GetObject", f"{cur_bucket_arn}/cur2/*"),
        ]
    return document(statements)


def finout_trust(principal_arn: str, external_id: str) -> dict[str, Any]:
    ids = [x.strip() for x in external_id.split(",") if x.strip()]
    return document([{"Effect": "Allow", "Principal": {"AWS": principal_arn}, "Action": "sts:AssumeRole", "Condition": {"StringEquals": {"sts:ExternalId": ids if len(ids) > 1 else ids[0]}}}])


EVALUATORS = ("Builtin.GoalSuccessRate", "Builtin.Correctness", "Builtin.Helpfulness", "Builtin.InstructionFollowing", "Builtin.ToolSelectionAccuracy")


def evaluation_trust(account_id: str, region: str, partition: str = "aws") -> dict[str, Any]:
    return document(
        [
            {
                "Effect": "Allow",
                "Principal": {"Service": "bedrock-agentcore.amazonaws.com"},
                "Action": "sts:AssumeRole",
                "Condition": {
                    "StringEquals": {"aws:SourceAccount": account_id, "aws:ResourceAccount": account_id},
                    "ArnLike": {"aws:SourceArn": [f"arn:{partition}:bedrock-agentcore:{region}:{account_id}:evaluator/*", f"arn:{partition}:bedrock-agentcore:{region}:{account_id}:online-evaluation-config/*"]},
                },
            }
        ]
    )


def evaluation_policy(*, partition: str, region: str, account_id: str, runtime_log_group: str) -> dict[str, Any]:
    """AgentCore Evaluations service role (devguide, Evaluations prerequisites), with the index policy also on the Runtime's own log group."""
    base = f"arn:{partition}:logs:{region}:{account_id}:log-group"
    return document(
        [
            statement("DescribeLogGroups", "logs:DescribeLogGroups", "*"),  # no resource type in the Service Authorization Reference
            statement("ReadTraces", ["logs:StartQuery", "logs:GetQueryResults"], [f"{base}:aws/spans", f"{base}:aws/spans:*", f"{base}:{runtime_log_group}", f"{base}:{runtime_log_group}:*"]),
            statement("WriteResults", ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"], f"{base}:/aws/bedrock-agentcore/evaluations/*"),
            statement("IndexSpans", ["logs:DescribeIndexPolicies", "logs:PutIndexPolicy"], [f"{base}:aws/spans", f"{base}:aws/spans:*", f"{base}:{runtime_log_group}", f"{base}:{runtime_log_group}:*"]),
            # No bedrock:InvokeModel: built-in evaluators run on service-managed capacity (Online evaluations, "Permissions for custom evaluators").
        ]
    )


def seeder_policy(*, runtime_arn: str, log_group_arn: str) -> dict[str, Any]:
    return document(
        [
            statement("InvokeRuntime", ["bedrock-agentcore:InvokeAgentRuntime", "bedrock-agentcore:StopRuntimeSession"], [runtime_arn, f"{runtime_arn}/*"]),
            statement("SeederLogs", ["logs:CreateLogStream", "logs:PutLogEvents"], f"{log_group_arn}:*"),
        ]
    )


def experiments_trust(account_id: str, region: str, partition: str = "aws") -> dict[str, Any]:
    """CloudWatch Omni experiments assume this role (confused-deputy conditions on account and experiment ARN)."""
    return document([{
        "Effect": "Allow",
        "Principal": {"Service": "cloudwatch.amazonaws.com"},
        "Action": "sts:AssumeRole",
        "Condition": {"StringEquals": {"aws:SourceAccount": account_id}, "ArnLike": {"aws:SourceArn": f"arn:{partition}:cloudwatch:{region}:{account_id}:experiment/*"}},
    }])


def experiments_policy(*, partition: str, region: str, account_id: str, results_log_group: str, runtime_arn: str | None) -> dict[str, Any]:
    """Narrower than the role CloudWatch Omni creates: runs here report results from our own code (no hosted
    batch evaluation, no trace stats), so the role only writes run records and reads the target runtime."""
    group = f"arn:{partition}:logs:{region}:{account_id}:log-group:{results_log_group}"
    statements = [
        statement("ResultsLogs", ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"], [group, f"{group}:*"]),
        statement("DescribeLogGroups", "logs:DescribeLogGroups", "*"),
    ]
    if runtime_arn:
        statements.append(statement("ReadTargetRuntime", ["bedrock-agentcore:GetAgentRuntime", "bedrock-agentcore:GetAgentRuntimeEndpoint"], [runtime_arn, f"{runtime_arn}/runtime-endpoint/*"]))
    return document(statements)


def oidc_web_identity_trust(provider_arn: str, issuer_host: str, audience: str, subject_pattern: str) -> dict[str, Any]:
    """A role that only tokens from one OIDC issuer, for one audience and matching subject, can assume."""
    return document([{
        "Effect": "Allow",
        "Principal": {"Federated": provider_arn},
        "Action": "sts:AssumeRoleWithWebIdentity",
        "Condition": {"StringEquals": {f"{issuer_host}:aud": audience}, "StringLike": {f"{issuer_host}:sub": subject_pattern}},
    }])


def modal_trainer_policy(bucket_arn: str) -> dict[str, Any]:
    """Read the training data, write the fine-tuned weights and reports. Nothing else in the account."""
    return document([
        statement("ListFinetunePrefixes", "s3:ListBucket", bucket_arn, {"StringLike": {"s3:prefix": ["finetune/*", "finetune"]}}),
        statement("ReadTrainingData", "s3:GetObject", f"{bucket_arn}/finetune/*"),
        statement("WriteModels", ["s3:PutObject", "s3:GetObject", "s3:AbortMultipartUpload"], f"{bucket_arn}/models/*"),
    ])


def bedrock_import_trust(account_id: str, region: str, partition: str) -> dict[str, Any]:
    """Bedrock assumes the role only for this account's model import jobs (confused-deputy guard)."""
    return document([{
        "Sid": "BedrockModelImport",
        "Effect": "Allow",
        "Principal": {"Service": "bedrock.amazonaws.com"},
        "Action": "sts:AssumeRole",
        "Condition": {"StringEquals": {"aws:SourceAccount": account_id}, "ArnLike": {"aws:SourceArn": f"arn:{partition}:bedrock:{region}:{account_id}:model-import-job/*"}},
    }])


def bedrock_import_policy(bucket_arn: str, account_id: str) -> dict[str, Any]:
    """Custom Model Import reads the Bedrock copy of the weights: models/*-bedrock/ only."""
    return document([
        statement("ListBedrockWeights", "s3:ListBucket", bucket_arn, {"StringLike": {"s3:prefix": ["models/*-bedrock/*", "models/*-bedrock"]}, "StringEquals": {"aws:ResourceAccount": account_id}}),
        statement("ReadBedrockWeights", "s3:GetObject", f"{bucket_arn}/models/*-bedrock/*", {"StringEquals": {"aws:ResourceAccount": account_id}}),
    ])


def baseten_weights_policy(bucket_arn: str) -> dict[str, Any]:
    """Baseten mirrors the fine-tuned weights: list and read models/ only."""
    return document([
        statement("ListModels", "s3:ListBucket", bucket_arn, {"StringLike": {"s3:prefix": ["models/*", "models"]}}),
        statement("ReadModels", "s3:GetObject", f"{bucket_arn}/models/*"),
    ])
