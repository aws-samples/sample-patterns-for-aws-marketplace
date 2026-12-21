# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Modal app: LoRA fine-tune of Qwen3-4B-Instruct-2507 for Lumen Cloud triage, scored and uploaded to S3.

Runs outside the AWS account, on Modal. It reads only the synthetic training data and writes only the
merged weights and a report, both in the demo account's models bucket, using Modal's OIDC identity to
assume an IAM role that trusts this workspace's ``<prefix>-triage-finetune`` app and nothing else.

    modal run module13/finetune/train_modal.py::check --role-arn ... --bucket ...
    modal run module13/finetune/train_modal.py --role-arn ... --bucket ... --data-version v1 --model-version v1

Cost guards: one L4 GPU, a 45-minute timeout, the base model cached in a Modal Volume after the first run.
"""
from __future__ import annotations

import json
import os
import time

import modal

APP_NAME = os.environ.get("M13_FINETUNE_APP", "m13-demo-triage-finetune")
BASE_MODEL = "Qwen/Qwen3-4B-Instruct-2507"
BASE_REVISION = "cdbee75f17c01a7cc42f958dc650907174af0554"  # Hugging Face commit the v1 run trained on (2025-09-17)
GPU = "L4"
GPU_USD_PER_HOUR = 0.80  # Modal L4 list price, about $0.000222 a second (2026-12)
TIMEOUT_S = 45 * 60

app = modal.App(APP_NAME)
image = (
    modal.Image.debian_slim(python_version="3.12")
    .pip_install("torch==2.8.0", "transformers==4.57.1", "peft==0.17.1", "accelerate==1.10.1", "safetensors", "boto3", "huggingface_hub[hf_transfer]")
    .env({"HF_HUB_ENABLE_HF_TRANSFER": "1", "HF_HOME": "/cache/hf"})
    .add_local_file(os.path.join(os.path.dirname(__file__), "..", "prompts", "triage.md"), "/app/triage.md")
)
cache = modal.Volume.from_name(f"{APP_NAME}-cache", create_if_missing=True)


def _s3(role_arn: str):
    import boto3

    token = open(os.environ["MODAL_IDENTITY_TOKEN_FILE"]).read().strip() if os.environ.get("MODAL_IDENTITY_TOKEN_FILE") else os.environ["MODAL_IDENTITY_TOKEN"]
    creds = boto3.client("sts", region_name="us-east-1").assume_role_with_web_identity(RoleArn=role_arn, RoleSessionName="m13-finetune", WebIdentityToken=token, DurationSeconds=3600)["Credentials"]
    return boto3.client("s3", region_name="us-east-1", aws_access_key_id=creds["AccessKeyId"], aws_secret_access_key=creds["SecretAccessKey"], aws_session_token=creds["SessionToken"])


def _read_jsonl(s3, bucket: str, key: str) -> list[dict]:
    body = s3.get_object(Bucket=bucket, Key=key)["Body"].read().decode()
    return [json.loads(line) for line in body.splitlines() if line.strip()]


@app.function(image=image, timeout=120)
def check(role_arn: str, bucket: str) -> list[str]:
    """CPU only: prove the OIDC role works and the training data is readable."""
    s3 = _s3(role_arn)
    return [o["Key"] for o in s3.list_objects_v2(Bucket=bucket, Prefix="finetune/").get("Contents", [])]


def _parse(text: str) -> dict:
    import re

    match = re.search(r"\{[^{}]*\}", text or "")
    try:
        value = json.loads(match.group(0)) if match else {}
    except ValueError:
        value = {}
    return {"task_class": str(value.get("task_class", "unknown")), "priority": str(value.get("priority", "normal"))}


def _score(model, tokenizer, system: str, rows: list[dict], batch: int = 16) -> dict:
    import torch

    tokenizer.padding_side = "left"
    correct_class = correct_both = 0
    started = time.time()
    misses = []
    for i in range(0, len(rows), batch):
        chunk = rows[i:i + batch]
        prompts = [tokenizer.apply_chat_template([{"role": "system", "content": system}, {"role": "user", "content": r["message"]}], tokenize=False, add_generation_prompt=True) for r in chunk]
        enc = tokenizer(prompts, return_tensors="pt", padding=True).to(model.device)
        with torch.no_grad():
            out = model.generate(**enc, max_new_tokens=40, do_sample=False, pad_token_id=tokenizer.pad_token_id)
        for r, seq in zip(chunk, out[:, enc["input_ids"].shape[1]:]):
            got = _parse(tokenizer.decode(seq, skip_special_tokens=True))
            ok_class = got["task_class"] == r["task_class"]
            correct_class += ok_class
            correct_both += ok_class and got["priority"] == r.get("priority", got["priority"])
            if not ok_class and len(misses) < 5:
                misses.append({"message": r["message"][:120], "want": r["task_class"], "got": got["task_class"]})
    n = len(rows)
    return {"n": n, "class_accuracy": round(correct_class / n, 4), "class_and_priority_accuracy": round(correct_both / n, 4), "seconds": round(time.time() - started, 1), "misses": misses}


@app.function(image=image, gpu=GPU, timeout=TIMEOUT_S, volumes={"/cache": cache})
def train(role_arn: str, bucket: str, data_version: str = "v1", model_version: str = "v1", epochs: float = 2.0, score_base: bool = True) -> dict:
    import torch
    from peft import LoraConfig, get_peft_model
    from transformers import AutoModelForCausalLM, AutoTokenizer, Trainer, TrainingArguments

    t0 = time.time()
    s3 = _s3(role_arn)
    prefix = f"finetune/data/{data_version}"
    train_rows = _read_jsonl(s3, bucket, f"{prefix}/train.jsonl")
    val_rows = _read_jsonl(s3, bucket, f"{prefix}/validation.jsonl")
    golden = _read_jsonl(s3, bucket, f"{prefix}/golden.jsonl")
    system = open("/app/triage.md").read().strip()

    tokenizer = AutoTokenizer.from_pretrained(BASE_MODEL, revision=BASE_REVISION)
    model = AutoModelForCausalLM.from_pretrained(BASE_MODEL, revision=BASE_REVISION, torch_dtype=torch.bfloat16, device_map="cuda")
    cache.commit()
    report: dict = {"base_model": BASE_MODEL, "gpu": GPU, "train_examples": len(train_rows), "validation_examples": len(val_rows), "golden_examples": len(golden), "epochs": epochs}
    if score_base:
        report["base_golden"] = _score(model, tokenizer, system, golden)

    # Supervised examples: loss only on the answer (the triage JSON plus the end-of-turn token).
    def encode(row: dict) -> dict:
        prompt = tokenizer.apply_chat_template([{"role": "system", "content": system}, {"role": "user", "content": row["message"]}], tokenize=False, add_generation_prompt=True)
        answer = json.dumps({"task_class": row["task_class"], "priority": row["priority"]}) + "<|im_end|>"
        p_ids = tokenizer(prompt, add_special_tokens=False)["input_ids"]
        a_ids = tokenizer(answer, add_special_tokens=False)["input_ids"]
        ids = (p_ids + a_ids)[-512:]
        labels = ([-100] * len(p_ids) + a_ids)[-512:]
        return {"input_ids": ids, "labels": labels}

    data = [encode(r) for r in train_rows]

    def collate(batch: list[dict]) -> dict:
        width = max(len(b["input_ids"]) for b in batch)
        pad = tokenizer.pad_token_id
        return {
            "input_ids": torch.tensor([b["input_ids"] + [pad] * (width - len(b["input_ids"])) for b in batch]),
            "labels": torch.tensor([b["labels"] + [-100] * (width - len(b["labels"])) for b in batch]),
            "attention_mask": torch.tensor([[1] * len(b["input_ids"]) + [0] * (width - len(b["input_ids"])) for b in batch]),
        }

    model.gradient_checkpointing_enable()
    model.enable_input_require_grads()
    model = get_peft_model(model, LoraConfig(r=16, lora_alpha=32, lora_dropout=0.05, task_type="CAUSAL_LM", target_modules=["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"]))
    args = TrainingArguments(output_dir="/tmp/run",  # nosec B108 - single-tenant, ephemeral Modal container; no checkpoints saved
                             per_device_train_batch_size=8, gradient_accumulation_steps=2, num_train_epochs=epochs, learning_rate=2e-4,
                             lr_scheduler_type="cosine", warmup_ratio=0.05, logging_steps=10, save_strategy="no", bf16=True, report_to=[], remove_unused_columns=False, seed=13)
    t_train = time.time()
    result = Trainer(model=model, args=args, train_dataset=data, data_collator=collate).train()
    report["train_seconds"] = round(time.time() - t_train, 1)
    report["train_loss"] = round(float(result.training_loss), 4)

    model = model.merge_and_unload()
    model.eval()
    report["golden"] = _score(model, tokenizer, system, golden)
    report["validation"] = _score(model, tokenizer, system, val_rows)

    out = "/tmp/merged"  # nosec B108 - single-tenant, ephemeral Modal container; uploaded to S3, then discarded
    model.save_pretrained(out, safe_serialization=True, max_shard_size="2GB")
    tokenizer.save_pretrained(out)
    key_prefix = f"models/triage-qwen3-4b/{model_version}"
    for name in sorted(os.listdir(out)):
        s3.upload_file(os.path.join(out, name), bucket, f"{key_prefix}/{name}")
    elapsed = time.time() - t0
    report.update({"s3_prefix": f"s3://{bucket}/{key_prefix}/", "wall_seconds": round(elapsed, 1), "estimated_gpu_usd": round(elapsed / 3600 * GPU_USD_PER_HOUR, 3)})
    s3.put_object(Bucket=bucket, Key=f"{key_prefix}/m13_report.json", Body=json.dumps(report, indent=2).encode(), ContentType="application/json")
    return report


@app.local_entrypoint()
def main(role_arn: str, bucket: str, data_version: str = "v1", model_version: str = "v1", epochs: float = 2.0):
    report = train.remote(role_arn, bucket, data_version, model_version, epochs)
    print(json.dumps(report, indent=2))
