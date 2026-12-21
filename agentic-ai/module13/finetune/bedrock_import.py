# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Serve the Modal-trained triage model on Amazon Bedrock with Custom Model Import.

Serverless: no instances, scale to zero after 5 minutes without calls, billed per
Custom Model Unit (CMU) per minute in 5-minute windows from the first call, plus
monthly storage per CMU. Import itself is free.

``prepare`` copies the merged weights (server-side, inside the models bucket) to
``models/triage-qwen3-4b/<version>-bedrock/`` with ``config.json`` capped to a
short context. Qwen3-4B-Instruct-2507 declares 256K tokens, and Bedrock sizes
CMUs partly from context length; triage prompts are under 1K tokens.
The import role reads only ``models/*-bedrock/``.

Qwen3 imports support InvokeModel only (no Converse); the request and response
use the OpenAI Chat Completions schema.
"""
from __future__ import annotations

import json
import time
from typing import Any

SOURCE_PREFIX = "models/triage-qwen3-4b"
CONTEXT_TOKENS = 8192
COPY_SUFFIXES = (".safetensors", ".json", ".txt", ".jinja")
SKIP_FILES = {"m13_report.json"}
USD_PER_CMU_MINUTE = 0.0785  # us-east-1, Bedrock pricing page example (2 CMU = $0.1570/min)
USD_PER_CMU_MONTH_STORAGE = 1.95


def model_name(prefix: str, version: str) -> str:
    return f"{prefix}-triage-qwen3-4b-{version}"


def bedrock_prefix(version: str) -> str:
    return f"{SOURCE_PREFIX}/{version}-bedrock"


def capped_config(raw: dict[str, Any], context_tokens: int = CONTEXT_TOKENS) -> dict[str, Any]:
    config = dict(raw)
    config["max_position_embeddings"] = min(int(config.get("max_position_embeddings") or context_tokens), context_tokens)
    if "torch_dtype" not in config and "dtype" in config:
        config["torch_dtype"] = config["dtype"]  # newer transformers write "dtype"; older loaders read torch_dtype
    return config


def prepare(s3, bucket: str, version: str, context_tokens: int = CONTEXT_TOKENS) -> list[str]:
    src = f"{SOURCE_PREFIX}/{version}/"
    dst = bedrock_prefix(version) + "/"
    keys = [o["Key"] for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=src) for o in page.get("Contents", [])]
    copied = []
    for key in keys:
        name = key[len(src):]
        if "/" in name or name in SKIP_FILES or not name.endswith(COPY_SUFFIXES):
            continue
        if name == "config.json":
            raw = json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read())
            s3.put_object(Bucket=bucket, Key=dst + name, Body=json.dumps(capped_config(raw, context_tokens), indent=2).encode(), ContentType="application/json")
        else:
            s3.copy({"Bucket": bucket, "Key": key}, bucket, dst + name)
        copied.append(name)
    if "config.json" not in copied or not any(n.endswith(".safetensors") for n in copied):
        raise RuntimeError(f"s3://{bucket}/{src} has no merged model (config.json plus safetensors)")
    return sorted(copied)


def start(bedrock, *, bucket: str, version: str, role_arn: str, prefix: str, tags: dict[str, str]) -> str:
    name = model_name(prefix, version)
    job = bedrock.create_model_import_job(
        jobName=f"{name}-{int(time.time())}",
        importedModelName=name,
        roleArn=role_arn,
        modelDataSource={"s3DataSource": {"s3Uri": f"s3://{bucket}/{bedrock_prefix(version)}/"}},
        jobTags=[{"key": k, "value": v} for k, v in tags.items()],
        importedModelTags=[{"key": k, "value": v} for k, v in tags.items()],
    )
    return job["jobArn"]


def wait(bedrock, job_arn: str, poll_s: int = 30, timeout_s: int = 3600) -> dict[str, Any]:
    deadline = time.time() + timeout_s
    while True:
        job = bedrock.get_model_import_job(jobIdentifier=job_arn)
        if job["status"] in ("Completed", "Failed") or time.time() > deadline:
            return job
        time.sleep(poll_s)


def find(bedrock, prefix: str, version: str) -> dict[str, Any] | None:
    name = model_name(prefix, version)
    for m in bedrock.list_imported_models(nameContains=name).get("modelSummaries", []):
        if m["modelName"] == name:
            return bedrock.get_imported_model(modelIdentifier=m["modelArn"])
    return None


def chat_body(system: str, user: str, max_tokens: int) -> dict[str, Any]:
    return {"messages": [{"role": "system", "content": system}, {"role": "user", "content": user}], "max_tokens": max_tokens, "temperature": 0}


def invoke(runtime, model_arn: str, system: str, user: str, max_tokens: int = 64, retries: int = 8) -> tuple[dict[str, Any], float]:
    """One call; retries ModelNotReadyException while a copy cold-starts. Returns (response, seconds)."""
    started = time.time()
    for attempt in range(retries + 1):
        try:
            resp = runtime.invoke_model(modelId=model_arn, body=json.dumps(chat_body(system, user, max_tokens)), contentType="application/json", accept="application/json")
            return json.loads(resp["body"].read()), time.time() - started
        except runtime.exceptions.ModelNotReadyException:
            if attempt == retries:
                raise
            time.sleep(min(10 * (attempt + 1), 30))
    raise AssertionError("unreachable")


def message_text(response: dict[str, Any]) -> str:
    choices = response.get("choices") or []
    return (choices[0].get("message", {}).get("content") or "") if choices else ""


def to_messages_response(chat: dict[str, Any], served: str) -> dict[str, Any]:
    """OpenAI Chat Completions response -> the Anthropic Messages shape the rest of the module reads."""
    usage = chat.get("usage") or {}
    choice = (chat.get("choices") or [{}])[0]
    return {
        "model": served,
        "content": [{"type": "text", "text": message_text(chat)}],
        "stop_reason": {"stop": "end_turn", "length": "max_tokens"}.get(choice.get("finish_reason"), choice.get("finish_reason")),
        "usage": {"input_tokens": int(usage.get("prompt_tokens", 0) or 0), "output_tokens": int(usage.get("completion_tokens", 0) or 0)},
    }


def messages_sender(runtime, model_arn: str, served: str):
    """A GatewaySend for an imported model: takes a Messages body, calls InvokeModel, returns (Messages-shaped response, ms)."""
    def send(body: dict[str, Any]) -> tuple[dict[str, Any], float]:
        user = body["messages"][-1]["content"]
        if isinstance(user, list):
            user = "".join(part.get("text", "") for part in user if isinstance(part, dict))
        chat, seconds = invoke(runtime, model_arn, body.get("system", ""), user, int(body.get("max_tokens", 64)))
        return to_messages_response(chat, served), seconds * 1000
    return send
