# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Baseten dedicated deployment of the Modal-trained triage model.

The Truss config is rendered at deploy time from the stack outputs, so nothing
account-specific is committed. Baseten mirrors the merged weights from the
stack's models bucket with AWS OIDC (role ``<prefix>-baseten-weights``, read-only
on ``models/*``) and serves them with vLLM, which exposes both
``/v1/chat/completions`` and the Anthropic-style ``/v1/messages`` the Gateway
already speaks.

Cost control: min 0 replicas, max 1, scale-down after 300 s idle, and
``deactivate`` after every session (a deactivated deployment costs nothing and
answers 4xx, so the Gateway rule falls back to Bedrock).
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from typing import Any

MODEL_NAME = "m13-triage-qwen3-4b"
SERVED_PREFIX = "m13/triage-ft"
VLLM_IMAGE = "vllm/vllm-openai:v0.34.0"
DEFAULT_INSTANCE = "L4:4x16"
INSTANCE_USD_PER_MINUTE = {"L4:4x16": 0.01414, "T4x4x16": 0.01052}


def served_name(model_version: str) -> str:
    return f"{SERVED_PREFIX}-{model_version}"


def render_config(*, bucket: str, model_version: str, role_arn: str, region: str = "us-east-1") -> str:
    served = served_name(model_version)
    config = {
        "model_name": MODEL_NAME,
        "description": "Module 13 triage classifier: Qwen3-4B-Instruct-2507 LoRA-tuned on Modal (synthetic tickets), merged",
        "model_metadata": {"tags": ["openai-compatible"], "example_model_input": {"model": served, "max_tokens": 64, "messages": [{"role": "user", "content": "I was charged twice this month."}]}},
        "base_image": {"image": VLLM_IMAGE},
        "docker_server": {
            "start_command": f"vllm serve /models/triage --served-model-name {served} --host 0.0.0.0 --port 8000 --max-model-len 4096 --enable-prefix-caching --gpu-memory-utilization 0.90",
            "readiness_endpoint": "/health",
            "liveness_endpoint": "/health",
            "predict_endpoint": "/v1/chat/completions",
            "server_port": 8000,
        },
        "weights": [{
            "source": f"s3://{bucket}/models/triage-qwen3-4b/{model_version}",
            "mount_location": "/models/triage",
            "allow_patterns": ["*.json", "*.safetensors", "*.txt", "*.jinja"],
            "auth": {"auth_method": "AWS_OIDC", "aws_oidc_role_arn": role_arn, "aws_oidc_region": region},
        }],
        "resources": {"accelerator": "L4", "cpu": "4", "memory": "16Gi", "use_gpu": True},  # = instance L4:4x16
        "runtime": {"predict_concurrency": 64, "health_checks": {"restart_threshold_seconds": 600, "stop_traffic_threshold_seconds": 120}},
    }
    # JSON is valid YAML; it keeps this module free of a YAML dependency.
    return json.dumps(config, indent=2) + "\n"


def write_config(directory: str, **kwargs: Any) -> str:
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, "config.yaml")
    with open(path, "w") as fh:
        fh.write(render_config(**kwargs))
    return path


def _cli() -> str:
    path = shutil.which("baseten")
    if not path:
        raise RuntimeError("the Baseten CLI is not on PATH (https://docs.baseten.co/reference/cli/baseten/overview#install), then run `baseten auth login`")
    return path


def run(args: list[str], *, check: bool = True) -> Any:
    proc = subprocess.run([_cli(), *args, "--output", "json"], capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise RuntimeError(f"baseten {' '.join(args)} failed: {proc.stderr.strip() or proc.stdout.strip()}")
    out = proc.stdout.strip()
    if not out:
        return {}
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return [json.loads(line) for line in out.splitlines() if line.strip().startswith("{")] or {"text": out}


def push(directory: str, *, instance_type: str = DEFAULT_INSTANCE, deployment_name: str | None = None, wait: bool = True) -> Any:
    # Baseten only accepts instance and autoscaling settings on a push into an environment.
    args = ["model", "push", "--dir", directory, "--environment", "production", "--instance-type", instance_type, "--min-replica", "0", "--max-replica", "1", "--scale-down-delay", "300", "--concurrency-target", "32"]
    if deployment_name:
        args += ["--deployment-name", deployment_name]
    if wait:
        args += ["--wait", "--deploy-timeout", "45m"]
    return run(args)


def find_model() -> dict[str, Any] | None:
    listing = run(["model", "list"])
    models = listing.get("models", listing) if isinstance(listing, dict) else listing
    for m in models or []:
        if isinstance(m, dict) and m.get("name") == MODEL_NAME:
            return m
    return None


def deployments(model_id: str) -> list[dict[str, Any]]:
    listing = run(["model", "deployment", "list", "--model-id", model_id])
    items = listing.get("deployments", listing) if isinstance(listing, dict) else listing
    return [d for d in items or [] if isinstance(d, dict)]


def endpoint(model_id: str, deployment_id: str | None = None) -> str:
    """Host plus path prefix the Gateway target uses (vLLM paths are appended)."""
    base = f"https://model-{model_id}.api.baseten.co"
    return f"{base}/deployment/{deployment_id}/sync" if deployment_id else f"{base}/environments/production/sync"
