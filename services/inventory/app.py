"""Inventory service: product catalog and stock levels."""

import asyncio
import os

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from common.telemetry import setup

app = FastAPI(title="inventory")
log = setup("inventory", app)

CATALOG = {
    "sku-100": {"name": "Mechanical keyboard", "price": 89.0, "available": 10_000},
    "sku-200": {"name": "USB-C hub", "price": 39.5, "available": 10_000},
    "sku-300": {"name": "27in monitor", "price": 279.0, "available": 10_000},
    "sku-400": {"name": "Laptop stand", "price": 45.0, "available": 10_000},
    "sku-500": {"name": "Webcam", "price": 64.0, "available": 10_000},
}

# Runtime fault injection used only by the isolated demo environment to simulate
# infrastructure problems (e.g. a degraded network path) that are not code changes.
FAULTS_ENABLED = os.getenv("DEMO_FAULTS", "0") == "1"
faults = {"delay_ms": 0}


class FaultConfig(BaseModel):
    delay_ms: int = 0


@app.get("/products")
async def products():
    return [{"sku": sku, **info} for sku, info in CATALOG.items()]


@app.get("/stock/{sku}")
async def stock(sku: str):
    if faults["delay_ms"]:
        await asyncio.sleep(faults["delay_ms"] / 1000)
    info = CATALOG.get(sku)
    if info is None:
        raise HTTPException(status_code=404, detail="unknown sku")
    return {"sku": sku, "available": info["available"], "price": info["price"]}


@app.post("/__faults")
async def set_faults(cfg: FaultConfig):
    if not FAULTS_ENABLED:
        raise HTTPException(status_code=403, detail="fault injection disabled")
    faults["delay_ms"] = cfg.delay_ms
    log.info("fault configuration updated", extra={"fields": {"faults": faults}})
    return faults
