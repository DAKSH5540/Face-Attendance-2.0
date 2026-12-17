import asyncio
import json
import sys
import unittest
import uuid
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import BigInteger, create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool


@compiles(BigInteger, "sqlite")
def _compile_bigint_sqlite(element, compiler, **kw):
    return "INTEGER"


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(element, compiler, **kw):
    return "JSON"


import app.main  # noqa: F401
from app.core.auth import (
    TOKEN_SCOPE_PLATFORM,
    TOKEN_SCOPE_TENANT,
    create_access_token,
)
from app.core.security import hash_password
from app.database.base import Base
from app.database.session import get_db
from app.models.audit_log import AuditLog
from app.models.classroom import Classroom
from app.models.institute import Institute
from app.models.institute_membership import InstituteMembership
from app.models.section import Section
from app.models.student import Student
from app.models.student_sync_change import StudentSyncChange
from app.models.user import User


def _http_request(
    method: str,
    path: str,
    *,
    token: str = None,
    body: bytes = b"",
    headers: list[tuple[bytes, bytes]] = None,
):
    req_headers = list(headers or [])
    if token:
        req_headers.append((b"authorization", f"Bearer {token}".encode("utf-8")))

    async def _call():
        sent = False

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        response_status = 500
        response_headers = {}
        chunks = []

        async def send(message):
            nonlocal response_status, response_headers
            if message["type"] == "http.response.start":
                response_status = message["status"]
                response_headers = {
                    k.decode("latin1").lower(): v.decode("latin1")
                    for k, v in message.get("headers", [])
                }
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "headers": req_headers,
            "client": ("127.0.0.1", 50011),
            "server": ("testserver", 80),
        }
        await app.main.app(scope, receive, send)
        raw = b"".join(chunks).decode("utf-8")
        ctype = response_headers.get("content-type", "")
        if "application/json" in ctype and raw:
            return response_status, response_headers, json.loads(raw)
        return response_status, response_headers, raw

    return asyncio.run(_call())


def _multipart_csv_body(csv_text: str, filename: str = "students.csv") -> tuple[bytes, list[tuple[bytes, bytes]]]:
    boundary = f"----TestBoundary{uuid.uuid4().hex}"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: text/csv\r\n\r\n"
        f"{csv_text}\r\n"
        f"--{boundary}--\r\n"
    ).encode("utf-8")
    headers = [
        (b"content-type", f"multipart/form-data; boundary={boundary}".encode("ascii")),
        (b"content-length", str(len(body)).encode("ascii")),
    ]
    return body, headers


class TestStudentBulkImport(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(bind=self.engine)
        self.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)

        def override_get_db():
            db = self.SessionLocal()
            try:
                yield db
            finally:
                db.close()

        app.main.app.dependency_overrides[get_db] = override_get_db

        db = self.SessionLocal()
        try:
            self.inst_a = Institute(name="Alpha Academy", slug="alpha", email="a@alpha.edu", status="APPROVED")
            self.inst_b = Institute(name="Beta School", slug="beta", email="b@beta.edu", status="APPROVED")
            db.add_all([self.inst_a, self.inst_b])
            db.flush()

            self.admin_a = User(name="Admin A", email="admin@alpha.edu", password_hash=hash_password("Pass123!"), is_active=True)
            self.admin_b = User(name="Admin B", email="admin@beta.edu", password_hash=hash_password("Pass123!"), is_active=True)
            self.teacher_a = User(name="Teacher A", email="teacher@alpha.edu", password_hash=hash_password("Pass123!"), is_active=True)
            self.super_admin = User(name="Super", email="super@platform.edu", password_hash=hash_password("Pass123!"), is_active=True, is_platform_super_admin=True)
            db.add_all([self.admin_a, self.admin_b, self.teacher_a, self.super_admin])
            db.flush()

            db.add_all([
                InstituteMembership(user_id=self.admin_a.id, institute_id=self.inst_a.id, role="INSTITUTE_ADMIN", is_active=True),
                InstituteMembership(user_id=self.admin_b.id, institute_id=self.inst_b.id, role="INSTITUTE_ADMIN", is_active=True),
                InstituteMembership(user_id=self.teacher_a.id, institute_id=self.inst_a.id, role="TEACHER", is_active=True),
            ])

            self.cls_a10 = Classroom(institute_id=self.inst_a.id, name="Class 10")
            self.cls_a9 = Classroom(institute_id=self.inst_a.id, name="Class 9")
            self.cls_b10 = Classroom(institute_id=self.inst_b.id, name="Grade 10")
            db.add_all([self.cls_a10, self.cls_a9, self.cls_b10])
            db.flush()

            self.sec_a10_a = Section(institute_id=self.inst_a.id, class_id=self.cls_a10.id, name="A")
            self.sec_a9_b = Section(institute_id=self.inst_a.id, class_id=self.cls_a9.id, name="B")
            self.sec_b10_x = Section(institute_id=self.inst_b.id, class_id=self.cls_b10.id, name="X")
            db.add_all([self.sec_a10_a, self.sec_a9_b, self.sec_b10_x])
            db.flush()

            db.add(Student(
                institute_id=self.inst_a.id,
                roll_number="EXISTING-01",
                name="Existing Student",
                class_id=self.cls_a10.id,
                section_id=self.sec_a10_a.id,
            ))
            db.commit()

            self.token_a = create_access_token(
                str(self.admin_a.id), self.admin_a.token_version, TOKEN_SCOPE_TENANT, institute_id=self.inst_a.id
            )
            self.token_b = create_access_token(
                str(self.admin_b.id), self.admin_b.token_version, TOKEN_SCOPE_TENANT, institute_id=self.inst_b.id
            )
            self.token_teacher_a = create_access_token(
                str(self.teacher_a.id), self.teacher_a.token_version, TOKEN_SCOPE_TENANT, institute_id=self.inst_a.id
            )
            self.token_platform = create_access_token(
                str(self.super_admin.id), self.super_admin.token_version, TOKEN_SCOPE_PLATFORM
            )
        finally:
            db.close()

    def tearDown(self):
        app.main.app.dependency_overrides.clear()
        Base.metadata.drop_all(bind=self.engine)
        self.engine.dispose()

    def test_download_template(self):
        status_code, headers, body = _http_request("GET", "/api/v1/students/import/template", token=self.token_a)
        self.assertEqual(status_code, 200)
        self.assertIn("text/csv", headers.get("content-type", ""))
        self.assertTrue(body.startswith("name,roll_number,class,section,parent_name,parent_phone"))

    def test_preview_and_successful_import_creates_students_and_sync_changes(self):
        csv_text = (
            "name,roll_number,class,section,parent_name,parent_phone\n"
            "Aarav Sharma,10A-01,Class 10,A,Rakesh Sharma,+919876543210\n"
            "Diya Patel,09B-02,class 9,b,,\n"
        )
        body, headers = _multipart_csv_body(csv_text)

        p_status, _, p_data = _http_request("POST", "/api/v1/students/import/preview", token=self.token_a, body=body, headers=headers)
        self.assertEqual(p_status, 200)
        self.assertEqual(p_data["valid_count"], 2)
        self.assertEqual(p_data["skipped_count"], 0)
        self.assertEqual(p_data["failed_count"], 0)

        c_status, _, c_data = _http_request("POST", "/api/v1/students/import", token=self.token_a, body=body, headers=headers)
        self.assertEqual(c_status, 200)
        self.assertEqual(c_data["created_count"], 2)
        self.assertEqual(c_data["skipped_count"], 0)
        self.assertEqual(c_data["failed_count"], 0)

        db = self.SessionLocal()
        try:
            students = db.query(Student).filter(Student.institute_id == self.inst_a.id).all()
            self.assertEqual(len(students), 3)  # 1 existing + 2 imported
            sync_changes = db.query(StudentSyncChange).filter(StudentSyncChange.institute_id == self.inst_a.id).all()
            self.assertEqual(len(sync_changes), 2)
            audit = db.query(AuditLog).filter(AuditLog.action == "STUDENTS_BULK_IMPORTED").first()
            self.assertIsNotNone(audit)
        finally:
            db.close()

    def test_invalid_rows_and_duplicate_roll_numbers_handled_without_silently_accepting(self):
        csv_text = (
            "name,roll_number,class,section,parent_name,parent_phone\n"
            "Valid Student,NEW-101,Class 10,A,,\n"
            "Existing Dup,EXISTING-01,Class 10,A,,\n"
            "InCsv Dup,NEW-101,Class 10,A,,\n"
            ",MISSING-NAME,Class 10,A,,\n"
            "Wrong Section,BAD-SEC,Class 10,B,,\n"
            "Unknown Class,BAD-CLS,Class 99,A,,\n"
        )
        body, headers = _multipart_csv_body(csv_text)

        p_status, _, p_data = _http_request("POST", "/api/v1/students/import/preview", token=self.token_a, body=body, headers=headers)
        self.assertEqual(p_status, 200)
        self.assertEqual(p_data["total_rows"], 6)
        self.assertEqual(p_data["valid_count"], 1)
        self.assertEqual(p_data["skipped_count"], 2)
        self.assertEqual(p_data["failed_count"], 3)

        c_status, _, c_data = _http_request("POST", "/api/v1/students/import", token=self.token_a, body=body, headers=headers)
        self.assertEqual(c_status, 200)
        self.assertEqual(c_data["created_count"], 1)
        self.assertEqual(c_data["skipped_count"], 2)
        self.assertEqual(c_data["failed_count"], 3)

        db = self.SessionLocal()
        try:
            rolls = {s.roll_number for s in db.query(Student).filter(Student.institute_id == self.inst_a.id).all()}
            self.assertEqual(rolls, {"EXISTING-01", "NEW-101"})
        finally:
            db.close()

    def test_cross_institute_isolation_and_role_authorization(self):
        # Admin B cannot use Institute A's class/section, and cannot write to Institute A
        csv_cross = "name,roll_number,class,section\nCross Student,EXISTING-01,Class 10,A\n"
        body, headers = _multipart_csv_body(csv_cross)
        status_b, _, data_b = _http_request("POST", "/api/v1/students/import", token=self.token_b, body=body, headers=headers)
        self.assertEqual(status_b, 200)
        self.assertEqual(data_b["created_count"], 0)
        self.assertEqual(data_b["failed_count"], 1)
        self.assertIn("does not exist in this institute", data_b["rows"][0]["errors"][0])

        # Same roll number in Institute B's own valid class/section IS allowed
        csv_own_b = "name,roll_number,class,section\nBeta Student,EXISTING-01,Grade 10,X\n"
        body2, headers2 = _multipart_csv_body(csv_own_b)
        status_b2, _, data_b2 = _http_request("POST", "/api/v1/students/import", token=self.token_b, body=body2, headers=headers2)
        self.assertEqual(status_b2, 200)
        self.assertEqual(data_b2["created_count"], 1)

        # Teacher and Platform Super Admin are forbidden
        for forbidden_token in (self.token_teacher_a, self.token_platform):
            s, _, _ = _http_request("POST", "/api/v1/students/import/preview", token=forbidden_token, body=body2, headers=headers2)
            self.assertEqual(s, 403)

        # Unauthenticated is rejected
        s_unauth, _, _ = _http_request("POST", "/api/v1/students/import/preview", body=body2, headers=headers2)
        self.assertEqual(s_unauth, 401)


if __name__ == "__main__":
    unittest.main()
