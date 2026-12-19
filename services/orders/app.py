"""Order service: validates stock, persists orders, and requests payment."""

import os

import httpx
from fastapi import FastAPI, HTTPException
from opentelemetry import trace
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel

from common.telemetry import DownstreamError, propagation_headers, setup

INVENTORY_URL = os.getenv("INVENTORY_URL", "http://inventory:8000")
PAYMENTS_URL = os.getenv("PAYMENTS_URL", "http://payments:8000")
DOWNSTREAM_TIMEOUT = float(os.getenv("DOWNSTREAM_TIMEOUT_S", "1.0"))
DATABASE_URL = os.getenv("SHOP_DATABASE_URL", "postgresql://irp:irp@postgres:5432/shop")

app = FastAPI(title="orders")
log = setup("orders", app)
tracer = trace.get_tracer("orders")
client = httpx.AsyncClient(timeout=DOWNSTREAM_TIMEOUT)
pool = AsyncConnectionPool(DATABASE_URL, min_size=1, max_size=10, open=False)


class Item(BaseModel):
    sku: str
    qty: int = 1


class OrderRequest(BaseModel):
    user_id: str
    items: list[Item]
    discount_code: str | None = None


@app.on_event("startup")
async def startup() -> None:
    await pool.open()
    async with pool.connection() as conn:
        await conn.execute(
            """CREATE TABLE IF NOT EXISTS orders (
                id SERIAL PRIMARY KEY,
                user_id TEXT NOT NULL,
                total NUMERIC(12, 2) NOT NULL,
                status TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )"""
        )


async def fetch_stock(sku: str) -> dict:
    try:
        resp = await client.get(f"{INVENTORY_URL}/stock/{sku}", headers=propagation_headers())
    except httpx.TimeoutException as exc:
        raise DownstreamError(f"inventory timed out after {DOWNSTREAM_TIMEOUT}s for sku {sku}") from exc
    if resp.status_code >= 500:
        raise DownstreamError(f"inventory returned {resp.status_code} for sku {sku}")
    if resp.status_code == 404:
        raise HTTPException(status_code=404, detail=f"unknown sku {sku}")
    return resp.json()


def price_order(items: list[Item], stock: dict[str, dict]) -> float:
    total = 0.0
    for item in items:
        record = stock[item.sku]
        if record["available"] < item.qty:
            raise HTTPException(status_code=409, detail=f"insufficient stock for {item.sku}")
        total += record["price"] * item.qty
    return round(total, 2)


async def insert_order(user_id: str, total: float) -> int:
    with tracer.start_as_current_span(
        "db.insert_order",
        attributes={"db.system": "postgresql", "db.statement": "INSERT INTO orders ..."},
    ):
        async with pool.connection() as conn:
            cur = await conn.execute(
                "INSERT INTO orders (user_id, total, status) VALUES (%s, %s, 'pending') RETURNING id",
                (user_id, total),
            )
            row = await cur.fetchone()
            return row[0]


async def update_status(order_id: int, status: str) -> None:
    with tracer.start_as_current_span("db.update_order", attributes={"db.system": "postgresql"}):
        async with pool.connection() as conn:
            await conn.execute("UPDATE orders SET status = %s WHERE id = %s", (status, order_id))


async def request_payment(order_id: int, req: OrderRequest, total: float) -> dict:
    try:
        resp = await client.post(
            f"{PAYMENTS_URL}/charges",
            json={
                "order_id": order_id,
                "user_id": req.user_id,
                "amount": total,
                "discount_code": req.discount_code,
            },
            headers=propagation_headers(),
        )
    except httpx.TimeoutException as exc:
        raise DownstreamError(f"payments timed out after {DOWNSTREAM_TIMEOUT}s") from exc
    if resp.status_code >= 500:
        raise DownstreamError(f"payments returned {resp.status_code}: {resp.text[:200]}")
    return resp.json()


@app.post("/orders")
async def create_order(req: OrderRequest):
    stock = {item.sku: await fetch_stock(item.sku) for item in req.items}
    total = price_order(req.items, stock)
    order_id = await insert_order(req.user_id, total)
    charge = await request_payment(order_id, req, total)
    await update_status(order_id, "paid")
    return {"order_id": order_id, "total": total, "charge": charge, "status": "paid"}


@app.get("/orders/{order_id}")
async def get_order(order_id: int):
    async with pool.connection() as conn:
        cur = await conn.execute("SELECT id, user_id, total, status FROM orders WHERE id = %s", (order_id,))
        row = await cur.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="order not found")
    return {"order_id": row[0], "user_id": row[1], "total": float(row[2]), "status": row[3]}
