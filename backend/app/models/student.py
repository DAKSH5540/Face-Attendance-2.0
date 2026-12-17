from app.database.base import Base
from sqlalchemy import (
    Column,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    String,
    UniqueConstraint,
)


class Student(Base):

    __tablename__ = "students"
    __table_args__ = (
        UniqueConstraint(
            "institute_id", "roll_number", name="uq_students_institute_roll_number"
        ),
        UniqueConstraint("institute_id", "id", name="uq_students_institute_id_id"),
        ForeignKeyConstraint(
            ["institute_id", "class_id"],
            ["classes.institute_id", "classes.id"],
            name="fk_students_institute_class",
        ),
        ForeignKeyConstraint(
            ["institute_id", "class_id", "section_id"],
            ["sections.institute_id", "sections.class_id", "sections.id"],
            name="fk_students_institute_class_section",
        ),
    )

    id = Column(Integer, primary_key=True)

    institute_id = Column(
        Integer, ForeignKey("institutes.id"), nullable=False, index=True
    )

    roll_number = Column(String, nullable=False)

    name = Column(String, nullable=False)

    class_id = Column(Integer, nullable=False)

    section_id = Column(Integer, nullable=False)

    parent_name = Column(String)

    parent_phone = Column(String)

    status = Column(String, default="ACTIVE")
