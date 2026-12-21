# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Build a task ``Environment`` from environment variables (Runtime) or stack outputs (CLI)."""
from __future__ import annotations

import json
import os
from functools import lru_cache
from typing import Any, Mapping

import boto3

from .models import baseten_direct_sender, gateway_sender
from .task import Environment
from .unit_metrics import CloudWatchEmfWriter

ENV_KEYS = {
    "profile_arns": "M13_PROFILE_ARNS",
    "gateway_url": "M13_GATEWAY_URL",
    "unit_log_group": "M13_UNIT_LOG_GROUP",
    "baseten_models": "M13_BASETEN_MODELS",
    "triage_transport": "M13_TRIAGE_TRANSPORT",
    "baseten_secret_arn": "M13_BASETEN_SECRET_ARN",
    "task_bucket": "M13_TASK_BUCKET",
    "tuned_model_arn": "M13_TUNED_MODEL_ARN",
}


def settings_from_env(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    source = os.environ if env is None else env
    return {key: source.get(name, "") for key, name in ENV_KEYS.items()}


def settings_from_outputs(outputs: Mapping[str, Any]) -> dict[str, Any]:
    """The same settings from Pulumi stack outputs, for running tasks from a laptop against the deployed stack."""
    return {
        "profile_arns": json.dumps(outputs.get("profileArns") or {}),
        "gateway_url": outputs.get("gatewayUrl", ""),
        "unit_log_group": outputs.get("unitLogGroupName", ""),
        "baseten_models": ",".join(outputs.get("basetenModels") or []),
        "triage_transport": outputs.get("triageTransport", "gateway"),
        "baseten_secret_arn": outputs.get("basetenSecretArn", ""),
        "task_bucket": outputs.get("dataBucketName", ""),
        "tuned_model_arn": outputs.get("tunedModelArn", ""),
    }


@lru_cache(maxsize=4)
def _secret(arn: str, region: str) -> str:
    return boto3.client("secretsmanager", region_name=region).get_secret_value(SecretId=arn)["SecretString"]


def build_environment(
    settings: Mapping[str, Any],
    *,
    mode: str = "live",
    session: boto3.Session | None = None,
    region: str | None = None,
    run_id: str = "runtime",
    stream: str = "runtime",
    print_emf: bool = True,
) -> Environment:
    if mode == "mock":
        return Environment(mode="mock", run_id=run_id, print_emf=print_emf)
    session = session or boto3.Session(region_name=region)
    region = region or session.region_name or "us-east-1"
    models = tuple(m for m in str(settings.get("baseten_models") or "openai/gpt-oss-120b").split(",") if m)
    send = None
    transport = "gateway-messages"
    if settings.get("triage_transport") == "direct" and settings.get("baseten_secret_arn"):
        arn = str(settings["baseten_secret_arn"])
        send = baseten_direct_sender(lambda: _secret(arn, region))
        transport = "baseten-direct"
    elif settings.get("gateway_url"):
        send = gateway_sender(str(settings["gateway_url"]), region, session)
    writer = None
    if settings.get("unit_log_group"):
        writer = CloudWatchEmfWriter(session.client("logs", region_name=region), str(settings["unit_log_group"]), stream)
    profile_arns = json.loads(settings.get("profile_arns") or "{}")
    decision_send = None
    if settings.get("baseten_secret_arn"):
        from .decision import sender as decision_sender

        key_arn = str(settings["baseten_secret_arn"])
        decision_send = decision_sender(lambda: _secret(key_arn, region))
    tuned_send = None
    if settings.get("tuned_model_arn"):
        from ..finetune.bedrock_import import messages_sender

        tuned_send = messages_sender(session.client("bedrock-runtime", region_name=region), str(settings["tuned_model_arn"]), "bedrock-import/m13-triage-qwen3-4b")
    return Environment(
        mode="live",
        session=session,
        profile_arns=profile_arns,
        gateway_send=send,
        gateway_transport=transport,
        tuned_send=tuned_send,
        decision_send=decision_send,
        baseten_models=models,
        emf_writer=writer,
        print_emf=print_emf,
        run_id=run_id,
    )
