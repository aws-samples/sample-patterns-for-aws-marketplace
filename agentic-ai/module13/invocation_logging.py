# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Point the account's Bedrock model invocation logging at the stack's data bucket, and restore it afterwards.

Invocation logging is one setting per account and Region, so the stack does not own it. ``enable`` saves
the current setting to ``s3://<data bucket>/state/invocation-logging-previous.json`` (once; a second
enable keeps the first snapshot) and writes a metadata-only configuration: token counts, model, operation
and ``requestMetadata``, with prompt and completion text delivery off. ``disable`` puts the saved setting
back, or deletes the setting if there was none.
"""
from __future__ import annotations

import json
from typing import Any

SNAPSHOT_KEY = "state/invocation-logging-previous.json"


def desired(bucket: str, prefix: str) -> dict[str, Any]:
    return {
        "s3Config": {"bucketName": bucket, "keyPrefix": prefix},
        "textDataDeliveryEnabled": False,
        "imageDataDeliveryEnabled": False,
        "embeddingDataDeliveryEnabled": False,
        "videoDataDeliveryEnabled": False,
        "audioDataDeliveryEnabled": False,
    }


def _current(bedrock: Any) -> dict[str, Any] | None:
    return bedrock.get_model_invocation_logging_configuration().get("loggingConfig") or None


def _snapshot(s3: Any, bucket: str) -> dict[str, Any] | None:
    try:
        body = s3.get_object(Bucket=bucket, Key=SNAPSHOT_KEY)["Body"].read()
    except s3.exceptions.NoSuchKey:
        return None
    return json.loads(body)


def status(bedrock: Any, bucket: str, prefix: str) -> dict[str, Any]:
    current = _current(bedrock)
    s3c = (current or {}).get("s3Config") or {}
    return {"enabled_here": s3c.get("bucketName") == bucket and s3c.get("keyPrefix") == prefix, "current": current}


def enable(bedrock: Any, s3: Any, bucket: str, prefix: str) -> dict[str, Any]:
    current = _current(bedrock)
    want = desired(bucket, prefix)
    if _snapshot(s3, bucket) is None:
        s3.put_object(Bucket=bucket, Key=SNAPSHOT_KEY, Body=json.dumps({"loggingConfig": current}, sort_keys=True).encode(), ContentType="application/json")
    bedrock.put_model_invocation_logging_configuration(loggingConfig=want)
    return {"previous": current, "now": want}


def disable(bedrock: Any, s3: Any, bucket: str) -> dict[str, Any]:
    saved = _snapshot(s3, bucket)
    previous = (saved or {}).get("loggingConfig")
    if previous:
        bedrock.put_model_invocation_logging_configuration(loggingConfig=previous)
    else:
        bedrock.delete_model_invocation_logging_configuration()
    if saved is not None:
        s3.delete_object(Bucket=bucket, Key=SNAPSHOT_KEY)
    return {"restored": previous}
