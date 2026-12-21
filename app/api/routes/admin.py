from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import require_roles
from app.core.database import get_db
from app.core.security import create_access_token, hash_password
from app.models import Restaurant, Rider, User
from app.schemas import AdminUserCreateIn

router = APIRouter(prefix="/admin", tags=["Administration"])


@router.post("/users", status_code=201)
def create_staff_user(payload: AdminUserCreateIn, admin: User = Depends(require_roles("admin")), db: Session = Depends(get_db)):
    email = str(payload.email).lower()
    if db.scalar(select(User.id).where(User.email == email)):
        raise HTTPException(status_code=409, detail="Email already exists")
    user = User(email=email, full_name=payload.full_name.strip(), password_hash=hash_password(payload.password), role=payload.role)
    db.add(user)
    db.flush()
    if payload.role == "rider":
        db.add(Rider(id=user.id, capacity=payload.rider_capacity, is_available=True))
    elif payload.role == "restaurant":
        db.add(Restaurant(id=user.id, name=payload.restaurant_name, lat=payload.restaurant_lat, lng=payload.restaurant_lng, is_active=True))
    db.commit()
    db.refresh(user)
    return {"id": user.id, "email": user.email, "role": user.role, "access_token": create_access_token(user.id, user.role)}
