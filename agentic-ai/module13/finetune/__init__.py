# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Fine-tune a small triage model on Modal and serve it on Baseten.

``data.py`` writes a synthetic, labeled set of support messages with Claude Haiku on Bedrock (only
synthetic data leaves AWS). ``train_modal.py`` is the Modal app: LoRA on Qwen3-4B-Instruct-2507, merged,
scored on the triage golden set, and uploaded to S3 in the demo account through Modal's OIDC identity.
"""
