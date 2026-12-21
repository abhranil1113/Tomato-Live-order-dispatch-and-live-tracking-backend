from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.security import create_access_token, hash_password
from app.models import Restaurant, Rider, User
from app.schemas import EvalActorsIn
from app.services.locations import ingest_rider_location

router = APIRouter(prefix="/eval", tags=["Evaluation Hooks"])


def _enabled():
    if not settings.enable_eval_endpoints:
        raise HTTPException(status_code=404, detail="Evaluation endpoints are disabled")


@router.post("/actors")
def create_eval_actors(payload: EvalActorsIn, db: Session = Depends(get_db)):
    _enabled()
    near_lat = payload.near["lat"]
    near_lng = payload.near["lng"]
    # Eval actors authenticate via JWT tokens, not passwords. Hash once per
    # batch so creating 100 riders + 200 customers does not time out.
    shared_password_hash = hash_password(str(uuid4()) + "Aa9!")
    rider_output = []
    restaurant_output = []
    customer_output = []
    rider_locations = []

    for index in range(payload.riders):
        actor_id = str(uuid4())
        user = User(
            id=actor_id,
            email=f"eval+rider-{actor_id}@tomato.local",
            full_name=f"Evaluation Rider {index + 1}",
            password_hash=shared_password_hash,
            role="rider",
        )
        db.add(user)
        db.add(Rider(id=actor_id, capacity=payload.rider_capacity, is_available=True))
        # Deterministic small offsets prevent all riders from sharing one exact GEO point.
        lat = near_lat + ((index % 10) - 4.5) * 0.00015
        lng = near_lng + ((index // 10) - 2.0) * 0.00015
        rider_locations.append((actor_id, lat, lng))
        rider_output.append({"id": actor_id, "token": create_access_token(actor_id, "rider"), "capacity": payload.rider_capacity})

    for index in range(payload.restaurants):
        actor_id = str(uuid4())
        user = User(
            id=actor_id,
            email=f"eval+restaurant-{actor_id}@tomato.local",
            full_name=f"Evaluation Restaurant {index + 1}",
            password_hash=shared_password_hash,
            role="restaurant",
        )
        db.add(user)
        db.add(Restaurant(
            id=actor_id,
            name=f"Tomato Test Kitchen {index + 1}",
            lat=near_lat + (index * 0.0002),
            lng=near_lng + (index * 0.0002),
            is_active=True,
        ))
        restaurant_output.append({"id": actor_id, "token": create_access_token(actor_id, "restaurant")})

    for index in range(payload.customers):
        actor_id = str(uuid4())
        db.add(User(
            id=actor_id,
            email=f"eval+customer-{actor_id}@tomato.local",
            full_name=f"Evaluation Customer {index + 1}",
            password_hash=shared_password_hash,
            role="customer",
        ))
        customer_output.append({"id": actor_id, "token": create_access_token(actor_id, "customer")})

    db.commit()
    # Seed riders as online at the evaluation center so dispatch can begin
    # immediately. Subsequent pings are written through the normal location API.
    for rider_id, lat, lng in rider_locations:
        ingest_rider_location(db, rider_id, lat, lng)

    return {"riders": rider_output, "restaurants": restaurant_output, "customers": customer_output}
