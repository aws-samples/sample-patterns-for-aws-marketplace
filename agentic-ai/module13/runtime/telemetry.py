# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Let AgentCore agent cost visibility price model calls made through application inference profiles.

The agent calls Bedrock through application inference profiles so the CUR, Cost Explorer and AWS Budgets
can allocate cost by the profiles' ``AgentRole`` and ``TenantTier`` tags. ADOT records the profile ARN as
``gen_ai.request.model`` on each model-call span, and AgentCore's cost estimate cannot match an ARN to a
price (verified 2026-12-07: spans with a system profile ID were priced, spans with a profile ARN were not).

This span processor runs when a span starts. On a Bedrock model-call span whose model is one of the stack's
profile ARNs, it records the system inference profile the profile copies as ``gen_ai.request.model`` and
keeps the ARN in ``aws.bedrock.inference_profile.arn``. Nothing about the call itself changes.
"""
from __future__ import annotations

import json
import os
from typing import Any

from opentelemetry.sdk.trace import SpanProcessor

PROFILE_ATTRIBUTE = "aws.bedrock.inference_profile.arn"


def profile_models(profile_arns: dict[str, str], frontier: str, global_model: str) -> dict[str, str]:
    """{profile ARN: system profile it copies}, from the stack's {"role:tier[:global]": ARN} map."""
    return {arn: (global_model if key.endswith(":global") else frontier) for key, arn in profile_arns.items()}


class ProfileModelSpanProcessor(SpanProcessor):
    def __init__(self, mapping: dict[str, str]) -> None:
        self.mapping = dict(mapping)

    def on_start(self, span: Any, parent_context: Any = None) -> None:
        attributes = getattr(span, "attributes", None) or {}
        requested = attributes.get("gen_ai.request.model")
        model = self.mapping.get(requested) if isinstance(requested, str) else None
        if model is None:
            return
        span.set_attribute(PROFILE_ATTRIBUTE, requested)
        span.set_attribute("gen_ai.request.model", model)
        name = getattr(span, "name", "")
        if requested in name:
            span.update_name(name.replace(requested, model))

    def on_end(self, span: Any) -> None:  # noqa: D102 - nothing to do at the end
        return None

    def shutdown(self) -> None:  # noqa: D102
        return None

    def force_flush(self, timeout_millis: int = 30000) -> bool:  # noqa: D102
        return True


def install(provider: Any | None = None) -> int:
    """Add the processor to the active tracer provider (ADOT's). Returns the number of profiles mapped."""
    from opentelemetry import trace

    from module13.support import config

    profiles = json.loads(os.environ.get("M13_PROFILE_ARNS") or "{}")
    if not profiles:
        return 0
    harnesses = config.harness_file()
    mapping = profile_models(profiles, harnesses["frontier_model"], harnesses.get("global_model", harnesses["frontier_model"]))
    provider = provider or trace.get_tracer_provider()
    if not hasattr(provider, "add_span_processor"):
        return 0
    provider.add_span_processor(ProfileModelSpanProcessor(mapping))
    return len(mapping)
