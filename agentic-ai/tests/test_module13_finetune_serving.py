# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Offline tests for serving the Modal-trained triage model (Bedrock Custom Model Import, Baseten config)."""
from __future__ import annotations

import io
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "module13", "infrastructure", "pulumi"))

from module13.finetune import baseten, bedrock_import as bi  # noqa: E402
import policies  # noqa: E402


def test_capped_config_limits_context_and_adds_torch_dtype():
    raw = {"architectures": ["Qwen3ForCausalLM"], "max_position_embeddings": 262144, "dtype": "bfloat16"}
    out = bi.capped_config(raw, 8192)
    assert out["max_position_embeddings"] == 8192
    assert out["torch_dtype"] == "bfloat16"
    assert raw["max_position_embeddings"] == 262144  # input not mutated
    assert bi.capped_config({"max_position_embeddings": 4096}, 8192)["max_position_embeddings"] == 4096


class _FakeS3:
    def __init__(self, keys):
        self.objects = {k: b"{}" for k in keys}
        self.objects["models/triage-qwen3-4b/v1/config.json"] = json.dumps({"max_position_embeddings": 262144, "dtype": "bfloat16"}).encode()
        self.copied, self.put = [], {}

    def get_paginator(self, _name):
        objects = self.objects

        class P:
            def paginate(self, Bucket, Prefix):
                yield {"Contents": [{"Key": k} for k in objects if k.startswith(Prefix)]}
        return P()

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self.objects[Key])}

    def put_object(self, Bucket, Key, Body, ContentType):
        self.put[Key] = json.loads(Body)

    def copy(self, src, bucket, key):
        self.copied.append((src["Key"], key))


def test_prepare_copies_weights_and_skips_report():
    src = "models/triage-qwen3-4b/v1/"
    s3 = _FakeS3([src + n for n in ("model-00001-of-00002.safetensors", "tokenizer.json", "m13_report.json", "README.md")])
    copied = bi.prepare(s3, "bucket", "v1")
    assert "m13_report.json" not in copied and "README.md" not in copied
    assert {"config.json", "model-00001-of-00002.safetensors", "tokenizer.json"} <= set(copied)
    assert all(dst.startswith("models/triage-qwen3-4b/v1-bedrock/") for _, dst in s3.copied)
    assert s3.put["models/triage-qwen3-4b/v1-bedrock/config.json"]["max_position_embeddings"] == 8192


def test_chat_response_maps_to_messages_shape():
    chat = {"choices": [{"message": {"content": '{"task_class": "billing_dispute"}'}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 242, "completion_tokens": 15}}
    out = bi.to_messages_response(chat, "bedrock-import/m13-triage-qwen3-4b-v1")
    assert out["content"][0]["text"] == '{"task_class": "billing_dispute"}'
    assert out["usage"] == {"input_tokens": 242, "output_tokens": 15}
    assert out["stop_reason"] == "end_turn"


def test_import_role_is_scoped_to_account_jobs_and_bedrock_copy():
    trust = policies.bedrock_import_trust("111122223333", "us-east-1", "aws")
    cond = trust["Statement"][0]["Condition"]
    assert cond["StringEquals"]["aws:SourceAccount"] == "111122223333"
    assert cond["ArnLike"]["aws:SourceArn"] == "arn:aws:bedrock:us-east-1:111122223333:model-import-job/*"
    perms = policies.bedrock_import_policy("arn:aws:s3:::models", "111122223333")
    actions = {a for s in perms["Statement"] for a in ([s["Action"]] if isinstance(s["Action"], str) else s["Action"])}
    assert actions == {"s3:ListBucket", "s3:GetObject"}
    assert any(s["Resource"] == "arn:aws:s3:::models/models/*-bedrock/*" for s in perms["Statement"])


def test_baseten_config_reads_weights_by_oidc_and_serves_messages_capable_vllm():
    cfg = json.loads(baseten.render_config(bucket="b", model_version="v1", role_arn="arn:aws:iam::111122223333:role/r"))
    assert cfg["weights"][0]["source"] == "s3://b/models/triage-qwen3-4b/v1"
    assert cfg["weights"][0]["auth"]["auth_method"] == "AWS_OIDC"
    assert "--max-model-len 4096" in cfg["docker_server"]["start_command"]
    assert cfg["base_image"]["image"].startswith("vllm/vllm-openai:")


def test_time_billed_price_and_break_even():
    from module13.support import config, pricing
    from module13.support.pricing import ModelCall

    entry = config.prices()["models"]["bedrock-import/m13-triage-qwen3-4b"]
    assert abs(pricing.time_billed_per_request(entry, 50) - 0.0785 / 60 / 50) < 1e-12
    call = pricing.price_call(ModelCall(role="triage", provider="bedrock-import", model_id="bedrock-import/m13-triage-qwen3-4b", transport="bedrock-invoke-imported", input_tokens=242, output_tokens=15))
    assert call.priced and abs(call.cost_usd - 0.0785 / 60 / 50) < 1e-12
    assert "reference volume" in call.extra["pricing_basis"]
    # Above about 41 requests a second one copy beats gpt-oss-120b on Baseten for a 242-in / 15-out triage.
    oss = pricing.price_entry("openai/gpt-oss-120b")
    per = (242 * oss["input"] + 15 * oss["output"]) / 1e6
    assert 40 < pricing.break_even_requests_per_second(entry, per) < 43


def test_v3_tuned_serves_triage_from_the_tuned_model_and_falls_back_to_the_v3_route():
    from module13.support.task import Environment, run_task

    env = Environment(mode="mock", run_id="test", print_emf=False)
    record = run_task(env, harness_name="v3-tuned", tenant_id="northwind-health", ticket_id="T-BILL-DUP", customer_index=1).to_dict()
    triage = next(c for c in record["calls"] if c["role"] == "triage")
    assert triage["provider"] == "bedrock-import" and not triage["served_via_fallback"]
    assert record["summary"]["resolved"]

    def broken(_body):
        raise TimeoutError("cold start")
    env2 = Environment(mode="mock", run_id="test", print_emf=False, tuned_send=broken)
    record = run_task(env2, harness_name="v3-tuned", tenant_id="northwind-health", ticket_id="T-BILL-DUP", customer_index=1).to_dict()
    triage = next(c for c in record["calls"] if c["role"] == "triage")
    assert triage["served_via_fallback"] and triage["extra"]["fallback_from"] == "tuned model: TimeoutError"
    assert triage["provider"] == "baseten"


def test_tuned_evaluation_never_replaces_the_gateway_route_evaluation():
    from module13.routing import evaluate
    from module13.support import mock_model

    arms = evaluate.default_arms("openai/gpt-oss-120b", tuned_model_arn="arn:aws:bedrock:us-east-1:111122223333:imported-model/x")
    assert arms["tuned"].qualified == "bedrock-import/m13-triage-qwen3-4b"  # no ARN, so no account ID on screen
    items = evaluate.config.golden("triage")[:4]
    result = evaluate.run("triage", [arms["incumbent"], arms["tuned"]], lambda arm: mock_model.FakeGatewayMessages(arm.price_model if arm.target == "bedrock-import" else arm.model), items=items)
    assert result["latest_key"] == "triage:tuned"
    plain = evaluate.run("triage", [arms["incumbent"], arms["haiku"]], lambda arm: mock_model.FakeGatewayMessages(arm.model), items=items)
    assert plain["latest_key"] == "triage"


def test_partial_route_evaluation_does_not_replace_the_full_one(tmp_path, monkeypatch):
    from module13 import cli, stack as stack_mod

    monkeypatch.setattr(stack_mod, "LOCAL_DIR", tmp_path)
    cli.main(["route", "evaluate", "--mock", "--use-case", "triage", "--candidate", "haiku"])
    cli.main(["route", "evaluate", "--mock", "--use-case", "triage", "--candidate", "haiku", "--n", "3"])
    store = stack_mod.RoutingStore()
    assert store.evaluation("triage")["arms"]["incumbent"]["n"] == 40
    assert store.evaluation("triage:partial")["arms"]["incumbent"]["n"] == 3


def test_decision_model_response_maps_to_the_triage_json():
    from module13.support import decision, outcome

    result = {"answers": {"task_class": {"choice": "billing_dispute", "probabilities": {"billing_dispute": 0.998, "how_to": 0.001}}, "priority": {"choice": "high"}}, "usage": {"input_tokens": 282, "output_tokens": 2}}
    out = decision.to_messages_response(result)
    assert out["model"] == "baseten/decision-models/baseten-elephant-9b-latest"
    assert outcome.parse_triage(out["content"][0]["text"]) == {"task_class": "billing_dispute", "priority": "high"}
    assert out["usage"] == {"input_tokens": 282, "output_tokens": 2}
    body = decision.request_body("I was charged twice.")
    assert set(body["questions"]) == {"task_class", "priority"}
    assert set(body["questions"]["task_class"]["criteria"]) == {"billing_dispute", "how_to", "account_question"}
    try:
        decision.sender(lambda: "k", endpoint="http://example.invalid")
    except ValueError:
        pass
    else:
        raise AssertionError("a non-https endpoint must be refused")


def test_v3_triage_uses_the_decision_model_and_falls_back_to_the_gateway():
    from module13.support.task import Environment, run_task

    env = Environment(mode="mock", run_id="test", print_emf=False)
    record = run_task(env, harness_name="v3-routed", tenant_id="northwind-health", ticket_id="T-BILL-DUP", customer_index=1).to_dict()
    triage = next(c for c in record["calls"] if c["role"] == "triage")
    assert triage["served_model"] == "baseten/decision-models/baseten-elephant-9b-latest" and triage["provider"] == "baseten"
    assert triage["priced"] and triage["cost_usd"] < 2e-5 and not triage["served_via_fallback"]
    assert record["summary"]["resolved"]

    def down(_body):
        raise TimeoutError("decision API unavailable")
    env2 = Environment(mode="mock", run_id="test", print_emf=False, decision_send=down)
    record = run_task(env2, harness_name="v3-routed", tenant_id="northwind-health", ticket_id="T-BILL-DUP", customer_index=1).to_dict()
    triage = next(c for c in record["calls"] if c["role"] == "triage")
    assert triage["served_via_fallback"] and triage["extra"]["fallback_from"] == "decision model: TimeoutError"


def test_decision_candidate_is_triage_only():
    import pytest
    from module13 import cli, stack as stack_mod

    with pytest.raises(stack_mod.StackError):
        cli.cmd_route_evaluate(cli.build_parser().parse_args(["route", "evaluate", "--mock", "--use-case", "howto", "--candidate", "decision"]))
