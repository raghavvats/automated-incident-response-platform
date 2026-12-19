"""Synthetic traffic generator.

Sends a steady mix of checkout and catalog requests through the gateway on behalf of a
fixed pool of synthetic users, so impact estimation can count distinct affected users.
"""

import asyncio
import os
import random
import time
import uuid

import httpx

GATEWAY_URL = os.getenv("GATEWAY_URL", "http://gateway:8000")
RPS = float(os.getenv("TRAFFIC_RPS", "8"))
USERS = [f"user-{i:03d}" for i in range(1, int(os.getenv("TRAFFIC_USERS", "60")) + 1)]
SKUS = ["sku-100", "sku-200", "sku-300", "sku-400", "sku-500"]
DISCOUNTS = [None, None, None, "WELCOME10", "SPRING5"]

stats = {"ok": 0, "error": 0}


async def one_request(client: httpx.AsyncClient, rng: random.Random) -> None:
    user = rng.choice(USERS)
    headers = {"x-user-id": user, "x-request-id": uuid.uuid4().hex[:16]}
    try:
        if rng.random() < 0.8:
            items = [{"sku": rng.choice(SKUS), "qty": rng.randint(1, 3)} for _ in range(rng.randint(1, 3))]
            body = {"user_id": user, "items": items, "discount_code": rng.choice(DISCOUNTS)}
            resp = await client.post(f"{GATEWAY_URL}/api/checkout", json=body, headers=headers)
        else:
            resp = await client.get(f"{GATEWAY_URL}/api/products", headers=headers)
        stats["ok" if resp.status_code < 500 else "error"] += 1
    except httpx.HTTPError:
        stats["error"] += 1


async def main() -> None:
    rng = random.Random(int(os.getenv("TRAFFIC_SEED", "7")))
    interval = 1.0 / RPS
    last_report = time.monotonic()
    async with httpx.AsyncClient(timeout=10) as client:
        while True:
            asyncio.create_task(one_request(client, rng))
            await asyncio.sleep(interval * rng.uniform(0.5, 1.5))
            if time.monotonic() - last_report > 30:
                print(f"traffic: ok={stats['ok']} error={stats['error']}", flush=True)
                last_report = time.monotonic()


if __name__ == "__main__":
    asyncio.run(main())
