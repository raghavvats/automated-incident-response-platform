"""API gateway: public entrypoint that fans requests out to internal services."""

import os

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from common.telemetry import propagation_headers, setup

ORDERS_URL = os.getenv("ORDERS_URL", "http://orders:8000")
INVENTORY_URL = os.getenv("INVENTORY_URL", "http://inventory:8000")
UPSTREAM_TIMEOUT = float(os.getenv("UPSTREAM_TIMEOUT_S", "5"))

app = FastAPI(title="gateway")
log = setup("gateway", app)
client = httpx.AsyncClient(timeout=UPSTREAM_TIMEOUT)


class Item(BaseModel):
    sku: str
    qty: int = 1


class CheckoutRequest(BaseModel):
    user_id: str
    items: list[Item]
    discount_code: str | None = None


@app.post("/api/checkout")
async def checkout(req: CheckoutRequest):
    try:
        resp = await client.post(
            f"{ORDERS_URL}/orders", json=req.model_dump(), headers=propagation_headers()
        )
    except httpx.TimeoutException:
        log.warning("orders timed out", extra={"fields": {"endpoint": "/api/checkout", "upstream": "orders"}})
        return JSONResponse({"error": "upstream timeout", "upstream": "orders"}, status_code=504)
    if resp.status_code >= 500:
        log.warning(
            "orders returned %s",
            resp.status_code,
            extra={"fields": {"endpoint": "/api/checkout", "upstream": "orders", "upstream_status": resp.status_code}},
        )
        return JSONResponse({"error": "upstream error", "upstream": "orders"}, status_code=502)
    return JSONResponse(resp.json(), status_code=resp.status_code)


@app.get("/api/products")
async def products():
    resp = await client.get(f"{INVENTORY_URL}/products", headers=propagation_headers())
    return JSONResponse(resp.json(), status_code=resp.status_code)


@app.get("/api/orders/{order_id}")
async def get_order(order_id: int):
    resp = await client.get(f"{ORDERS_URL}/orders/{order_id}", headers=propagation_headers())
    return JSONResponse(resp.json(), status_code=resp.status_code)
