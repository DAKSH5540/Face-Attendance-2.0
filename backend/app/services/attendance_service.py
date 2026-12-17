import csv
from datetime import date, datetime, timedelta, timezone
import hashlib
import io
import json
from typing import Iterator, Optional
from zoneinfo import ZoneInfo

from app.database.database import SessionLocal
from app.models.attendance import Attendance
from app.models.classroom import Classroom
from app.models.device_attendance_ack import DeviceAttendanceAck
from app.models.institute import Institute
from app.models.section import Section
from app.models.student import Student
from sqlalchemy import case, func, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

ATTENDANCE_LOCK_NAMESPACE = 1002


class AttendanceServiceError(Exception):
    """Base error for attendance service domain validations."""


class ResourceNotFoundError(AttendanceServiceError, LookupError):
    """Raised when a student, class, section, or institute is not found in tenant."""


class StudentInactiveError(AttendanceServiceError, ValueError):
    """Raised when attempting to mark attendance for an inactive student."""


class InstituteNotApprovedError(AttendanceServiceError, ValueError):
    """Raised when the target institute is not in APPROVED status."""


class InvalidDateRangeError(AttendanceServiceError, ValueError):
    """Raised when date_from > date_to."""


def _acquire_student_attendance_lock(db: Session, student_id: int) -> None:
    """Serialize concurrent attendance writes for the same student on PostgreSQL."""
    bind = db.get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        db.execute(
            text("SELECT pg_advisory_xact_lock(:ns, :student_id)"),
            {"ns": ATTENDANCE_LOCK_NAMESPACE, "student_id": student_id},
        )


def _get_approved_institute(db: Session, institute_id: int) -> Institute:
    institute = db.query(Institute).filter(Institute.id == institute_id).first()
    if not institute:
        raise ResourceNotFoundError("Institute not found")
    if institute.status != "APPROVED":
        raise InstituteNotApprovedError(
            f"Institute is not approved (status: {institute.status})"
        )
    return institute


def _get_institute_local_date(institute: Institute, now_utc: Optional[datetime] = None) -> date:
    ref_utc = now_utc or datetime.now(timezone.utc)
    tz = ZoneInfo(institute.timezone or "Asia/Kolkata")
    return ref_utc.astimezone(tz).date()


def _validate_class_and_section_ownership(
    db: Session,
    institute_id: int,
    class_id: Optional[int] = None,
    section_id: Optional[int] = None,
) -> None:
    if class_id is not None:
        classroom = (
            db.query(Classroom)
            .filter(Classroom.id == class_id, Classroom.institute_id == institute_id)
            .first()
        )
        if not classroom:
            raise ResourceNotFoundError("Class not found")

    if section_id is not None:
        section = (
            db.query(Section)
            .filter(Section.id == section_id, Section.institute_id == institute_id)
            .first()
        )
        if not section:
            raise ResourceNotFoundError("Section not found")
        if class_id is not None and section.class_id != class_id:
            raise ResourceNotFoundError("Section does not belong to the specified class")


def _resolve_active_student_and_institute(
    db: Session,
    student_id: int,
    expected_institute_id: Optional[int] = None,
) -> tuple[Optional[Student], Optional[Institute], Optional[str]]:
    """Load student, verify active status and valid approved institute ownership."""
    query = db.query(Student).filter(Student.id == student_id)
    if expected_institute_id is not None:
        query = query.filter(Student.institute_id == expected_institute_id)

    student = query.first()
    if not student:
        return None, None, "Student not found"

    if student.status != "ACTIVE":
        return None, None, "Student is not active"

    if student.institute_id is None:
        return None, None, "Student has no assigned institute"

    institute = (
        db.query(Institute).filter(Institute.id == student.institute_id).first()
    )
    if not institute or institute.status != "APPROVED":
        return None, None, "Institute is not approved"

    return student, institute, None


def is_attendance_marked(
    student_id: int,
    db: Optional[Session] = None,
    institute_id: Optional[int] = None,
) -> bool:
    own_session = db is None
    session = SessionLocal() if own_session else db
    try:
        student, institute, err = _resolve_active_student_and_institute(
            session, student_id, expected_institute_id=institute_id
        )
        if err is not None:
            return False

        today_local = _get_institute_local_date(institute)

        attendance = (
            session.query(Attendance)
            .filter(
                Attendance.institute_id == student.institute_id,
                Attendance.student_id == student.id,
                Attendance.attendance_date == today_local,
            )
            .first()
        )
        return attendance is not None
    finally:
        if own_session:
            session.close()


def mark_attendance(
    student_id: int,
    db: Optional[Session] = None,
    institute_id: Optional[int] = None,
) -> dict:
    own_session = db is None
    session = SessionLocal() if own_session else db
    try:
        _acquire_student_attendance_lock(session, student_id)

        student, institute, err = _resolve_active_student_and_institute(
            session, student_id, expected_institute_id=institute_id
        )
        if err is not None:
            return {"success": False, "message": err}

        now_utc = datetime.now(timezone.utc)
        today_local = _get_institute_local_date(institute, now_utc=now_utc)

        existing = (
            session.query(Attendance)
            .filter(
                Attendance.institute_id == student.institute_id,
                Attendance.student_id == student.id,
                Attendance.attendance_date == today_local,
            )
            .first()
        )
        if existing is not None:
            return {"success": False, "message": "Attendance already marked today"}

        attendance = Attendance(
            institute_id=student.institute_id,
            student_id=student.id,
            attendance_date=today_local,
            check_in_time=now_utc,
            status=True,
        )
        session.add(attendance)
        session.commit()
        session.refresh(attendance)

        return {
            "success": True,
            "message": "Attendance marked successfully",
            "attendance_id": attendance.id,
        }
    except IntegrityError:
        session.rollback()
        return {"success": False, "message": "Attendance already marked today"}
    except Exception:
        session.rollback()
        raise
    finally:
        if own_session:
            session.close()


def _classify_event_conflict(
    existing_event: Attendance,
    student_id: int,
    attendance_date: date,
    status_value: bool,
) -> dict:
    same_payload = (
        existing_event.student_id == student_id
        and existing_event.attendance_date == attendance_date
        and bool(existing_event.status) == bool(status_value)
    )
    if same_payload:
        return {
            "success": True,
            "outcome": "DUPLICATE_EVENT",
            "message": "Duplicate attendance event already recorded",
            "attendance_id": existing_event.id,
            "student_id": existing_event.student_id,
            "attendance_date": existing_event.attendance_date,
            "check_in_time": existing_event.check_in_time,
        }
    return {
        "success": False,
        "outcome": "EVENT_ID_PAYLOAD_MISMATCH",
        "message": "client_event_id already used with a different attendance payload",
        "attendance_id": existing_event.id,
        "student_id": student_id,
        "attendance_date": attendance_date,
        "check_in_time": None,
    }


def mark_attendance_for_tenant(
    db: Session,
    institute_id: int,
    student_id: int,
    *,
    marked_by_user_id: Optional[int] = None,
    client_event_id: Optional[str] = None,
    confidence_score: Optional[float] = None,
    status_value: bool = True,
) -> dict:
    """Mark tenant-scoped attendance with idempotency and advisory locking."""
    institute = _get_approved_institute(db, institute_id)

    student = (
        db.query(Student)
        .filter(Student.id == student_id, Student.institute_id == institute_id)
        .first()
    )
    if not student:
        raise ResourceNotFoundError("Student not found")
    if student.status != "ACTIVE":
        raise StudentInactiveError("Student is not active")

    _acquire_student_attendance_lock(db, student.id)

    now_utc = datetime.now(timezone.utc)
    today_local = _get_institute_local_date(institute, now_utc=now_utc)

    if client_event_id is not None:
        existing_event = (
            db.query(Attendance)
            .filter(
                Attendance.institute_id == institute_id,
                Attendance.client_event_id == client_event_id,
            )
            .first()
        )
        if existing_event is not None:
            return _classify_event_conflict(
                existing_event, student.id, today_local, status_value
            )

    existing_daily = (
        db.query(Attendance)
        .filter(
            Attendance.institute_id == institute_id,
            Attendance.student_id == student.id,
            Attendance.attendance_date == today_local,
        )
        .first()
    )
    if existing_daily is not None:
        return {
            "success": False,
            "outcome": "ALREADY_MARKED_TODAY",
            "message": "Attendance already marked today",
            "attendance_id": existing_daily.id,
            "student_id": student.id,
            "attendance_date": today_local,
            "check_in_time": existing_daily.check_in_time,
        }

    attendance = Attendance(
        institute_id=institute_id,
        student_id=student.id,
        device_id=None,
        marked_by_user_id=marked_by_user_id,
        attendance_date=today_local,
        check_in_time=now_utc,
        status=bool(status_value),
        confidence_score=confidence_score,
        client_event_id=client_event_id,
    )
    db.add(attendance)
    try:
        db.commit()
        db.refresh(attendance)
    except IntegrityError:
        db.rollback()
        if client_event_id is not None:
            existing_event = (
                db.query(Attendance)
                .filter(
                    Attendance.institute_id == institute_id,
                    Attendance.client_event_id == client_event_id,
                )
                .first()
            )
            if existing_event is not None:
                return _classify_event_conflict(
                    existing_event, student.id, today_local, status_value
                )
        existing_daily = (
            db.query(Attendance)
            .filter(
                Attendance.institute_id == institute_id,
                Attendance.student_id == student.id,
                Attendance.attendance_date == today_local,
            )
            .first()
        )
        if existing_daily is not None:
            return {
                "success": False,
                "outcome": "ALREADY_MARKED_TODAY",
                "message": "Attendance already marked today",
                "attendance_id": existing_daily.id,
                "student_id": student.id,
                "attendance_date": today_local,
                "check_in_time": existing_daily.check_in_time,
            }
        raise

    return {
        "success": True,
        "outcome": "CREATED",
        "message": "Attendance marked successfully",
        "attendance_id": attendance.id,
        "student_id": attendance.student_id,
        "attendance_date": attendance.attendance_date,
        "check_in_time": attendance.check_in_time,
    }


DEVICE_FUTURE_SKEW_LIMIT = timedelta(minutes=5)
DEVICE_MAX_OFFLINE_AGE = timedelta(days=30)


def compute_attendance_event_digest(
    *,
    institute_id: int,
    device_id: int,
    client_event_id: str,
    student_id: int,
    device_event_time: datetime,
    confidence_score: Optional[float] = None,
) -> str:
    """Compute canonical SHA-256 hex digest for a device attendance event identity."""
    if (
        device_event_time.tzinfo is not None
        and device_event_time.utcoffset() is not None
    ):
        normalized_time = device_event_time.astimezone(timezone.utc).isoformat()
    else:
        normalized_time = device_event_time.isoformat()

    canonical = {
        "institute_id": int(institute_id),
        "device_id": int(device_id),
        "client_event_id": str(client_event_id),
        "student_id": int(student_id),
        "device_event_time_utc": normalized_time,
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    return hashlib.sha256(encoded).hexdigest()


def get_post_commit_ack_timestamp(db: Session) -> datetime:
    """Fetch authoritative post-commit UTC timestamp from PostgreSQL clock_timestamp().

    Falls back to Python UTC clock on SQLite or if the timestamp query fails after commit,
    so an already-committed batch is never failed by a post-commit clock read.
    """
    try:
        bind = db.get_bind()
        if bind is not None and bind.dialect.name == "postgresql":
            row = db.execute(text("SELECT clock_timestamp()")).scalar()
            if row is not None:
                if row.tzinfo is None:
                    return row.replace(tzinfo=timezone.utc)
                return row.astimezone(timezone.utc)
    except Exception:
        pass
    return datetime.now(timezone.utc)


def _replay_existing_ack(
    db: Session,
    existing_ack: DeviceAttendanceAck,
    *,
    device_id: int,
    student_id: int,
    payload_digest: str,
    fallback_now_utc: datetime,
) -> dict:
    """Classify a retry against an existing DeviceAttendanceAck row."""
    ack_ts = existing_ack.ack_at_utc or fallback_now_utc
    if existing_ack.device_id != device_id or existing_ack.payload_digest != payload_digest:
        return {
            "success": False,
            "outcome": "EVENT_ID_PAYLOAD_MISMATCH",
            "message": "client_event_id already used with a different attendance payload or device",
            "attendance_id": existing_ack.attendance_id,
            "student_id": student_id,
            "attendance_date": None,
            "check_in_time": None,
            "server_received_at": ack_ts,
        }

    linked_attendance = None
    if existing_ack.attendance_id is not None:
        linked_attendance = (
            db.query(Attendance)
            .filter(
                Attendance.id == existing_ack.attendance_id,
                Attendance.institute_id == existing_ack.institute_id,
            )
            .first()
        )

    if existing_ack.outcome in ("CREATED", "DUPLICATE_EVENT"):
        return {
            "success": True,
            "outcome": "DUPLICATE_EVENT",
            "message": "Duplicate attendance event already recorded",
            "attendance_id": existing_ack.attendance_id,
            "student_id": existing_ack.student_id,
            "attendance_date": linked_attendance.attendance_date if linked_attendance else None,
            "check_in_time": linked_attendance.check_in_time if linked_attendance else None,
            "server_received_at": ack_ts,
        }

    if existing_ack.outcome == "ALREADY_MARKED_TODAY":
        return {
            "success": False,
            "outcome": "ALREADY_MARKED_TODAY",
            "message": "Attendance already marked today",
            "attendance_id": existing_ack.attendance_id,
            "student_id": existing_ack.student_id,
            "attendance_date": linked_attendance.attendance_date if linked_attendance else None,
            "check_in_time": linked_attendance.check_in_time if linked_attendance else None,
            "server_received_at": ack_ts,
        }

    if existing_ack.outcome == "INVALID_STUDENT":
        return {
            "success": False,
            "outcome": "INVALID_STUDENT",
            "message": "Student not found or inactive",
            "attendance_id": None,
            "student_id": existing_ack.student_id,
            "attendance_date": None,
            "check_in_time": None,
            "server_received_at": ack_ts,
        }

    return {
        "success": False,
        "outcome": "INVALID_TIMESTAMP",
        "message": "device_event_time is invalid",
        "attendance_id": None,
        "student_id": existing_ack.student_id,
        "attendance_date": None,
        "check_in_time": None,
        "server_received_at": ack_ts,
    }


def _persist_terminal_ack(
    db: Session,
    *,
    institute_id: int,
    device_id: int,
    client_event_id: str,
    student_id: int,
    outcome: str,
    attendance_id: Optional[int],
    payload_digest: str,
    ack_at_utc: datetime,
) -> Optional[DeviceAttendanceAck]:
    """Persist a terminal DeviceAttendanceAck row and commit; return existing ack on race."""
    ack = DeviceAttendanceAck(
        institute_id=institute_id,
        device_id=device_id,
        client_event_id=client_event_id,
        student_id=student_id,
        outcome=outcome,
        attendance_id=attendance_id,
        payload_digest=payload_digest,
        ack_at_utc=ack_at_utc,
        created_at=ack_at_utc,
    )
    db.add(ack)
    try:
        db.commit()
        db.refresh(ack)
        return ack
    except IntegrityError:
        db.rollback()
        return (
            db.query(DeviceAttendanceAck)
            .filter(
                DeviceAttendanceAck.institute_id == institute_id,
                DeviceAttendanceAck.client_event_id == client_event_id,
            )
            .first()
        )


def _handle_existing_attendance_without_ack(
    db: Session,
    existing_event: Attendance,
    *,
    institute_id: int,
    device_id: int,
    client_event_id: str,
    student_id: int,
    attendance_date: date,
    event_utc: datetime,
    payload_digest: str,
    server_now_utc: datetime,
) -> dict:
    """Verify full event identity against an Attendance row lacking DeviceAttendanceAck.

    Backfills DeviceAttendanceAck only when institute, device, client_event_id, student,
    attendance_date, and normalized event timestamp all match; otherwise returns
    EVENT_ID_PAYLOAD_MISMATCH without modifying the existing Attendance row.
    """
    existing_check_in = existing_event.check_in_time
    if existing_check_in is not None:
        if existing_check_in.tzinfo is None or existing_check_in.utcoffset() is None:
            existing_check_in = existing_check_in.replace(tzinfo=timezone.utc)
        else:
            existing_check_in = existing_check_in.astimezone(timezone.utc)

    identity_matches = (
        existing_event.institute_id == institute_id
        and existing_event.device_id == device_id
        and existing_event.client_event_id == client_event_id
        and existing_event.student_id == student_id
        and existing_event.attendance_date == attendance_date
        and existing_check_in == event_utc
        and bool(existing_event.status) is True
    )
    if not identity_matches:
        return {
            "success": False,
            "outcome": "EVENT_ID_PAYLOAD_MISMATCH",
            "message": "client_event_id already used with a different attendance payload or device",
            "attendance_id": existing_event.id,
            "student_id": student_id,
            "attendance_date": attendance_date,
            "check_in_time": None,
            "server_received_at": existing_event.created_at or server_now_utc,
        }

    ack_ts = existing_event.created_at or server_now_utc
    _persist_terminal_ack(
        db,
        institute_id=institute_id,
        device_id=device_id,
        client_event_id=client_event_id,
        student_id=student_id,
        outcome="CREATED",
        attendance_id=existing_event.id,
        payload_digest=payload_digest,
        ack_at_utc=ack_ts,
    )
    return {
        "success": True,
        "outcome": "DUPLICATE_EVENT",
        "message": "Duplicate attendance event already recorded",
        "attendance_id": existing_event.id,
        "student_id": existing_event.student_id,
        "attendance_date": existing_event.attendance_date,
        "check_in_time": existing_event.check_in_time,
        "server_received_at": ack_ts,
    }


def record_device_attendance_event(
    db: Session,
    *,
    institute_id: int,
    device_id: int,
    client_event_id: str,
    student_id: int,
    device_event_time: datetime,
    confidence_score: Optional[float] = None,
) -> dict:
    """Record a single device attendance event with time bounds, tenant checks, and durable acks."""
    server_now_utc = datetime.now(timezone.utc)
    payload_digest = compute_attendance_event_digest(
        institute_id=institute_id,
        device_id=device_id,
        client_event_id=client_event_id,
        student_id=student_id,
        device_event_time=device_event_time,
        confidence_score=confidence_score,
    )

    existing_ack = (
        db.query(DeviceAttendanceAck)
        .filter(
            DeviceAttendanceAck.institute_id == institute_id,
            DeviceAttendanceAck.client_event_id == client_event_id,
        )
        .first()
    )
    if existing_ack is not None:
        return _replay_existing_ack(
            db,
            existing_ack,
            device_id=device_id,
            student_id=student_id,
            payload_digest=payload_digest,
            fallback_now_utc=server_now_utc,
        )

    if (
        device_event_time.tzinfo is None
        or device_event_time.utcoffset() is None
    ):
        _persist_terminal_ack(
            db,
            institute_id=institute_id,
            device_id=device_id,
            client_event_id=client_event_id,
            student_id=student_id,
            outcome="INVALID_TIMESTAMP",
            attendance_id=None,
            payload_digest=payload_digest,
            ack_at_utc=server_now_utc,
        )
        return {
            "success": False,
            "outcome": "INVALID_TIMESTAMP",
            "message": "device_event_time must be timezone-aware",
            "attendance_id": None,
            "student_id": student_id,
            "attendance_date": None,
            "check_in_time": None,
            "server_received_at": server_now_utc,
        }

    event_utc = device_event_time.astimezone(timezone.utc)
    if event_utc > server_now_utc + DEVICE_FUTURE_SKEW_LIMIT:
        _persist_terminal_ack(
            db,
            institute_id=institute_id,
            device_id=device_id,
            client_event_id=client_event_id,
            student_id=student_id,
            outcome="INVALID_TIMESTAMP",
            attendance_id=None,
            payload_digest=payload_digest,
            ack_at_utc=server_now_utc,
        )
        return {
            "success": False,
            "outcome": "INVALID_TIMESTAMP",
            "message": "device_event_time exceeds future clock-skew tolerance",
            "attendance_id": None,
            "student_id": student_id,
            "attendance_date": None,
            "check_in_time": None,
            "server_received_at": server_now_utc,
        }
    if event_utc < server_now_utc - DEVICE_MAX_OFFLINE_AGE:
        _persist_terminal_ack(
            db,
            institute_id=institute_id,
            device_id=device_id,
            client_event_id=client_event_id,
            student_id=student_id,
            outcome="INVALID_TIMESTAMP",
            attendance_id=None,
            payload_digest=payload_digest,
            ack_at_utc=server_now_utc,
        )
        return {
            "success": False,
            "outcome": "INVALID_TIMESTAMP",
            "message": "device_event_time exceeds maximum offline age",
            "attendance_id": None,
            "student_id": student_id,
            "attendance_date": None,
            "check_in_time": None,
            "server_received_at": server_now_utc,
        }

    institute = _get_approved_institute(db, institute_id)
    attendance_date = _get_institute_local_date(institute, now_utc=event_utc)

    student = (
        db.query(Student)
        .filter(Student.id == student_id, Student.institute_id == institute_id)
        .first()
    )
    if not student or student.status != "ACTIVE":
        _persist_terminal_ack(
            db,
            institute_id=institute_id,
            device_id=device_id,
            client_event_id=client_event_id,
            student_id=student_id,
            outcome="INVALID_STUDENT",
            attendance_id=None,
            payload_digest=payload_digest,
            ack_at_utc=server_now_utc,
        )
        return {
            "success": False,
            "outcome": "INVALID_STUDENT",
            "message": "Student not found or inactive",
            "attendance_id": None,
            "student_id": student_id,
            "attendance_date": attendance_date,
            "check_in_time": None,
            "server_received_at": server_now_utc,
        }

    _acquire_student_attendance_lock(db, student.id)

    existing_ack = (
        db.query(DeviceAttendanceAck)
        .filter(
            DeviceAttendanceAck.institute_id == institute_id,
            DeviceAttendanceAck.client_event_id == client_event_id,
        )
        .first()
    )
    if existing_ack is not None:
        return _replay_existing_ack(
            db,
            existing_ack,
            device_id=device_id,
            student_id=student_id,
            payload_digest=payload_digest,
            fallback_now_utc=server_now_utc,
        )

    existing_event = (
        db.query(Attendance)
        .filter(
            Attendance.institute_id == institute_id,
            Attendance.client_event_id == client_event_id,
        )
        .first()
    )
    if existing_event is not None:
        return _handle_existing_attendance_without_ack(
            db,
            existing_event,
            institute_id=institute_id,
            device_id=device_id,
            client_event_id=client_event_id,
            student_id=student.id,
            attendance_date=attendance_date,
            event_utc=event_utc,
            payload_digest=payload_digest,
            server_now_utc=server_now_utc,
        )

    existing_daily = (
        db.query(Attendance)
        .filter(
            Attendance.institute_id == institute_id,
            Attendance.student_id == student.id,
            Attendance.attendance_date == attendance_date,
        )
        .first()
    )
    if existing_daily is not None:
        _persist_terminal_ack(
            db,
            institute_id=institute_id,
            device_id=device_id,
            client_event_id=client_event_id,
            student_id=student.id,
            outcome="ALREADY_MARKED_TODAY",
            attendance_id=existing_daily.id,
            payload_digest=payload_digest,
            ack_at_utc=server_now_utc,
        )
        return {
            "success": False,
            "outcome": "ALREADY_MARKED_TODAY",
            "message": "Attendance already marked today",
            "attendance_id": existing_daily.id,
            "student_id": student.id,
            "attendance_date": attendance_date,
            "check_in_time": existing_daily.check_in_time,
            "server_received_at": existing_daily.created_at or server_now_utc,
        }

    attendance = Attendance(
        institute_id=institute_id,
        student_id=student.id,
        device_id=device_id,
        marked_by_user_id=None,
        attendance_date=attendance_date,
        check_in_time=event_utc,
        status=True,
        confidence_score=confidence_score,
        client_event_id=client_event_id,
        created_at=server_now_utc,
    )
    db.add(attendance)
    try:
        db.flush()
        ack = DeviceAttendanceAck(
            institute_id=institute_id,
            device_id=device_id,
            client_event_id=client_event_id,
            student_id=student.id,
            outcome="CREATED",
            attendance_id=attendance.id,
            payload_digest=payload_digest,
            ack_at_utc=server_now_utc,
            created_at=server_now_utc,
        )
        db.add(ack)
        db.commit()
        db.refresh(attendance)
    except IntegrityError:
        db.rollback()
        existing_ack = (
            db.query(DeviceAttendanceAck)
            .filter(
                DeviceAttendanceAck.institute_id == institute_id,
                DeviceAttendanceAck.client_event_id == client_event_id,
            )
            .first()
        )
        if existing_ack is not None:
            return _replay_existing_ack(
                db,
                existing_ack,
                device_id=device_id,
                student_id=student_id,
                payload_digest=payload_digest,
                fallback_now_utc=server_now_utc,
            )
        existing_event = (
            db.query(Attendance)
            .filter(
                Attendance.institute_id == institute_id,
                Attendance.client_event_id == client_event_id,
            )
            .first()
        )
        if existing_event is not None:
            return _handle_existing_attendance_without_ack(
                db,
                existing_event,
                institute_id=institute_id,
                device_id=device_id,
                client_event_id=client_event_id,
                student_id=student.id,
                attendance_date=attendance_date,
                event_utc=event_utc,
                payload_digest=payload_digest,
                server_now_utc=server_now_utc,
            )
        existing_daily = (
            db.query(Attendance)
            .filter(
                Attendance.institute_id == institute_id,
                Attendance.student_id == student.id,
                Attendance.attendance_date == attendance_date,
            )
            .first()
        )
        if existing_daily is not None:
            _persist_terminal_ack(
                db,
                institute_id=institute_id,
                device_id=device_id,
                client_event_id=client_event_id,
                student_id=student.id,
                outcome="ALREADY_MARKED_TODAY",
                attendance_id=existing_daily.id,
                payload_digest=payload_digest,
                ack_at_utc=server_now_utc,
            )
            return {
                "success": False,
                "outcome": "ALREADY_MARKED_TODAY",
                "message": "Attendance already marked today",
                "attendance_id": existing_daily.id,
                "student_id": student.id,
                "attendance_date": attendance_date,
                "check_in_time": existing_daily.check_in_time,
                "server_received_at": existing_daily.created_at or server_now_utc,
            }
        raise

    return {
        "success": True,
        "outcome": "CREATED",
        "message": "Attendance marked successfully",
        "attendance_id": attendance.id,
        "student_id": attendance.student_id,
        "attendance_date": attendance.attendance_date,
        "check_in_time": attendance.check_in_time,
        "server_received_at": attendance.created_at or server_now_utc,
    }


def get_attendance_status_for_today(
    db: Session,
    institute_id: int,
    student_id: int,
) -> dict:
    """Return whether a student in the institute has attendance marked today."""
    institute = _get_approved_institute(db, institute_id)
    student = (
        db.query(Student)
        .filter(Student.id == student_id, Student.institute_id == institute_id)
        .first()
    )
    if not student:
        raise ResourceNotFoundError("Student not found")

    today_local = _get_institute_local_date(institute)
    record = (
        db.query(Attendance)
        .filter(
            Attendance.institute_id == institute_id,
            Attendance.student_id == student.id,
            Attendance.attendance_date == today_local,
        )
        .first()
    )
    return {
        "student_id": student.id,
        "attendance_date": today_local,
        "marked": record is not None,
        "attendance_id": record.id if record else None,
        "check_in_time": record.check_in_time if record else None,
    }


_MAX_EXPORT_ROWS = 50_000
_EXPORT_BATCH_SIZE = 500


def _build_attendance_query(
    db: Session,
    institute_id: int,
    *,
    attendance_date: Optional[date] = None,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    class_id: Optional[int] = None,
    section_id: Optional[int] = None,
    student_id: Optional[int] = None,
    status_filter: Optional[bool] = None,
):
    """Validate filters and build the tenant-scoped attendance query."""
    if date_from is not None and date_to is not None and date_from > date_to:
        raise InvalidDateRangeError("date_from must be <= date_to")

    _validate_class_and_section_ownership(
        db, institute_id, class_id=class_id, section_id=section_id
    )

    if student_id is not None:
        student = (
            db.query(Student)
            .filter(Student.id == student_id, Student.institute_id == institute_id)
            .first()
        )
        if not student:
            raise ResourceNotFoundError("Student not found")

    query = (
        db.query(Attendance, Student, Classroom, Section)
        .join(
            Student,
            (Student.id == Attendance.student_id)
            & (Student.institute_id == Attendance.institute_id),
        )
        .join(
            Classroom,
            (Classroom.id == Student.class_id)
            & (Classroom.institute_id == Student.institute_id),
        )
        .join(
            Section,
            (Section.id == Student.section_id)
            & (Section.class_id == Student.class_id)
            & (Section.institute_id == Student.institute_id),
        )
        .filter(Attendance.institute_id == institute_id)
    )

    if attendance_date is not None:
        query = query.filter(Attendance.attendance_date == attendance_date)
    if date_from is not None:
        query = query.filter(Attendance.attendance_date >= date_from)
    if date_to is not None:
        query = query.filter(Attendance.attendance_date <= date_to)
    if class_id is not None:
        query = query.filter(Student.class_id == class_id)
    if section_id is not None:
        query = query.filter(Student.section_id == section_id)
    if student_id is not None:
        query = query.filter(Attendance.student_id == student_id)
    if status_filter is not None:
        query = query.filter(Attendance.status == status_filter)

    return query


def list_attendance(
    db: Session,
    institute_id: int,
    *,
    attendance_date: Optional[date] = None,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    class_id: Optional[int] = None,
    section_id: Optional[int] = None,
    student_id: Optional[int] = None,
    status_filter: Optional[bool] = None,
    page: int = 1,
    limit: int = 20,
) -> dict:
    """List tenant-scoped attendance records with filters and pagination."""
    query = _build_attendance_query(
        db,
        institute_id,
        attendance_date=attendance_date,
        date_from=date_from,
        date_to=date_to,
        class_id=class_id,
        section_id=section_id,
        student_id=student_id,
        status_filter=status_filter,
    )

    total = query.count()
    offset = (page - 1) * limit
    rows = (
        query.order_by(Attendance.attendance_date.desc(), Attendance.id.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )

    items = [
        {
            "id": att.id,
            "student_id": st.id,
            "roll_number": st.roll_number,
            "student_name": st.name,
            "class_id": cls.id,
            "class_name": cls.name,
            "section_id": sec.id,
            "section_name": sec.name,
            "attendance_date": att.attendance_date,
            "check_in_time": att.check_in_time,
            "status": bool(att.status),
            "marked_by_user_id": att.marked_by_user_id,
            "device_id": att.device_id,
            "confidence_score": att.confidence_score,
            "client_event_id": att.client_event_id,
        }
        for att, st, cls, sec in rows
    ]
    return {"items": items, "total": total, "page": page, "limit": limit}


def stream_attendance_csv(
    db: Session,
    institute_id: int,
    *,
    attendance_date: Optional[date] = None,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    class_id: Optional[int] = None,
    section_id: Optional[int] = None,
    student_id: Optional[int] = None,
    status_filter: Optional[bool] = None,
    max_rows: int = _MAX_EXPORT_ROWS,
    batch_size: int = _EXPORT_BATCH_SIZE,
) -> Iterator[str]:
    """Validate filters upfront and stream tenant-scoped attendance rows as UTF-8 CSV."""
    query = _build_attendance_query(
        db,
        institute_id,
        attendance_date=attendance_date,
        date_from=date_from,
        date_to=date_to,
        class_id=class_id,
        section_id=section_id,
        student_id=student_id,
        status_filter=status_filter,
    ).order_by(Attendance.attendance_date.desc(), Attendance.id.desc())

    def _generate() -> Iterator[str]:
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "Attendance Date",
                "Student Name",
                "Roll Number",
                "Class",
                "Section",
                "Check-in Time",
                "Attendance Status",
            ]
        )
        yield buf.getvalue()
        buf.seek(0)
        buf.truncate(0)

        exported = 0
        offset = 0
        while exported < max_rows:
            chunk_limit = min(batch_size, max_rows - exported)
            rows = query.offset(offset).limit(chunk_limit).all()
            if not rows:
                break
            for att, st, cls, sec in rows:
                writer.writerow(
                    [
                        att.attendance_date.isoformat() if att.attendance_date else "",
                        st.name,
                        st.roll_number,
                        cls.name,
                        sec.name,
                        att.check_in_time.isoformat() if att.check_in_time else "",
                        "Present" if att.status else "Absent",
                    ]
                )
            yield buf.getvalue()
            buf.seek(0)
            buf.truncate(0)
            exported += len(rows)
            offset += len(rows)
            if len(rows) < chunk_limit:
                break

    return _generate()


def get_student_attendance_history(
    db: Session,
    institute_id: int,
    student_id: int,
    *,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    page: int = 1,
    limit: int = 20,
) -> dict:
    """Return paginated attendance history and summary metrics for a single tenant student."""
    result = list_attendance(
        db,
        institute_id,
        student_id=student_id,
        date_from=date_from,
        date_to=date_to,
        page=page,
        limit=limit,
    )

    summary_query = db.query(
        func.count(Attendance.id).label("days_recorded"),
        func.coalesce(
            func.sum(case((Attendance.status == True, 1), else_=0)), 0
        ).label("days_present"),
    ).filter(
        Attendance.institute_id == institute_id,
        Attendance.student_id == student_id,
    )
    if date_from is not None:
        summary_query = summary_query.filter(Attendance.attendance_date >= date_from)
    if date_to is not None:
        summary_query = summary_query.filter(Attendance.attendance_date <= date_to)

    agg = summary_query.first()
    days_recorded = int(agg.days_recorded or 0) if agg is not None else 0
    days_present = int(agg.days_present or 0) if agg is not None else 0
    attendance_rate = (
        round((days_present / days_recorded) * 100.0, 2) if days_recorded > 0 else 0.0
    )

    return {
        **result,
        "days_present": days_present,
        "days_recorded": days_recorded,
        "attendance_rate": attendance_rate,
    }


def get_daily_attendance_summary(
    db: Session,
    institute_id: int,
    *,
    target_date: Optional[date] = None,
) -> dict:
    """Return daily attendance summary for an institute in its configured timezone."""
    institute = _get_approved_institute(db, institute_id)
    tz_name = institute.timezone or "Asia/Kolkata"
    resolved_date = target_date or _get_institute_local_date(institute)

    total_active_students = (
        db.query(Student)
        .filter(Student.institute_id == institute_id, Student.status == "ACTIVE")
        .count()
    )
    present_count = (
        db.query(Attendance)
        .join(
            Student,
            (Student.id == Attendance.student_id)
            & (Student.institute_id == Attendance.institute_id),
        )
        .filter(
            Attendance.institute_id == institute_id,
            Attendance.attendance_date == resolved_date,
            Attendance.status == True,
            Student.status == "ACTIVE",
        )
        .count()
    )
    absent_count = max(total_active_students - present_count, 0)
    attendance_rate = (
        round((present_count / total_active_students) * 100.0, 2)
        if total_active_students > 0
        else 0.0
    )

    return {
        "attendance_date": resolved_date,
        "timezone": tz_name,
        "total_active_students": total_active_students,
        "present_count": present_count,
        "absent_count": absent_count,
        "attendance_rate": attendance_rate,
    }


def get_attendance_report(
    db: Session,
    institute_id: int,
    *,
    date_from: date,
    date_to: date,
    class_id: Optional[int] = None,
    section_id: Optional[int] = None,
) -> dict:
    """Return aggregated per-student attendance report over a date range."""
    if date_from > date_to:
        raise InvalidDateRangeError("date_from must be <= date_to")

    _validate_class_and_section_ownership(
        db, institute_id, class_id=class_id, section_id=section_id
    )

    total_days = (date_to - date_from).days + 1

    student_query = (
        db.query(Student, Classroom, Section)
        .join(
            Classroom,
            (Classroom.id == Student.class_id)
            & (Classroom.institute_id == Student.institute_id),
        )
        .join(
            Section,
            (Section.id == Student.section_id)
            & (Section.class_id == Student.class_id)
            & (Section.institute_id == Student.institute_id),
        )
        .filter(Student.institute_id == institute_id)
    )
    if class_id is not None:
        student_query = student_query.filter(Student.class_id == class_id)
    if section_id is not None:
        student_query = student_query.filter(Student.section_id == section_id)

    students = student_query.order_by(Student.id.asc()).all()

    agg_rows = (
        db.query(
            Attendance.student_id,
            func.count(Attendance.id).label("days_recorded"),
            func.coalesce(
                func.sum(case((Attendance.status == True, 1), else_=0)), 0
            ).label("days_present"),
        )
        .filter(
            Attendance.institute_id == institute_id,
            Attendance.attendance_date >= date_from,
            Attendance.attendance_date <= date_to,
        )
        .group_by(Attendance.student_id)
        .all()
    )
    counts_by_student = {
        r.student_id: (int(r.days_present), int(r.days_recorded)) for r in agg_rows
    }

    items = []
    for st, cls, sec in students:
        days_present, days_recorded = counts_by_student.get(st.id, (0, 0))
        rate = round((days_present / total_days) * 100.0, 2) if total_days > 0 else 0.0
        items.append(
            {
                "student_id": st.id,
                "roll_number": st.roll_number,
                "student_name": st.name,
                "class_id": cls.id,
                "class_name": cls.name,
                "section_id": sec.id,
                "section_name": sec.name,
                "days_present": days_present,
                "days_recorded": days_recorded,
                "attendance_rate": rate,
            }
        )

    return {
        "date_from": date_from,
        "date_to": date_to,
        "class_id": class_id,
        "section_id": section_id,
        "items": items,
    }


LOW_ATTENDANCE_THRESHOLD_PERCENT = 75.0


def _compute_rate(present: int, total: int) -> float:
    return round((present / total) * 100.0, 2) if total > 0 else 0.0


def get_attendance_analytics(
    db: Session,
    institute_id: int,
    *,
    date_from: date,
    date_to: date,
    class_id: Optional[int] = None,
    section_id: Optional[int] = None,
) -> dict:
    """Compute tenant-scoped overall, class-wise, section-wise, and daily trend analytics."""
    if date_from > date_to:
        raise InvalidDateRangeError("date_from must be <= date_to")

    _validate_class_and_section_ownership(
        db, institute_id, class_id=class_id, section_id=section_id
    )

    effective_class_id = class_id
    if section_id is not None and effective_class_id is None:
        sec_row = (
            db.query(Section.class_id)
            .filter(Section.institute_id == institute_id, Section.id == section_id)
            .first()
        )
        if sec_row is not None:
            effective_class_id = sec_row.class_id

    # Classes and sections in scope
    cls_query = db.query(Classroom).filter(Classroom.institute_id == institute_id)
    if effective_class_id is not None:
        cls_query = cls_query.filter(Classroom.id == effective_class_id)
    classrooms = cls_query.order_by(Classroom.id.asc()).all()
    class_name_by_id = {c.id: c.name for c in classrooms}

    sec_query = db.query(Section).filter(Section.institute_id == institute_id)
    if effective_class_id is not None:
        sec_query = sec_query.filter(Section.class_id == effective_class_id)
    if section_id is not None:
        sec_query = sec_query.filter(Section.id == section_id)
    sections = sec_query.order_by(Section.class_id.asc(), Section.id.asc()).all()

    # Active enrolled students grouped by (class_id, section_id)
    enrolled_query = db.query(
        Student.class_id,
        Student.section_id,
        func.count(Student.id).label("enrolled_count"),
    ).filter(
        Student.institute_id == institute_id,
        Student.status == "ACTIVE",
    )
    if effective_class_id is not None:
        enrolled_query = enrolled_query.filter(Student.class_id == effective_class_id)
    if section_id is not None:
        enrolled_query = enrolled_query.filter(Student.section_id == section_id)

    enrolled_by_section: dict[tuple[int, int], int] = {}
    enrolled_by_class: dict[int, int] = {}
    total_enrolled = 0
    for row in enrolled_query.group_by(Student.class_id, Student.section_id).all():
        cnt = int(row.enrolled_count or 0)
        enrolled_by_section[(row.class_id, row.section_id)] = cnt
        enrolled_by_class[row.class_id] = enrolled_by_class.get(row.class_id, 0) + cnt
        total_enrolled += cnt

    # Base filtered attendance join
    att_base = (
        db.query(Attendance)
        .join(
            Student,
            (Student.id == Attendance.student_id)
            & (Student.institute_id == Attendance.institute_id),
        )
        .filter(
            Attendance.institute_id == institute_id,
            Attendance.attendance_date >= date_from,
            Attendance.attendance_date <= date_to,
        )
    )
    if effective_class_id is not None:
        att_base = att_base.filter(Student.class_id == effective_class_id)
    if section_id is not None:
        att_base = att_base.filter(Student.section_id == section_id)

    # Overall aggregation
    overall_row = att_base.with_entities(
        func.count(func.distinct(Attendance.student_id)).label("students_with_records"),
        func.coalesce(
            func.sum(case((Attendance.status == True, 1), else_=0)), 0
        ).label("present_records"),
        func.coalesce(
            func.sum(case((Attendance.status == False, 1), else_=0)), 0
        ).label("absent_records"),
    ).first()
    ov_students = int(overall_row.students_with_records or 0) if overall_row else 0
    ov_present = int(overall_row.present_records or 0) if overall_row else 0
    ov_absent = int(overall_row.absent_records or 0) if overall_row else 0
    ov_total = ov_present + ov_absent

    overall = {
        "enrolled_students": total_enrolled,
        "students_with_records": ov_students,
        "present_records": ov_present,
        "absent_records": ov_absent,
        "total_records": ov_total,
        "attendance_rate": _compute_rate(ov_present, ov_total),
    }

    # Class-wise aggregation
    class_agg_rows = (
        att_base.with_entities(
            Student.class_id,
            func.count(func.distinct(Attendance.student_id)).label("students_with_records"),
            func.coalesce(
                func.sum(case((Attendance.status == True, 1), else_=0)), 0
            ).label("present_records"),
            func.coalesce(
                func.sum(case((Attendance.status == False, 1), else_=0)), 0
            ).label("absent_records"),
        )
        .group_by(Student.class_id)
        .all()
    )
    class_agg_map = {
        r.class_id: (
            int(r.students_with_records or 0),
            int(r.present_records or 0),
            int(r.absent_records or 0),
        )
        for r in class_agg_rows
    }

    class_items = []
    for cls in classrooms:
        stu_cnt, pres, abs_cnt = class_agg_map.get(cls.id, (0, 0, 0))
        tot = pres + abs_cnt
        rate = _compute_rate(pres, tot)
        class_items.append(
            {
                "class_id": cls.id,
                "class_name": cls.name,
                "enrolled_students": enrolled_by_class.get(cls.id, 0),
                "students_with_records": stu_cnt,
                "present_records": pres,
                "absent_records": abs_cnt,
                "total_records": tot,
                "attendance_rate": rate,
                "low_attendance": tot > 0 and rate < LOW_ATTENDANCE_THRESHOLD_PERCENT,
            }
        )

    # Section-wise aggregation
    sec_agg_rows = (
        att_base.with_entities(
            Student.class_id,
            Student.section_id,
            func.count(func.distinct(Attendance.student_id)).label("students_with_records"),
            func.coalesce(
                func.sum(case((Attendance.status == True, 1), else_=0)), 0
            ).label("present_records"),
            func.coalesce(
                func.sum(case((Attendance.status == False, 1), else_=0)), 0
            ).label("absent_records"),
        )
        .group_by(Student.class_id, Student.section_id)
        .all()
    )
    sec_agg_map = {
        (r.class_id, r.section_id): (
            int(r.students_with_records or 0),
            int(r.present_records or 0),
            int(r.absent_records or 0),
        )
        for r in sec_agg_rows
    }

    section_items = []
    for sec in sections:
        stu_cnt, pres, abs_cnt = sec_agg_map.get((sec.class_id, sec.id), (0, 0, 0))
        tot = pres + abs_cnt
        section_items.append(
            {
                "class_id": sec.class_id,
                "class_name": class_name_by_id.get(sec.class_id, f"Class #{sec.class_id}"),
                "section_id": sec.id,
                "section_name": sec.name,
                "enrolled_students": enrolled_by_section.get((sec.class_id, sec.id), 0),
                "students_with_records": stu_cnt,
                "present_records": pres,
                "absent_records": abs_cnt,
                "total_records": tot,
                "attendance_rate": _compute_rate(pres, tot),
            }
        )

    # Daily trends (only dates with actual attendance records)
    daily_rows = (
        att_base.with_entities(
            Attendance.attendance_date,
            func.coalesce(
                func.sum(case((Attendance.status == True, 1), else_=0)), 0
            ).label("present_records"),
            func.coalesce(
                func.sum(case((Attendance.status == False, 1), else_=0)), 0
            ).label("absent_records"),
        )
        .group_by(Attendance.attendance_date)
        .order_by(Attendance.attendance_date.asc())
        .all()
    )
    daily_trends = []
    for r in daily_rows:
        pres = int(r.present_records or 0)
        abs_cnt = int(r.absent_records or 0)
        tot = pres + abs_cnt
        daily_trends.append(
            {
                "attendance_date": r.attendance_date,
                "present_records": pres,
                "absent_records": abs_cnt,
                "total_records": tot,
                "attendance_rate": _compute_rate(pres, tot),
            }
        )

    return {
        "date_from": date_from,
        "date_to": date_to,
        "class_id": effective_class_id if section_id is not None else class_id,
        "section_id": section_id,
        "low_attendance_threshold": LOW_ATTENDANCE_THRESHOLD_PERCENT,
        "overall": overall,
        "classes": class_items,
        "sections": section_items,
        "daily_trends": daily_trends,
    }


if __name__ == "__main__":

    result = mark_attendance(1)

    print(result)
