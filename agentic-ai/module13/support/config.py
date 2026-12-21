# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Load the checked-in harness, price, tenant, budget and fixture files."""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

MODULE_DIR = Path(__file__).resolve().parents[1]
CONFIG_DIR = MODULE_DIR / "config"
PROMPT_DIR = MODULE_DIR / "prompts"
FIXTURE_DIR = MODULE_DIR / "fixtures"


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


@lru_cache(maxsize=None)
def harness_file() -> dict[str, Any]:
    return _read_json(CONFIG_DIR / "harnesses.json")


def harness(name: str) -> dict[str, Any]:
    """Return one harness definition, with its name and the frontier model filled in."""
    harnesses = harness_file()["harnesses"]
    if name not in harnesses:
        raise ValueError(f"unknown harness {name!r}; choose one of {', '.join(sorted(harnesses))}")
    value = json.loads(json.dumps(harnesses[name]))
    value["name"] = name
    value["frontier_model"] = harness_file()["frontier_model"]
    value["global_model"] = harness_file().get("global_model", value["frontier_model"])
    return value


def harness_names() -> list[str]:
    return list(harness_file()["harnesses"])


@lru_cache(maxsize=None)
def prices() -> dict[str, Any]:
    return _read_json(CONFIG_DIR / "prices.json")


@lru_cache(maxsize=None)
def tenants() -> dict[str, Any]:
    return _read_json(CONFIG_DIR / "tenants.json")


def tenant_tier(tenant_id: str) -> str:
    entry = tenants()["tenants"].get(tenant_id)
    if entry is None:
        raise ValueError(f"unknown tenant {tenant_id!r}")
    return str(entry["tier"])


@lru_cache(maxsize=None)
def budgets() -> dict[str, Any]:
    return _read_json(CONFIG_DIR / "budgets.json")


@lru_cache(maxsize=None)
def prompt(name: str) -> str:
    return (PROMPT_DIR / name).read_text(encoding="utf-8")


@lru_cache(maxsize=None)
def tickets() -> dict[str, Any]:
    return _read_json(FIXTURE_DIR / "tickets.json")


def ticket(ticket_id: str) -> dict[str, Any]:
    for item in tickets()["tickets"]:
        if item["id"] == ticket_id:
            return dict(item)
    raise ValueError(f"unknown ticket {ticket_id!r}")


@lru_cache(maxsize=None)
def help_center() -> list[dict[str, Any]]:
    return list(_read_json(FIXTURE_DIR / "help_center.json")["articles"])


def golden(name: str) -> list[dict[str, Any]]:
    path = FIXTURE_DIR / f"{name}_golden.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
