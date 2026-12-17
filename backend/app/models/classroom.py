from app.database.base import Base
from sqlalchemy import Column, ForeignKey, Integer, String, UniqueConstraint


class Classroom(Base):

    __tablename__ = "classes"
    __table_args__ = (
        UniqueConstraint(
            "institute_id", "name", name="uq_classes_institute_name"
        ),
        UniqueConstraint("institute_id", "id", name="uq_classes_institute_id_id"),
    )

    id = Column(Integer, primary_key=True)

    institute_id = Column(
        Integer, ForeignKey("institutes.id"), nullable=False, index=True
    )

    name = Column(String, nullable=False)
