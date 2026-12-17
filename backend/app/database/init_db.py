import app.models.attendance
from app.database.base import Base
from app.database.database import engine
from app.models.admin import Admin
from app.models.classroom import Classroom
from app.models.face_embedding import FaceEmbedding
from app.models.section import Section
from app.models.student import Student

Base.metadata.create_all(bind=engine)

print("Database Initialized Successfully")
