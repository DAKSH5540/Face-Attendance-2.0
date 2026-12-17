"""Central SQLAlchemy model registry so all tables and foreign keys load onto Base.metadata."""

from app.models.admin import Admin
from app.models.attendance import Attendance
from app.models.audit_log import AuditLog
from app.models.classroom import Classroom
from app.models.device import Device
from app.models.device_attendance_ack import DeviceAttendanceAck
from app.models.device_enrollment import DeviceEnrollment
from app.models.email_verification_token import EmailVerificationToken
from app.models.embedding_sync_change import EmbeddingSyncChange
from app.models.face_embedding import FaceEmbedding
from app.models.institute import Institute
from app.models.institute_invitation import InstituteInvitation
from app.models.institute_membership import InstituteMembership
from app.models.section import Section
from app.models.student import Student
from app.models.student_sync_change import StudentSyncChange
from app.models.user import User

__all__ = [
    "Admin",
    "Attendance",
    "AuditLog",
    "Classroom",
    "Device",
    "DeviceAttendanceAck",
    "DeviceEnrollment",
    "EmailVerificationToken",
    "EmbeddingSyncChange",
    "FaceEmbedding",
    "Institute",
    "InstituteInvitation",
    "InstituteMembership",
    "Section",
    "Student",
    "StudentSyncChange",
    "User",
]
