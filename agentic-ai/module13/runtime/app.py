# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Module 13 AgentCore Runtime application: one support task per invocation.

POST /invocations with
  {"harness": "v2-cached", "tenant_id": "northwind-health", "ticket_id": "T-BILL-DUP",
   "customer_index": 0, "run_id": "demo", "model_backend": "bedrock" | "stand-in",
   "budget_override": {"max_turns": 6}}
returns the task's unit-economics record. ``model_backend: stand-in`` runs the
deterministic stand-in model (no Bedrock or Baseten calls) inside the same
Runtime; the demo uses it for the runaway scenario and the guide's
"everything except the model" load-test layer.

The task record is also written to S3 (``tasks/dt=YYYY-MM-DD/<task_id>.json``)
for the daily Finout export and the Athena join with invocation logs.
"""
from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import boto3
from opentelemetry import context as otel_context, propagate

from module13.support import config
from module13.support.environment import build_environment, settings_from_env
from module13.support.task import run_task

NAME = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_ENVIRONMENTS: dict[str, object] = {}


def _region() -> str:
    return os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "us-east-1"


def _environment(backend: str, run_id: str):
    key = f"{backend}|{run_id}"
    if key not in _ENVIRONMENTS:
        mode = "mock" if backend == "stand-in" else "live"
        _ENVIRONMENTS[key] = build_environment(settings_from_env(), mode=mode, region=_region(), run_id=run_id, stream=f"runtime-{uuid.uuid4().hex[:8]}")
    return _ENVIRONMENTS[key]


def validate(request: dict) -> dict:
    harness = str(request.get("harness") or "v2-cached")
    if harness not in config.harness_names():
        raise ValueError(f"unknown harness {harness!r}")
    tenant = str(request.get("tenant_id") or "")
    if tenant not in config.tenants()["tenants"]:
        raise ValueError(f"unknown tenant {tenant!r}")
    ticket = str(request.get("ticket_id") or "")
    config.ticket(ticket)
    index = int(request.get("customer_index") or 0)
    if not 0 <= index < int(config.tenants()["tenants"][tenant]["customers"]):
        raise ValueError("customer_index out of range for the tenant")
    backend = str(request.get("model_backend") or "bedrock")
    if backend not in ("bedrock", "stand-in"):
        raise ValueError("model_backend must be bedrock or stand-in")
    run_id = str(request.get("run_id") or "runtime")
    task_id = str(request.get("task_id") or f"task-{uuid.uuid4().hex[:16]}")
    for label, value in (("run_id", run_id), ("task_id", task_id)):
        if not NAME.match(value):
            raise ValueError(f"{label} must match {NAME.pattern}")
    override = request.get("budget_override") or None
    if override is not None:
        allowed = {"max_turns", "max_input_tokens", "max_output_tokens", "max_seconds"}
        if not isinstance(override, dict) or set(override) - allowed:
            raise ValueError(f"budget_override keys must be among {sorted(allowed)}")
        override = {k: int(v) for k, v in override.items()}
    return {"harness": harness, "tenant": tenant, "ticket": ticket, "index": index, "backend": backend, "run_id": run_id, "task_id": task_id, "override": override}


def store_record(record_dict: dict) -> str | None:
    bucket = os.environ.get("M13_TASK_BUCKET")
    if not bucket:
        return None
    day = datetime.now(timezone.utc).date().isoformat()
    key = f"tasks/dt={day}/{record_dict['task_id']}.json"
    boto3.client("s3", region_name=_region()).put_object(Bucket=bucket, Key=key, Body=json.dumps(record_dict).encode(), ContentType="application/json")
    return key


class Handler(BaseHTTPRequestHandler):
    server_version = "module13-runtime/1.0"

    def _send(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/ping":
            self._send(200, {"status": "Healthy", "module": "optimization_scaling"})
            return
        self._send(404, {"error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path not in ("/", "/invocations"):
            self._send(404, {"error": "not_found"})
            return
        length = int(self.headers.get("Content-Length", "0"))
        if length > 64_000:
            self._send(413, {"error": "request too large"})
            return
        try:
            request = json.loads(self.rfile.read(length) or b"{}")
            args = validate(request)
            environment = _environment(args["backend"], args["run_id"])
            session_id = self.headers.get("X-Amzn-Bedrock-AgentCore-Runtime-Session-Id")
            # Continue the Runtime's trace and carry its baggage (aws.tenant.id for cost visibility) into the
            # agent's spans. http.server is not auto-instrumented, so extract the context ourselves.
            token = otel_context.attach(propagate.extract({k: v for k, v in self.headers.items()}))
            try:
                record = self._run(environment, args, session_id)
            finally:
                otel_context.detach(token)
            payload = record.to_dict()
            payload["model_backend"] = args["backend"]
            payload["s3_key"] = store_record(payload)
            self._send(200, payload)
        except (ValueError, TypeError, json.JSONDecodeError) as error:
            self._send(400, {"error": str(error)})
        except Exception as error:  # noqa: BLE001
            print(f"module13 task failed: {type(error).__name__}: {str(error)[:300]}", flush=True)
            self._send(500, {"error": "task_failed", "error_type": type(error).__name__, "detail": str(error)[:300]})

    @staticmethod
    def _run(environment, args, session_id):
        return run_task(
            environment,
            harness_name=args["harness"],
            tenant_id=args["tenant"],
            ticket_id=args["ticket"],
            customer_index=args["index"],
            task_id=args["task_id"],
            budget_override=args["override"],
            session_id=session_id,
        )

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        print(format % args, flush=True)


def main() -> None:
    port = int(os.environ.get("PORT", "8080"))
    # Loopback by default for local runs. The container image sets M13_BIND_HOST=0.0.0.0 because AgentCore
    # Runtime connects to port 8080 inside its microVM; no port is published anywhere else.
    host = os.environ.get("M13_BIND_HOST", "127.0.0.1")
    from module13.runtime import telemetry

    print(f"cost visibility: {telemetry.install()} inference profiles mapped to model IDs on model-call spans", flush=True)
    server = ThreadingHTTPServer((host, port), Handler)
    print(f"module13 runtime listening on {host}:{port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
