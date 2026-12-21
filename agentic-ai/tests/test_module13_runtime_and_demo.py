# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Module 13 Runtime HTTP contract, CLI and demo driver in offline mode."""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from module13 import cli
from module13.runtime import app


@pytest.mark.parametrize(
    "request_body,message",
    [
        ({"harness": "v9", "tenant_id": "orbit-labs", "ticket_id": "T-ACCT-PLAN"}, "unknown harness"),
        ({"tenant_id": "nobody", "ticket_id": "T-ACCT-PLAN"}, "unknown tenant"),
        ({"tenant_id": "orbit-labs", "ticket_id": "T-NOPE"}, "unknown ticket"),
        ({"tenant_id": "orbit-labs", "ticket_id": "T-ACCT-PLAN", "customer_index": 99}, "out of range"),
        ({"tenant_id": "orbit-labs", "ticket_id": "T-ACCT-PLAN", "task_id": "bad id!"}, "task_id"),
        ({"tenant_id": "orbit-labs", "ticket_id": "T-ACCT-PLAN", "budget_override": {"rm": 1}}, "budget_override"),
        ({"tenant_id": "orbit-labs", "ticket_id": "T-ACCT-PLAN", "model_backend": "gpu"}, "model_backend"),
    ],
)
def test_runtime_rejects_bad_requests(request_body, message):
    with pytest.raises(ValueError, match=message):
        app.validate(request_body)


def test_runtime_serves_a_stand_in_task_on_loopback():
    server = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(f"{base}/ping", timeout=10) as r:  # nosec B310 - the test's own loopback server
            assert json.load(r)["status"] == "Healthy"
        body = json.dumps({"harness": "v3-routed", "tenant_id": "orbit-labs", "ticket_id": "T-HOWTO-API", "model_backend": "stand-in"}).encode()
        with urllib.request.urlopen(urllib.request.Request(f"{base}/invocations", data=body, method="POST", headers={"Content-Type": "application/json"}), timeout=30) as r:  # nosec B310 - loopback server
            payload = json.load(r)
        assert payload["summary"]["resolved"] is True and payload["model_backend"] == "stand-in" and payload["s3_key"] is None
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(urllib.request.Request(f"{base}/invocations", data=b'{"tenant_id": "x"}', method="POST"), timeout=10)  # nosec B310 - loopback server
        assert error.value.code == 400
    finally:
        server.shutdown()


def test_runtime_bind_defaults_to_loopback(monkeypatch):
    seen = {}

    class Stub:
        def __init__(self, address, handler):
            seen["address"] = address

        def serve_forever(self):
            pass

    monkeypatch.setattr(app, "ThreadingHTTPServer", Stub)
    monkeypatch.delenv("M13_BIND_HOST", raising=False)
    app.main()
    assert seen["address"][0] == "127.0.0.1"


def test_cli_offline_route_flow(capsys):
    assert cli.main(["route", "evaluate", "--mock", "--use-case", "triage", "--candidate", "baseten"]) == 0
    assert cli.main(["route", "approve", "--mock", "--use-case", "triage", "--dry-run"]) == 0
    assert "1 rule change(s) would be written" in capsys.readouterr().out
    assert cli.main(["route", "approve", "--mock", "--use-case", "triage"]) == 0
    assert cli.main(["route", "plan", "--mock"]) == 0
    assert "0 change(s) needed" in capsys.readouterr().out
    assert cli.main(["route", "reset", "--mock"]) == 0


def test_cli_refuses_spend_without_yes(capsys):
    assert cli.main(["task", "run", "--target", "runtime"]) == 2
    assert "pass --stack" in capsys.readouterr().err


def test_cli_traffic_offline(capsys):
    assert cli.main(["traffic", "run", "--mock", "--day", "1", "--limit", "3"]) == 0
    out = capsys.readouterr().out
    assert '"completed": 3' in out


@pytest.mark.parametrize("section", [1, 2, 3, 4, 5, 6])
def test_demo_sections_run_offline(section, capsys):
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "demos" / "module13_demo.py"
    import sys

    spec = importlib.util.spec_from_file_location("module13_demo", path)
    demo = importlib.util.module_from_spec(spec)
    sys.modules["module13_demo"] = demo  # dataclasses resolve annotations through sys.modules
    spec.loader.exec_module(demo)
    assert demo.main(["--section", str(section), "--no-pause"]) == 0
    out = capsys.readouterr().out
    assert "OFFLINE" in out or "LOCAL SIMULATION" in out or section in (1,)


def test_profile_spans_are_renamed_to_the_model_they_copy():
    from opentelemetry.sdk.trace import TracerProvider

    from module13.runtime import telemetry

    mapping = telemetry.profile_models({"investigator:enterprise": "arn:p1", "investigator:enterprise:global": "arn:p2"}, "us.m", "global.m")
    assert mapping == {"arn:p1": "us.m", "arn:p2": "global.m"}
    provider = TracerProvider()
    provider.add_span_processor(telemetry.ProfileModelSpanProcessor(mapping))
    tracer = provider.get_tracer("t")
    with tracer.start_as_current_span("chat arn:p2", attributes={"gen_ai.request.model": "arn:p2"}) as span:
        assert span.attributes["gen_ai.request.model"] == "global.m"
        assert span.attributes[telemetry.PROFILE_ATTRIBUTE] == "arn:p2"
        assert span.name == "chat global.m"
    with tracer.start_as_current_span("chat other", attributes={"gen_ai.request.model": "us.other"}) as span:
        assert span.attributes["gen_ai.request.model"] == "us.other" and telemetry.PROFILE_ATTRIBUTE not in span.attributes
