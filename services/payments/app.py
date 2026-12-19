"""Payment service: computes and captures charges for orders."""

import uuid
from pathlib import Path

import yaml
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from common.telemetry import setup

CONFIG = yaml.safe_load((Path(__file__).parent / "config.yaml").read_text())

app = FastAPI(title="payments")
log = setup("payments", app)


class ChargeRequest(BaseModel):
    order_id: int
    user_id: str
    amount: float
    discount_code: str | None = None


def compute_charge(req: ChargeRequest) -> dict:
    if req.amount > CONFIG["max_amount"]:
        raise HTTPException(status_code=422, detail="amount exceeds limit")
    fee = round(req.amount * float(CONFIG["fee_rate"]), 2)
    return {"amount": round(req.amount + fee, 2), "fee": fee, "currency": CONFIG["currency"]}


@app.post("/charges")
def create_charge(req: ChargeRequest):
    charge = compute_charge(req)
    return {"charge_id": uuid.uuid4().hex[:12], "order_id": req.order_id, "status": "captured", **charge}
