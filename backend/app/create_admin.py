from app.core.security import hash_password
from app.database.database import SessionLocal
from app.models.admin import Admin

db = SessionLocal()

existing_admin = db.query(Admin).filter(Admin.email == "admin@school.com").first()

if existing_admin:
    print("Admin already exists")
else:
    admin = Admin(
        name="Administrator",
        email="admin@school.com",
        password_hash=hash_password("admin123"),
    )

    db.add(admin)
    db.commit()

    print("Admin created successfully")
