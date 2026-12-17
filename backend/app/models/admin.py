from app.database.base import Base
from sqlalchemy import Column, Integer, String


class Admin(Base):
    __tablename__ = "admins"

    id = Column(Integer, primary_key=True)

    name = Column(String, nullable=False)

    email = Column(String, unique=True, index=True, nullable=False)

    password_hash = Column(String, nullable=False)
