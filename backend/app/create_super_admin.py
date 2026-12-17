"""One-time CLI to bootstrap the initial Platform Super Admin account.

Run from backend/:
    ../venv/bin/python -m app.create_super_admin --email <email> --name "<Name>"
"""

import argparse
import getpass
import sys

from app.core.security import hash_password
from app.database.database import SessionLocal
from app.models.audit_log import AuditLog
from app.models.user import User


def bootstrap_super_admin(email: str, name: str, password: str) -> int:
    """Create the initial Platform Super Admin transactionally if none exists."""
    normalized_email = email.strip()
    cleaned_name = name.strip()

    if not normalized_email:
        raise ValueError("Email must not be empty.")
    if not cleaned_name:
        raise ValueError("Name must not be empty.")
    if len(password) < 8:
        raise ValueError("Password must be at least 8 characters long.")

    db = SessionLocal()
    try:
        existing_super_admin = (
            db.query(User).filter(User.is_platform_super_admin == True).first()
        )
        if existing_super_admin is not None:
            raise RuntimeError(
                "Bootstrap refused: a Platform Super Admin already exists."
            )

        existing_user = db.query(User).filter(User.email == normalized_email).first()
        if existing_user is not None:
            raise RuntimeError(
                f"Bootstrap refused: a regular user with email {normalized_email!r} already exists. "
                "Promoting an existing user requires a separate explicitly authorized procedure."
            )

        user = User(
            name=cleaned_name,
            email=normalized_email,
            password_hash=hash_password(password),
            is_platform_super_admin=True,
            is_active=True,
            token_version=1,
        )
        db.add(user)
        db.flush()

        audit = AuditLog(
            institute_id=None,
            actor_user_id=user.id,
            actor_device_id=None,
            action="BOOTSTRAP_PLATFORM_SUPER_ADMIN",
            entity_type="user",
            entity_id=str(user.id),
            details={"email": user.email},
        )
        db.add(audit)
        db.commit()
        return user.id
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Bootstrap the initial Platform Super Admin account."
    )
    parser.add_argument("--email", required=True, help="Super Admin email address")
    parser.add_argument("--name", required=True, help="Super Admin display name")
    args = parser.parse_args()

    password = getpass.getpass("Password: ")
    confirm = getpass.getpass("Confirm password: ")
    if password != confirm:
        print("Error: passwords do not match.", file=sys.stderr)
        return 1

    try:
        user_id = bootstrap_super_admin(args.email, args.name, password)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(f"Platform Super Admin created successfully (user_id={user_id}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
