"""Failure scenarios and benign "distractor" commits for the demo environment.

Commit messages are written the way a developer would write them; nothing here marks a
commit as faulty. Ground truth lives only in benchmark/labels.yaml.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Edit:
    path: str  # relative to the demo repo root
    old: str
    new: str


@dataclass
class CommitStep:
    id: str
    message: str
    author: str
    edits: list[Edit]
    kind: str = "commit"


@dataclass
class FaultStep:
    id: str
    fault: str  # db_slow_inserts | inventory_delay
    params: dict = field(default_factory=dict)
    kind: str = "fault"


@dataclass
class WaitStep:
    seconds: float
    id: str = "wait"
    kind: str = "wait"


AUTHORS = {
    "priya": "Priya Raman <priya@shop.example>",
    "marcus": "Marcus Lee <marcus@shop.example>",
    "sofia": "Sofia Alvarez <sofia@shop.example>",
    "daniel": "Daniel Kim <daniel@shop.example>",
    "elena": "Elena Petrova <elena@shop.example>",
}

# --- benign changes -------------------------------------------------------------------

GATEWAY_CACHE = CommitStep(
    id="gateway_cache_headers",
    message="gateway: allow CDN caching of the product listing",
    author=AUTHORS["priya"],
    edits=[Edit(
        "services/gateway/app.py",
        '    resp = await client.get(f"{INVENTORY_URL}/products", headers=propagation_headers())\n'
        "    return JSONResponse(resp.json(), status_code=resp.status_code)\n",
        '    resp = await client.get(f"{INVENTORY_URL}/products", headers=propagation_headers())\n'
        "    return JSONResponse(\n"
        "        resp.json(), status_code=resp.status_code, headers={\"cache-control\": \"public, max-age=30\"}\n"
        "    )\n",
    )],
)

PAYMENTS_LIMITS = CommitStep(
    id="payments_limits_endpoint",
    message="payments: expose charge limits endpoint for the checkout UI",
    author=AUTHORS["marcus"],
    edits=[Edit(
        "services/payments/app.py",
        '@app.post("/charges")\n',
        '@app.get("/limits")\n'
        "def limits():\n"
        '    return {"currency": CONFIG["currency"], "max_amount": CONFIG["max_amount"]}\n'
        "\n\n"
        '@app.post("/charges")\n',
    )],
)

INVENTORY_CATALOG = CommitStep(
    id="inventory_new_product",
    message="inventory: add docking station to the catalog",
    author=AUTHORS["sofia"],
    edits=[Edit(
        "services/inventory/app.py",
        '    "sku-500": {"name": "Webcam", "price": 64.0, "available": 10_000},\n',
        '    "sku-500": {"name": "Webcam", "price": 64.0, "available": 10_000},\n'
        '    "sku-600": {"name": "Docking station", "price": 159.0, "available": 2_500},\n',
    )],
)

ORDERS_LOGGING = CommitStep(
    id="orders_paid_logging",
    message="orders: log paid orders for finance reconciliation",
    author=AUTHORS["daniel"],
    edits=[Edit(
        "services/orders/app.py",
        '    await update_status(order_id, "paid")\n',
        '    await update_status(order_id, "paid")\n'
        '    log.info("order %s paid", order_id, extra={"fields": {"order_id": order_id, "total": total}})\n',
    )],
)

# --- fault-inducing changes -----------------------------------------------------------

PAYMENT_DISCOUNT = CommitStep(
    id="payments_discount_codes",
    message="payments: apply discount codes when computing charges",
    author=AUTHORS["marcus"],
    edits=[Edit(
        "services/payments/app.py",
        "def compute_charge(req: ChargeRequest) -> dict:\n"
        '    if req.amount > CONFIG["max_amount"]:\n'
        '        raise HTTPException(status_code=422, detail="amount exceeds limit")\n'
        '    fee = round(req.amount * float(CONFIG["fee_rate"]), 2)\n'
        '    return {"amount": round(req.amount + fee, 2), "fee": fee, "currency": CONFIG["currency"]}\n',
        'DISCOUNTS = {"WELCOME10": 0.10, "SPRING5": 0.05}\n'
        "\n\n"
        "def apply_discount(amount: float, code: str | None) -> float:\n"
        "    rate = DISCOUNTS.get(code.strip().upper(), 0.0)\n"
        "    return round(amount * (1 - rate), 2)\n"
        "\n\n"
        "def compute_charge(req: ChargeRequest) -> dict:\n"
        "    amount = apply_discount(req.amount, req.discount_code)\n"
        '    if amount > CONFIG["max_amount"]:\n'
        '        raise HTTPException(status_code=422, detail="amount exceeds limit")\n'
        '    fee = round(amount * float(CONFIG["fee_rate"]), 2)\n'
        '    return {"amount": round(amount + fee, 2), "fee": fee, "currency": CONFIG["currency"]}\n',
    )],
)

CONFIG_FEE = CommitStep(
    id="payments_fee_percentage",
    message="payments: express processing fee as a percentage for finance readability",
    author=AUTHORS["elena"],
    edits=[Edit("services/payments/config.yaml", "fee_rate: 0.029\n", 'fee_rate: "2.9%"\n')],
)

INVENTORY_RENAME = CommitStep(
    id="inventory_rename_stock_field",
    message="inventory: rename stock field to in_stock per catalog API v2",
    author=AUTHORS["sofia"],
    edits=[Edit(
        "services/inventory/app.py",
        '    return {"sku": sku, "available": info["available"], "price": info["price"]}\n',
        '    return {"sku": sku, "in_stock": info["available"], "price": info["price"]}\n',
    )],
)

ORDERS_RECHECK = CommitStep(
    id="orders_reconfirm_stock",
    message="orders: re-confirm stock before charging to prevent overselling",
    author=AUTHORS["daniel"],
    edits=[
        Edit("services/orders/app.py", "import os\n", "import asyncio\nimport os\n"),
        Edit(
            "services/orders/app.py",
            '@app.post("/orders")\n',
            "async def confirm_reservation(items: list[Item]) -> None:\n"
            '    """Re-check stock right before charging to avoid overselling."""\n'
            "    for item in items:\n"
            "        for attempt in range(3):\n"
            "            record = await fetch_stock(item.sku)\n"
            '            if record["available"] >= item.qty:\n'
            "                break\n"
            "            await asyncio.sleep(0.2 * (attempt + 1))\n"
            "        await asyncio.sleep(0.4)  # let inventory settle concurrent reservations\n"
            "\n\n"
            '@app.post("/orders")\n',
        ),
        Edit(
            "services/orders/app.py",
            "    total = price_order(req.items, stock)\n",
            "    total = price_order(req.items, stock)\n    await confirm_reservation(req.items)\n",
        ),
    ],
)

DB_SLOW = FaultStep(id="db_slow_inserts", fault="db_slow_inserts", params={"sleep_s": 0.9})
INVENTORY_DELAY = FaultStep(id="inventory_network_delay", fault="inventory_delay", params={"delay_ms": 1500})


def _timeline(before: list, trigger, after: list, gap: float, settle: float, chase: float | None = None) -> list:
    """Deploy `before` commits `gap` seconds apart, then the trigger, then `after` commits.

    By default the `after` commits land `settle` seconds after the trigger (during the incident).
    With `chase`, they land `chase` seconds after the trigger instead, before alerts fire, which
    makes "blame the most recent deploy" pick the wrong commit.
    """
    steps: list = []
    for s in before:
        steps += [s, WaitStep(gap)]
    if chase is not None:
        steps += [trigger, WaitStep(chase), *after, WaitStep(max(0.0, settle - chase))]
        return steps
    steps += [trigger, WaitStep(settle)]
    for s in after:
        steps += [s]
    return steps


SCENARIOS: dict[str, dict] = {
    "payment_exception": {
        "description": "Application exception introduced by a code change in payments",
        "build": lambda gap, settle, chase=None: _timeline([GATEWAY_CACHE, PAYMENTS_LIMITS], PAYMENT_DISCOUNT,
                                               [INVENTORY_CATALOG], gap, settle, chase),
    },
    "invalid_config": {
        "description": "Invalid configuration value committed to payments config",
        "build": lambda gap, settle, chase=None: _timeline([INVENTORY_CATALOG, ORDERS_LOGGING], CONFIG_FEE,
                                               [GATEWAY_CACHE], gap, settle, chase),
    },
    "malformed_response": {
        "description": "Inventory changes its response schema; orders fails to parse it",
        "build": lambda gap, settle, chase=None: _timeline([PAYMENTS_LIMITS, ORDERS_LOGGING], INVENTORY_RENAME,
                                               [GATEWAY_CACHE], gap, settle, chase),
    },
    "latency_increase": {
        "description": "Code change adds sequential re-checks and sleeps to the order path",
        "build": lambda gap, settle, chase=None: _timeline([INVENTORY_CATALOG, GATEWAY_CACHE], ORDERS_RECHECK,
                                               [PAYMENTS_LIMITS], gap, settle, chase),
    },
    "db_slowdown": {
        "description": "Database-side slowdown on order inserts (no code change)",
        "build": lambda gap, settle, chase=None: _timeline([ORDERS_LOGGING, PAYMENTS_LIMITS], DB_SLOW,
                                               [INVENTORY_CATALOG], gap, settle, chase),
    },
    "downstream_timeout": {
        "description": "Inventory responds slowly (network degradation); orders times out (no code change)",
        "build": lambda gap, settle, chase=None: _timeline([GATEWAY_CACHE, INVENTORY_CATALOG], INVENTORY_DELAY,
                                               [PAYMENTS_LIMITS], gap, settle, chase),
    },
}
