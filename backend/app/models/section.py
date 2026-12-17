from app.database.base import Base
from sqlalchemy import (
    Column,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    String,
    UniqueConstraint,
)


class Section(Base):

    __tablename__ = "sections"
    __table_args__ = (
        UniqueConstraint(
            "institute_id",
            "class_id",
            "name",
            name="uq_sections_institute_class_name",
        ),
        UniqueConstraint("institute_id", "id", name="uq_sections_institute_id_id"),
        UniqueConstraint(
            "institute_id", "class_id", "id", name="uq_sections_institute_class_id"
        ),
        ForeignKeyConstraint(
            ["institute_id", "class_id"],
            ["classes.institute_id", "classes.id"],
            name="fk_sections_institute_class",
        ),
    )

    id = Column(Integer, primary_key=True)

    institute_id = Column(
        Integer, ForeignKey("institutes.id"), nullable=False, index=True
    )

    name = Column(String, nullable=False)

    class_id = Column(Integer, nullable=False)
