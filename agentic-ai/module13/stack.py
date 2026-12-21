# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Read deployed stack outputs and keep routing state (evaluations, approvals) next to them."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

MODULE_DIR = Path(__file__).resolve().parent
PULUMI_DIR = MODULE_DIR / "infrastructure" / "pulumi"
LOCAL_DIR = MODULE_DIR / ".local"


class StackError(RuntimeError):
    """A presenter-actionable failure without a traceback."""


def load_outputs(stack: str | None = None, outputs_file: str | None = None, profile: str | None = None) -> dict[str, Any]:
    if outputs_file:
        try:
            value = json.loads(Path(outputs_file).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise StackError(f"cannot read outputs file {outputs_file}: {error}") from error
        if not isinstance(value, dict):
            raise StackError("outputs file must hold a JSON object")
        return value
    if not stack:
        return {}
    env = os.environ.copy()
    if profile:
        env["AWS_PROFILE"] = profile
    try:
        result = subprocess.run(["pulumi", "-C", str(PULUMI_DIR), "stack", "output", "--json", "--stack", stack], capture_output=True, text=True, env=env, check=False)  # nosec B603 B607 - fixed argv
    except FileNotFoundError as error:
        raise StackError("Pulumi is not installed; pass --outputs with saved stack output JSON") from error
    if result.returncode:
        raise StackError(f"could not read Pulumi stack {stack}: {(result.stderr or result.stdout).strip()}")
    return json.loads(result.stdout)


def set_config(stack: str, key: str, value: str, profile: str | None = None) -> None:
    env = os.environ.copy()
    if profile:
        env["AWS_PROFILE"] = profile
    subprocess.run(["pulumi", "-C", str(PULUMI_DIR), "config", "set", key, value, "--stack", stack], check=True, env=env)  # nosec B603 B607 - fixed argv


class RoutingStore:
    """Evaluations and approvals: in the stack's data bucket when deployed, else in module13/.local/routing."""

    def __init__(self, s3: Any | None = None, bucket: str | None = None, local_dir: Path | None = None) -> None:
        self.s3 = s3
        self.bucket = bucket
        self.local = (local_dir or LOCAL_DIR) / "routing"

    def _put(self, key: str, value: Any) -> str:
        body = json.dumps(value, indent=2, sort_keys=True).encode()
        if self.s3 and self.bucket:
            self.s3.put_object(Bucket=self.bucket, Key=f"routing/{key}", Body=body, ContentType="application/json")
            return f"s3://{self.bucket}/routing/{key}"
        path = self.local / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
        return str(path)

    def _get(self, key: str) -> Any | None:
        if self.s3 and self.bucket:
            try:
                return json.loads(self.s3.get_object(Bucket=self.bucket, Key=f"routing/{key}")["Body"].read())
            except self.s3.exceptions.NoSuchKey:
                return None
        path = self.local / key
        return json.loads(path.read_text()) if path.exists() else None

    def save_evaluation(self, evaluation: dict[str, Any]) -> str:
        location = self._put(f"evaluations/{evaluation['evaluation_id']}.json", evaluation)
        latest = self._get("latest.json") or {}
        # Evaluations that include the tuned model are kept apart, so they never replace the gateway-route evaluation `route approve` reads.
        latest[evaluation.get("latest_key") or evaluation["use_case"]] = evaluation["evaluation_id"]
        self._put("latest.json", latest)
        return location

    def evaluation(self, use_case: str, evaluation_id: str | None = None) -> dict[str, Any] | None:
        if evaluation_id is None:
            evaluation_id = (self._get("latest.json") or {}).get(use_case)
        return self._get(f"evaluations/{evaluation_id}.json") if evaluation_id else None

    def approvals(self) -> list[dict[str, Any]]:
        return list((self._get("approvals.json") or {}).get("approvals", []))

    def save_approvals(self, approvals: list[dict[str, Any]]) -> str:
        return self._put("approvals.json", {"approvals": approvals})
