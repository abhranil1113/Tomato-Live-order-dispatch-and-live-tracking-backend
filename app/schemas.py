from typing import Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator


class SignupIn(BaseModel):
    email: EmailStr
    password: str = Field(min_length=10, max_length=128)
    full_name: str = Field(min_length=2, max_length=120)
    role: Literal["customer", "restaurant", "rider"] = "customer"
    restaurant_name: str | None = Field(default=None, max_length=160)
    restaurant_lat: float | None = Field(default=None, ge=-90, le=90)
    restaurant_lng: float | None = Field(default=None, ge=-180, le=180)
    rider_capacity: int = Field(default=2, ge=1, le=5)

    @model_validator(mode="after")
    def validate_role_fields(self):
        if self.role == "restaurant":
            if not self.restaurant_name or self.restaurant_lat is None or self.restaurant_lng is None:
                raise ValueError("Restaurant signup requires restaurant_name, restaurant_lat and restaurant_lng")
        return self


class LoginIn(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=128)


class UserOut(BaseModel):
    id: str
    email: EmailStr
    full_name: str
    role: str


class AuthOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    user: UserOut


class OrderItemIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    quantity: int = Field(ge=1, le=50)
    unit_price_paise: int = Field(ge=1, le=2_000_000)


class OrderCreateIn(BaseModel):
    restaurant_id: str
    items: list[OrderItemIn] = Field(min_length=1, max_length=30)
    delivery_lat: float = Field(ge=-90, le=90)
    delivery_lng: float = Field(ge=-180, le=180)
    delivery_fee_paise: int | None = Field(default=None, ge=0, le=100_000)
    customer_note: str | None = Field(default=None, max_length=500)

    @property
    def subtotal_paise(self) -> int:
        return sum(item.quantity * item.unit_price_paise for item in self.items)


class OrderStatusIn(BaseModel):
    status: Literal["ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED"]


class LocationIn(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)
    heading: float | None = Field(default=None, ge=0, lt=360)
    speed_kmh: float | None = Field(default=None, ge=0, le=200)


class EvalActorsIn(BaseModel):
    riders: int = Field(ge=0, le=500)
    restaurants: int = Field(ge=0, le=100)
    customers: int = Field(ge=0, le=1000)
    near: dict[str, float]
    rider_capacity: int = Field(default=2, ge=1, le=5)

    @model_validator(mode="after")
    def validate_near(self):
        if "lat" not in self.near or "lng" not in self.near:
            raise ValueError("near must include lat and lng")
        if not -90 <= self.near["lat"] <= 90 or not -180 <= self.near["lng"] <= 180:
            raise ValueError("near coordinates are out of range")
        return self


class SupportAskIn(BaseModel):
    order_id: str
    question: str = Field(min_length=3, max_length=1000)


class RazorpayOrderIn(BaseModel):
    order_id: str


class AdminUserCreateIn(BaseModel):
    email: EmailStr
    password: str = Field(min_length=10, max_length=128)
    full_name: str = Field(min_length=2, max_length=120)
    role: Literal["restaurant", "rider", "admin"]
    restaurant_name: str | None = None
    restaurant_lat: float | None = Field(default=None, ge=-90, le=90)
    restaurant_lng: float | None = Field(default=None, ge=-180, le=180)
    rider_capacity: int = Field(default=2, ge=1, le=5)

    @model_validator(mode="after")
    def check_restaurant(self):
        if self.role == "restaurant" and (not self.restaurant_name or self.restaurant_lat is None or self.restaurant_lng is None):
            raise ValueError("Restaurant creation requires restaurant_name and coordinates")
        return self


class ConfigResponse(BaseModel):
    model_config = ConfigDict(extra="allow")
