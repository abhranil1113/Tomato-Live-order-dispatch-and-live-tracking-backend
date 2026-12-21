"""Create a configurable order/rider load against a running Tomato Live API.

Example:
  python scripts/simulate_load.py --base-url http://localhost:8000 --orders 200 --riders 100 --duration-seconds 120
"""

import argparse
import asyncio
import hashlib
import hmac
import json
import math
import random
import time
import uuid
from typing import Any

import httpx


async def request(client: httpx.AsyncClient, method: str, path: str, **kwargs) -> Any:
    response = await client.request(method, path, **kwargs)
    if response.is_error:
        raise RuntimeError(f"{method} {path} failed ({response.status_code}): {response.text}")
    return response.json() if response.content else None


def signed_header(event: dict, secret: str) -> tuple[str, str]:
    raw = json.dumps(event, separators=(",", ":")).encode("utf-8")
    timestamp = str(int(time.time()))
    digest = hmac.new(secret.encode(), timestamp.encode() + b"." + raw, hashlib.sha256).hexdigest()
    return raw.decode("utf-8"), f"t={timestamp},v1={digest}"


async def main(args):
    base_url = args.base_url.rstrip("/")
    near = {"lat": args.lat, "lng": args.lng}
    async with httpx.AsyncClient(base_url=base_url, timeout=60) as client:
        actors = await request(
            client,
            "POST",
            "/api/eval/actors",
            json={
                "riders": args.riders,
                "restaurants": 1,
                "customers": args.orders,
                "near": near,
                "rider_capacity": 2,
            },
        )
        riders = actors["riders"]
        customers = actors["customers"]
        restaurant = actors["restaurants"][0]
        print(f"Created {len(riders)} riders, {len(customers)} customers, 1 restaurant")

        stop_at = time.monotonic() + args.duration_seconds
        ping_sem = asyncio.Semaphore(max(1, min(args.concurrency, 4)))
        async def move_riders():
            ping_round = 0
            while time.monotonic() < stop_at:
                ping_round += 1
                async def ping(index, rider):
                    angle = (index / max(len(riders), 1)) * 2 * math.pi + ping_round * 0.08
                    lat = args.lat + math.sin(angle) * 0.004
                    lng = args.lng + math.cos(angle) * 0.004
                    async with ping_sem:
                        await request(
                            client,
                            "POST",
                            f"/api/riders/{rider['id']}/location",
                            headers={"Authorization": f"Bearer {rider['token']}"},
                            json={"lat": lat, "lng": lng, "heading": (index * 13 + ping_round * 5) % 360, "speed_kmh": 18 + (index % 12)},
                        )
                await asyncio.gather(*(ping(i, rider) for i, rider in enumerate(riders)))
                await asyncio.sleep(5)

        async def create_one(index: int, customer):
            auth = {"Authorization": f"Bearer {customer['token']}"}
            idempotency = f"sim-{uuid.uuid4()}"
            payload = {
                "restaurant_id": restaurant["id"],
                "items": [{"name": "Tomato Test Meal", "quantity": 1 + index % 2, "unit_price_paise": 14900}],
                "delivery_lat": args.lat + random.uniform(-0.01, 0.01),
                "delivery_lng": args.lng + random.uniform(-0.01, 0.01),
                "delivery_fee_paise": 3000,
            }
            order = await request(client, "POST", "/api/orders", headers={**auth, "Idempotency-Key": idempotency}, json=payload)
            event = {"id": f"sim-pay-{uuid.uuid4()}", "type": "payment.succeeded", "data": {"order_id": order["id"], "amount": order["total_paise"]}}
            raw, signature = signed_header(event, args.webhook_secret)
            await request(client, "POST", "/api/payments/webhook", content=raw, headers={"Content-Type": "application/json", "X-Signature": signature})
            restaurant_auth = {"Authorization": f"Bearer {restaurant['token']}"}
            await request(client, "POST", f"/api/orders/{order['id']}/status", headers=restaurant_auth, json={"status": "ACCEPTED"})
            await request(client, "POST", f"/api/orders/{order['id']}/status", headers=restaurant_auth, json={"status": "READY"})
            return order["id"]

        mover = asyncio.create_task(move_riders())
        accepted_offers = 0
        acceptance_conflicts = 0
        seen_offer_ids: set[str] = set()
        offer_sem = asyncio.Semaphore(max(1, min(args.concurrency, 4)))

        async def accept_offers():
            nonlocal accepted_offers, acceptance_conflicts
            while time.monotonic() < stop_at:
                async def check_rider(rider):
                    nonlocal accepted_offers, acceptance_conflicts
                    auth = {"Authorization": f"Bearer {rider['token']}"}
                    async with offer_sem:
                        try:
                            data = await request(client, "GET", f"/api/riders/{rider['id']}/offers", headers=auth)
                        except Exception:
                            return
                        for offer in (data or {}).get("offers", []):
                            offer_id = offer.get("offer_id")
                            if not offer_id or offer_id in seen_offer_ids:
                                continue
                            seen_offer_ids.add(offer_id)
                            resp = await client.post(
                                f"/api/riders/{rider['id']}/offers/{offer_id}/accept",
                                headers=auth,
                            )
                            if resp.status_code == 200:
                                accepted_offers += 1
                            elif resp.status_code == 409:
                                acceptance_conflicts += 1
                await asyncio.gather(*(check_rider(r) for r in riders))
                await asyncio.sleep(3)

        acceptor = asyncio.create_task(accept_offers())
        semaphore = asyncio.Semaphore(args.concurrency)
        async def bounded(index, customer):
            async with semaphore:
                return await create_one(index, customer)

        started = time.perf_counter()
        try:
            results = await asyncio.gather(
                *(bounded(i, customer) for i, customer in enumerate(customers)),
                return_exceptions=True,
            )
            elapsed = time.perf_counter() - started
            succeeded = [r for r in results if not isinstance(r, BaseException)]
            failures = [(i, r) for i, r in enumerate(results) if isinstance(r, BaseException)]
            print(f"Orders READY: {len(succeeded)}/{len(results)} in {elapsed:.1f}s ({len(succeeded) / max(elapsed, 0.001):.1f} orders/s)")
            if failures:
                print(f"Failed orders: {len(failures)}")
                for index, err in failures[:10]:
                    print(f"  order[{index}] failed: {err}")
            await asyncio.gather(mover, acceptor)
            print(f"Offers seen: {len(seen_offer_ids)} | Accepted: {accepted_offers} | Conflicts(409): {acceptance_conflicts}")
        finally:
            for bg in (mover, acceptor):
                if not bg.done():
                    bg.cancel()
                    try:
                        await bg
                    except asyncio.CancelledError:
                        pass
        if failures:
            raise SystemExit(1)
        print("Simulation completed. Inspect worker logs, rider offers, and order assignments.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Tomato Live 200-order / 100-rider simulator")
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--orders", type=int, default=200)
    parser.add_argument("--riders", type=int, default=100)
    parser.add_argument("--duration-seconds", type=int, default=120)
    parser.add_argument("--concurrency", type=int, default=20)
    parser.add_argument("--lat", type=float, default=22.5726)
    parser.add_argument("--lng", type=float, default=88.3639)
    parser.add_argument("--webhook-secret", default="whsec_aiopen_r2_test")
    arguments = parser.parse_args()
    asyncio.run(main(arguments))
