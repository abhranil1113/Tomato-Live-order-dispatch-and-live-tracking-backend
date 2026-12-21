"""Create the first admin using ADMIN_EMAIL, ADMIN_PASSWORD and ADMIN_NAME env vars."""
import os

from sqlalchemy import select

from app.core.database import SessionLocal
from app.core.security import hash_password
from app.models import User


def main():
    email = os.environ.get("ADMIN_EMAIL", "").strip().lower()
    password = os.environ.get("ADMIN_PASSWORD", "")
    name = os.environ.get("ADMIN_NAME", "Tomato Live Admin")
    if not email or len(password) < 10:
        raise SystemExit("Set ADMIN_EMAIL and ADMIN_PASSWORD (at least 10 characters).")
    with SessionLocal() as db:
        if db.scalar(select(User.id).where(User.email == email)):
            raise SystemExit("An account with ADMIN_EMAIL already exists.")
        user = User(email=email, full_name=name, password_hash=hash_password(password), role="admin")
        db.add(user)
        db.commit()
        print(f"Created admin user: {user.email} ({user.id})")


if __name__ == "__main__":
    main()
