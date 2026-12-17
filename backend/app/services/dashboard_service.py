from datetime import datetime
from zoneinfo import ZoneInfo

from app.models.attendance import Attendance
from app.models.face_embedding import FaceEmbedding
from app.models.student import Student
from sqlalchemy.orm import Session


def get_dashboard_stats(
    db: Session,
    institute_id: int,
    institute_timezone: str = "Asia/Kolkata",
) -> dict:
    students = (
        db.query(Student)
        .filter(Student.institute_id == institute_id)
        .count()
    )

    registered_faces = (
        db.query(FaceEmbedding)
        .filter(
            FaceEmbedding.institute_id == institute_id,
            FaceEmbedding.is_active == True,
        )
        .count()
    )

    tz = ZoneInfo(institute_timezone or "Asia/Kolkata")
    today_local = datetime.now(tz).date()

    today_attendance = (
        db.query(Attendance)
        .filter(
            Attendance.institute_id == institute_id,
            Attendance.attendance_date == today_local,
        )
        .count()
    )

    unknown_faces = 0

    return {
        "students": students,
        "today_attendance": today_attendance,
        "registered_faces": registered_faces,
        "unknown_faces": unknown_faces,
        "recent_attendance": [],
    }
