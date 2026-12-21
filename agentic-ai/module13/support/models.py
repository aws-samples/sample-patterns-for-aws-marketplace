# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Model clients: Bedrock Converse through Strands, and the Gateway Messages path.

Bedrock calls go through Strands ``BedrockModel`` with a ``RecordingClient``
around the boto3 client. The wrapper sees each raw Converse response, so the
per-call record keeps what Strands' usage drops: the cache-write split by
lifetime (``cacheDetails``), the request ID and the service latency.

Two details that cost real money when missed:

- With an application inference profile ARN as the model ID, Strands'
  ``CacheConfig(strategy="auto")`` cannot tell the model is Claude and sends no
  cache points at all. This harness sets ``strategy="anthropic"`` explicitly.
- ``requestMetadata`` is passed through ``additional_args``, so every Bedrock
  invocation log record carries the task ID, tenant and harness version. The
  keys (``use_case``, ``correlation_id``, ``run_id``) are what
  ``queries/athena/`` groups and joins by.
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from typing import Any, Callable

import boto3
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.config import Config
from strands.models import BedrockModel, CacheConfig

from .pricing import ModelCall, price_call

METADATA_VALUE = re.compile(r"[^A-Za-z0-9\s:_@$#=/+,.\-]")
CLIENT_CONFIG = Config(
    connect_timeout=5,
    read_timeout=120,
    retries={"mode": "adaptive", "total_max_attempts": 3},
    user_agent_extra="module13-optimization",
)


def request_metadata(**values: str) -> dict[str, str]:
    """Bedrock requestMetadata: at most 16 pairs, restricted characters, 256 characters per value."""
    clean = {}
    for key, value in values.items():
        if value is None:
            continue
        clean[key] = METADATA_VALUE.sub("-", str(value))[:256]
    return dict(list(clean.items())[:16])


class RecordingClient:
    """Wraps a bedrock-runtime client and records one ``ModelCall`` per Converse response."""

    def __init__(self, inner: Any, *, role: str, sink: list[ModelCall], pricing_model_id: str, transport: str = "bedrock-converse") -> None:
        self._inner = inner
        self._role = role
        self._sink = sink
        self._pricing_model_id = pricing_model_id
        self._transport = transport

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def converse(self, **request: Any) -> dict[str, Any]:
        started = time.monotonic()
        response = self._inner.converse(**request)
        elapsed = (time.monotonic() - started) * 1000
        self._sink.append(call_from_converse(self._role, request, response, elapsed, self._transport, self._pricing_model_id))
        return response


def call_from_converse(role: str, request: dict[str, Any], response: dict[str, Any], elapsed_ms: float, transport: str, pricing_model_id: str | None = None) -> ModelCall:
    usage = response.get("usage", {})
    details = usage.get("cacheDetails") or []
    write = int(usage.get("cacheWriteInputTokens", 0) or 0)
    write_1h = sum(int(d.get("inputTokens", 0)) for d in details if d.get("ttl") == "1h")
    model_id = str(request.get("modelId", ""))
    # An application inference profile ARN is not in the price table: price it as the model it copies.
    served = pricing_model_id if (pricing_model_id and model_id.startswith("arn:")) else model_id
    trace = response.get("trace") or {}
    if isinstance(trace, dict) and trace.get("promptRouter", {}).get("invokedModelId"):
        served = trace["promptRouter"]["invokedModelId"]
    call = ModelCall(
        role=role,
        provider="bedrock",
        model_id=model_id,
        transport=transport,
        input_tokens=int(usage.get("inputTokens", 0) or 0),
        output_tokens=int(usage.get("outputTokens", 0) or 0),
        cache_read_tokens=int(usage.get("cacheReadInputTokens", 0) or 0),
        cache_write_tokens=write,
        cache_write_1h_tokens=write_1h,
        ttl_split_estimated=bool(write) and not details,
        latency_ms=float((response.get("metrics") or {}).get("latencyMs", elapsed_ms)),
        served_model=served,
        extra={
            "request_id": (response.get("ResponseMetadata") or {}).get("RequestId"),
            "stop_reason": response.get("stopReason"),
            "service_tier": (response.get("serviceTier") or {}).get("type") if isinstance(response.get("serviceTier"), dict) else response.get("serviceTier"),
        },
    )
    return price_call(call)


def bedrock_model(
    *,
    model_id: str,
    pricing_model_id: str,
    role: str,
    sink: list[ModelCall],
    max_tokens: int,
    cache: dict[str, Any] | None,
    metadata: dict[str, str],
    session: boto3.Session | None,
    mock: bool,
) -> BedrockModel:
    """Build a Strands BedrockModel whose client records every call into ``sink``."""
    cache_config = None
    if cache:
        cache_config = CacheConfig(
            strategy="anthropic",
            ttl=cache.get("ttl"),
            system_prompt_ttl=cache.get("system_prompt_ttl") or False,
            tools_ttl=cache.get("tools_ttl") or False,
        )
    kwargs: dict[str, Any] = {
        "model_id": model_id,
        "max_tokens": max_tokens,
        "streaming": False,
        "additional_args": {"requestMetadata": metadata},
    }
    if cache_config is not None:
        kwargs["cache_config"] = cache_config
    if mock:
        model = BedrockModel(boto_session=boto3.Session(region_name="us-east-1", aws_access_key_id="mock", aws_secret_access_key="mock"), **kwargs)
        from .mock_model import FakeBedrockClient

        inner: Any = FakeBedrockClient(model_id=pricing_model_id)
    else:
        model = BedrockModel(boto_session=session or boto3.Session(), boto_client_config=CLIENT_CONFIG, **kwargs)
        inner = model.client
    model.client = RecordingClient(inner, role=role, sink=sink, pricing_model_id=pricing_model_id)
    return model


def _require_https(url: str) -> None:
    """Gateway and Baseten URLs come from stack outputs; refuse anything that is not https (no file:// or custom schemes)."""
    if not url.startswith("https://"):
        raise ValueError(f"refusing non-https URL: {url[:60]}")


# --------------------------------------------------------------------------- AgentCore Gateway, Messages API

GatewaySend = Callable[[dict[str, Any]], tuple[dict[str, Any], float]]


def gateway_sender(gateway_url: str, region: str, session: boto3.Session | None = None, timeout: float = 60.0) -> GatewaySend:
    """POST an Anthropic Messages body to ``<gateway>/inference/v1/messages``, signed with SigV4 for bedrock-agentcore."""
    base = gateway_url.rstrip("/")
    if base.endswith("/mcp"):
        base = base[: -len("/mcp")]
    url = f"{base}/inference/v1/messages"
    boto_session = session or boto3.Session()

    def send(body: dict[str, Any]) -> tuple[dict[str, Any], float]:
        data = json.dumps(body).encode("utf-8")
        credentials = boto_session.get_credentials().get_frozen_credentials()
        aws_request = AWSRequest(method="POST", url=url, data=data, headers={"Content-Type": "application/json"})
        SigV4Auth(credentials, "bedrock-agentcore", region).add_auth(aws_request)
        _require_https(url)
        request = urllib.request.Request(url, data=data, headers=dict(aws_request.headers), method="POST")
        started = time.monotonic()
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:  # nosec B310 # nosemgrep: dynamic-urllib-use-detected - https enforced by _require_https
                payload = json.loads(response.read())
        except urllib.error.HTTPError as error:
            detail = error.read()[:300].decode("utf-8", "replace")
            raise GatewayError(error.code, detail) from error
        return payload, (time.monotonic() - started) * 1000

    return send


def baseten_direct_sender(api_key_provider: Callable[[], str], endpoint: str = "https://inference.baseten.co", timeout: float = 60.0) -> GatewaySend:
    """The fallback path from the demo plan: call Baseten's Messages API directly, without the gateway."""
    url = endpoint.rstrip("/") + "/v1/messages"

    def send(body: dict[str, Any]) -> tuple[dict[str, Any], float]:
        payload = {k: v for k, v in body.items() if k != "anthropic_version"}
        data = json.dumps(payload).encode("utf-8")
        _require_https(url)
        request = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key_provider()}"}, method="POST")
        started = time.monotonic()
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:  # nosec B310 # nosemgrep: dynamic-urllib-use-detected - https enforced by _require_https
                result = json.loads(response.read())
        except urllib.error.HTTPError as error:
            raise GatewayError(error.code, error.read()[:300].decode("utf-8", "replace")) from error
        return result, (time.monotonic() - started) * 1000

    return send


class GatewayError(RuntimeError):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"gateway returned HTTP {status}: {detail}")
        self.status = status
        self.detail = detail


def messages_body(alias: str, system: str, user: str, max_tokens: int) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": alias,
        "max_tokens": max_tokens,
        "system": system,
        "messages": [{"role": "user", "content": user}],
    }
    version = os.environ.get("M13_GATEWAY_ANTHROPIC_VERSION", "bedrock-2023-05-31")
    if version:
        body["anthropic_version"] = version
    return body


def call_from_messages(role: str, alias: str, response: dict[str, Any], latency_ms: float, transport: str, baseten_models: tuple[str, ...]) -> ModelCall:
    usage = response.get("usage") or {}
    served = str(response.get("model") or alias)
    if served.startswith("bedrock-import/"):
        provider = "bedrock-import"
    else:
        provider = "baseten" if any(served == m or served.endswith(m) for m in baseten_models) or "/" in served else "bedrock"
    call = ModelCall(
        role=role,
        provider=provider,
        model_id=alias,
        transport=transport,
        input_tokens=int(usage.get("input_tokens", 0) or 0),
        output_tokens=int(usage.get("output_tokens", 0) or 0),
        cache_read_tokens=int(usage.get("cache_read_input_tokens", 0) or 0),
        cache_write_tokens=int(usage.get("cache_creation_input_tokens", 0) or 0),
        latency_ms=latency_ms,
        served_model=served,
        served_via_fallback=provider == "bedrock",
        gateway_invocations=1 if transport.startswith("gateway") else 0,
        extra={"stop_reason": response.get("stop_reason")},
    )
    if call.cache_read_tokens and provider == "baseten":
        # Anthropic-style usage counts cached tokens separately; Baseten's input count may already include them.
        call.extra["cache_accounting"] = "as_reported"
    return price_call(call)


def message_text(response: dict[str, Any]) -> str:
    parts = [block.get("text", "") for block in response.get("content", []) if block.get("type") == "text"]
    return "".join(parts).strip()
