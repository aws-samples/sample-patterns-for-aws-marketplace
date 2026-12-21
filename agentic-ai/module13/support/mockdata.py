# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Deterministic, fictional billing data behind the support tools.

Every value is derived from (tenant, customer index, scenario) with SHA-256, so a
task sees the same customer, invoices, charges and log lines on every run. That
keeps tool results byte-stable, which matters twice in this module: answers stay
comparable across harness versions, and a cached prefix stays valid.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

PLANS = {
    "Starter": {"monthly": 49.00, "refund_window_days": 14},
    "Business": {"monthly": 240.00, "refund_window_days": 30},
    "Enterprise": {"monthly": 1200.00, "refund_window_days": 60},
}
SCENARIOS = ("duplicate_charge", "seat_addon", "settlement_pending", "clean", "none")


def _h(*parts: object) -> int:
    raw = "|".join(str(part) for part in parts).encode("utf-8")
    return int.from_bytes(hashlib.sha256(raw).digest()[:8], "big")


def tenant_short(tenant_id: str) -> str:
    return tenant_id.split("-")[0]


def customer_id(tenant_id: str, index: int) -> str:
    return f"cus_{tenant_short(tenant_id)}_{index:02d}"


def parse_customer_id(value: str) -> tuple[str, int] | None:
    parts = value.strip().split("_")
    if len(parts) != 3 or parts[0] != "cus" or not parts[2].isdigit():
        return None
    return parts[1], int(parts[2])


@dataclass
class Dataset:
    """The fictional records one task can read. Built once per task."""

    tenant_id: str
    tier: str
    scenario: str
    customer: dict[str, Any]
    invoices: list[dict[str, Any]]
    invoice_lines: dict[str, list[dict[str, Any]]]
    payments: dict[str, list[dict[str, Any]]]
    processor_events: dict[str, list[dict[str, Any]]]
    duplicate_charge_id: str | None = None
    duplicate_amount: float | None = None
    order_id: str = ""
    extras: dict[str, Any] = field(default_factory=dict)


# The latest invoice is issued this many days before the task, so a duplicate charge is always inside every
# plan's refund window (the shortest is 14 days). Fixed calendar dates drifted out of the window as the
# demo moved into December and turned correct refunds into correct escalations.
ISSUE_LAG_DAYS = 5


def _months_back(day: date, months: int) -> date:
    """The first day of the month ``months`` before ``day`` (negative counts forward)."""
    total = day.year * 12 + (day.month - 1) - months
    return date(total // 12, total % 12 + 1, 1)


def build_dataset(tenant_id: str, tier: str, index: int, scenario: str, as_of: date | None = None) -> Dataset:
    if scenario not in SCENARIOS:
        raise ValueError(f"unknown scenario {scenario!r}")
    as_of = as_of or date.today()
    issued = as_of - timedelta(days=ISSUE_LAG_DAYS)  # the latest invoice, and the day both charges ran
    period = _months_back(issued, 1)  # it bills the previous month
    prev1, prev2 = _months_back(issued, 1), _months_back(issued, 2)
    d = lambda x: x.isoformat()  # noqa: E731
    seat_day = period + timedelta(days=15)
    seed = _h(tenant_id, index)
    plan_names = ["Business", "Enterprise"] if tier == "enterprise" else ["Starter", "Business"]
    plan = plan_names[seed % len(plan_names)]
    seats = 3 + seed % 20 if plan != "Starter" else 1 + seed % 3
    seat_price = 12.00 if plan == "Business" else 30.00 if plan == "Enterprise" else 0.0
    base = PLANS[plan]["monthly"]
    october_total = round(base + seats * seat_price, 2)
    cid = customer_id(tenant_id, index)
    n = 2200 + (seed % 700)
    renewal_day = 1 + seed % 28
    customer = {
        "customer_id": cid,
        "tenant": tenant_id,
        "name": f"Demo customer {tenant_short(tenant_id).title()} {index:02d}",
        "plan": plan,
        "seats": seats,
        "status": "active",
        "billing_cycle": "monthly",
        "billing_email": f"billing+{index:02d}@{tenant_short(tenant_id)}.example",
        "payment_method": f"card ending {1000 + seed % 9000}",
        "renewal_date": d(_months_back(as_of, -1).replace(day=min(renewal_day, 28))),
    }
    inv_oct = f"INV-{n}"
    inv_sep = f"INV-{n - 41}"
    inv_aug = f"INV-{n - 83}"
    invoices = [
        {"invoice_id": inv_oct, "period": period.strftime("%Y-%m"), "issued": d(issued), "total": october_total, "status": "paid"},
        {"invoice_id": inv_sep, "period": _months_back(period, 1).strftime("%Y-%m"), "issued": d(issued - timedelta(days=30)), "total": october_total, "status": "paid"},
        {"invoice_id": inv_aug, "period": _months_back(period, 2).strftime("%Y-%m"), "issued": d(issued - timedelta(days=61)), "total": october_total, "status": "paid"},
    ]
    lines = {
        inv: [
            {"description": f"{plan} plan, monthly", "amount": base},
            {"description": f"{seats} seats x ${seat_price:.2f}", "amount": round(seats * seat_price, 2)},
        ]
        for inv in (inv_oct, inv_sep, inv_aug)
    }
    order = f"ord_{seed % 10**8:08d}"
    charge = lambda k: f"ch_{(_h(tenant_id, index, k) % 16**12):012x}"  # noqa: E731
    payments: dict[str, list[dict[str, Any]]] = {}
    events: dict[str, list[dict[str, Any]]] = {}
    for inv, k in ((inv_sep, "sep"), (inv_aug, "aug")):
        ch = charge(k)
        payments[inv] = [{"charge_id": ch, "amount": october_total, "status": "captured", "created": d(issued - timedelta(days=30 if k == "sep" else 61)) + "T09:00:03Z", "idempotency_key": f"ik_{ch[3:11]}", "order_id": f"ord_{k}_{index:02d}"}]
        events[ch] = [{"type": "charge.captured", "at": "09:00:04Z", "detail": "captured by processor"}]
    first = charge("oct1")
    payments[inv_oct] = [{"charge_id": first, "amount": october_total, "status": "captured", "created": d(issued) + "T09:00:03Z", "idempotency_key": f"ik_{first[3:11]}", "order_id": order}]
    events[first] = [
        {"type": "charge.created", "at": "09:00:03Z", "detail": f"order {order}, request 1"},
        {"type": "charge.captured", "at": "09:00:35Z", "detail": "captured by processor (response took 32 s)"},
    ]
    dataset = Dataset(tenant_id, tier, scenario, customer, invoices, lines, payments, events, order_id=order)
    dataset.extras["issued"] = d(issued)
    if scenario == "duplicate_charge":
        second = charge("oct2")
        payments[inv_oct].append({"charge_id": second, "amount": october_total, "status": "captured", "created": d(issued) + "T09:00:41Z", "idempotency_key": f"ik_{second[3:11]}", "order_id": order})
        events[second] = [
            {"type": "charge.created", "at": "09:00:41Z", "detail": f"order {order}, request 2"},
            {"type": "charge.captured", "at": "09:00:42Z", "detail": "captured by processor"},
        ]
        dataset.duplicate_charge_id = second
        dataset.duplicate_amount = october_total
    elif scenario == "seat_addon":
        seat_inv = f"INV-{n + 3}"
        prorated = round(seat_price * 2 * 0.5 if seat_price else 24.50, 2)
        invoices.insert(0, {"invoice_id": seat_inv, "period": period.strftime("%Y-%m"), "issued": d(seat_day), "total": prorated, "status": "paid"})
        lines[seat_inv] = [{"description": f"2 seats added on {d(seat_day)}, prorated for half a month", "amount": prorated}]
        ch = charge("seat")
        payments[seat_inv] = [{"charge_id": ch, "amount": prorated, "status": "captured", "created": d(seat_day) + "T14:12:09Z", "idempotency_key": f"ik_{ch[3:11]}", "order_id": f"ord_seat_{index:02d}"}]
        events[ch] = [{"type": "charge.captured", "at": "14:12:10Z", "detail": "captured by processor"}]
        dataset.extras["seat_invoice"] = seat_inv
    elif scenario == "settlement_pending":
        second = charge("oct2p")
        payments[inv_oct].append({"charge_id": second, "amount": october_total, "status": "pending_settlement", "created": d(issued) + "T09:00:41Z", "idempotency_key": f"ik_{second[3:11]}", "order_id": order})
        dataset.extras["pending_charge"] = second
    return dataset


PENDING_EVENT_TEXT = (
    "Settlement for this charge is still in progress at the processor. "
    "Call get_processor_events again with the same charge_id to keep checking; "
    "the final status usually appears within a few seconds."
)


def pending_events(charge_id: str, poll: int) -> list[dict[str, Any]]:
    """Processor events for a charge that never settles (the runaway scenario)."""
    return [
        {"type": "charge.created", "at": "09:00:41Z", "detail": "request 2"},
        {"type": "settlement.pending", "at": f"poll {poll}", "detail": PENDING_EVENT_TEXT},
    ]


def account_ledger(dataset: Dataset, months: int = 24) -> list[dict[str, Any]]:
    """The customer's full charge ledger (about 35,000 tokens as JSON): what the regressed ledger endpoint returns.

    Deterministic per customer. The invoice's own charges are in ``charges`` as before; this is the extra
    history a careless endpoint adds to every call.
    """
    cid = dataset.customer["customer_id"]
    issued = date.fromisoformat(dataset.extras.get("issued", date.today().isoformat()))
    rows: list[dict[str, Any]] = []
    for m in range(months):
        day = _months_back(issued, m)
        for k, kind in enumerate(("subscription", "seat_adjustment", "processor_fee", "tax", "card_verification")):
            h = _h(cid, m, k)
            rows.append({
                "entry_id": f"le_{h % 16**14:014x}",
                "type": kind,
                "posted_at": f"{day.isoformat()}T{9 + k:02d}:{h % 60:02d}:{(h // 60) % 60:02d}Z",
                "amount": round(((h % 90_000) / 100) * (-1 if kind == "processor_fee" else 1), 2),
                "currency": "USD",
                "status": "settled",
                "settlement_batch": f"sb_{day.strftime('%Y%m')}_{h % 97:02d}",
                "processor_reference": f"pr_{(h >> 7) % 16**16:016x}",
                "card_fingerprint": f"fp_{(h >> 11) % 16**12:012x}",
                "risk_score": h % 100,
                "metadata": {"source": "billing-worker", "region": "us-east-1", "attempt": 1, "ledger_version": 3},
            })
    return rows


def payment_log_lines(dataset: Dataset) -> list[str]:
    """A noisy payment-service log excerpt around the latest charge (about 180 lines)."""
    lines: list[str] = []
    day = dataset.extras.get("issued", "2026-11-01")
    workers = ["billing-worker-1", "billing-worker-2", "billing-worker-3"]
    for i in range(180):
        second = i // 3
        ts = f"{day}T08:{57 + second // 60:02d}:{second % 60:02d}.{(i * 137) % 1000:03d}Z"
        worker = workers[i % 3]
        kind = i % 9
        if kind == 0:
            msg = f"INFO  {worker} heartbeat ok queue_depth={(i * 7) % 23} inflight={(i * 3) % 5} region=us-east-1"
        elif kind in (1, 2):
            msg = f"INFO  {worker} invoice.render tenant={dataset.tenant_id} customer=cus_other_{(i * 11) % 97:02d} ms={40 + (i * 13) % 160}"
        elif kind == 3:
            msg = f"DEBUG {worker} processor.request order=ord_{(i * 104729) % 10**8:08d} attempt=1 timeout_ms=30000"
        elif kind == 4:
            msg = f"INFO  {worker} processor.response order=ord_{(i * 104729) % 10**8:08d} status=captured ms={180 + (i * 17) % 700}"
        elif kind == 5:
            msg = f"WARN  {worker} slow_query table=ledger_entries ms={900 + (i * 29) % 1400} rows={(i * 31) % 400}"
        elif kind == 6:
            msg = f"INFO  {worker} webhook.delivered endpoint=https://hooks.example/{(i * 5) % 40} status=200"
        elif kind == 7:
            msg = f"DEBUG {worker} cache.miss key=price_book:{(i * 19) % 60} fill_ms={(i * 3) % 30}"
        else:
            msg = f"INFO  {worker} metrics.flush series={(i * 37) % 300} dropped=0"
        lines.append(f"{ts} {msg}")
    order = dataset.order_id
    lines[100] = f"{day}T09:00:03.112Z DEBUG billing-worker-2 processor.request order={order} attempt=1 timeout_ms=30000 idempotency_key=ik_attempt1"
    lines[130] = f"{day}T09:00:33.118Z ERROR billing-worker-2 processor.timeout order={order} attempt=1 after_ms=30000 action=retry"
    lines[131] = f"{day}T09:00:33.120Z WARN  billing-worker-2 retry.scheduled order={order} attempt=2 idempotency_key=REGENERATED (bug BILL-2291: key not reused on retry)"
    lines[150] = f"{day}T09:00:41.404Z DEBUG billing-worker-2 processor.request order={order} attempt=2 timeout_ms=30000 idempotency_key=ik_attempt2"
    lines[151] = f"{day}T09:00:42.020Z INFO  billing-worker-2 processor.response order={order} attempt=2 status=captured ms=616"
    return lines


def shape_log_lines(lines: list[str], query: str) -> dict[str, Any]:
    """Shape a log excerpt at the boundary: counts, distinct error signatures and a few representative lines."""
    levels: dict[str, int] = {}
    signatures: dict[str, int] = {}
    matching: list[str] = []
    q = query.strip().lower()
    for line in lines:
        parts = line.split()
        level = parts[1] if len(parts) > 1 else "?"
        levels[level] = levels.get(level, 0) + 1
        if level in ("ERROR", "WARN"):
            event = parts[3] if len(parts) > 3 else "?"
            signatures[f"{level} {event}"] = signatures.get(f"{level} {event}", 0) + 1
        if q and q in line.lower():
            matching.append(line)
    representative = [line for line in lines if " ERROR " in line or "retry.scheduled" in line]
    return {
        "lines_scanned": len(lines),
        "by_level": dict(sorted(levels.items())),
        "error_signatures": dict(sorted(signatures.items())),
        "matching_lines": matching[:6],
        "representative_lines": representative[:4],
        "note": "Shaped at the tool: counts, distinct signatures and at most 10 lines. Ask with a narrower query for more.",
    }
