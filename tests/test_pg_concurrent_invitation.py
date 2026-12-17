import os
import sys
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi import HTTPException

from app.api.memberships import accept_invitation
from app.core.security import hash_password
from app.core.tokens import generate_secure_token
from app.database.base import Base
from app.models import (
    audit_log,
    device,
    email_verification_token,
    institute,
    institute_invitation,
    institute_membership,
    user,
)
from app.models.audit_log import AuditLog
from app.models.institute import Institute
from app.models.institute_invitation import InstituteInvitation
from app.models.institute_membership import InstituteMembership
from app.models.user import User
from app.schemas.membership import InvitationAcceptRequest


class PostgresConcurrentInvitationTestCase(unittest.TestCase):
    """PostgreSQL-only concurrency test for SELECT ... FOR UPDATE invitation acceptance.

    Requires TEST_POSTGRES_URL pointing to a disposable test database (never face_attendance).
    """

    @classmethod
    def setUpClass(cls):
        cls.pg_url = os.getenv("TEST_POSTGRES_URL", "").strip()
        if not cls.pg_url:
            raise unittest.SkipTest(
                "TEST_POSTGRES_URL is not configured; skipping PostgreSQL concurrency test."
            )
        parsed = make_url(cls.pg_url)
        if not parsed.drivername.startswith("postgresql"):
            raise unittest.SkipTest("TEST_POSTGRES_URL must be a PostgreSQL URL.")
        if parsed.database in ("face_attendance", "face_attendance_migration_test"):
            raise RuntimeError(
                f"SAFETY REFUSAL: TEST_POSTGRES_URL must never point to '{parsed.database}'."
            )

        cls.test_schema = f"test_conc_inv_{uuid.uuid4().hex[:8]}"
        cls.admin_engine = create_engine(cls.pg_url)
        with cls.admin_engine.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA "{cls.test_schema}"'))

        cls.engine = create_engine(
            cls.pg_url,
            connect_args={"options": f"-csearch_path={cls.test_schema}"},
        )
        cls.SessionLocal = sessionmaker(
            autocommit=False, autoflush=False, bind=cls.engine
        )
        cls.tables = [
            User.__table__,
            Institute.__table__,
            InstituteMembership.__table__,
            device.Device.__table__,
            AuditLog.__table__,
            email_verification_token.EmailVerificationToken.__table__,
            InstituteInvitation.__table__,
        ]
        Base.metadata.create_all(cls.engine, tables=cls.tables)

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "engine"):
            Base.metadata.drop_all(cls.engine, tables=list(reversed(cls.tables)))
            cls.engine.dispose()
        if hasattr(cls, "admin_engine"):
            with cls.admin_engine.begin() as conn:
                conn.execute(text(f'DROP SCHEMA IF EXISTS "{cls.test_schema}" RESTRICT'))
            cls.admin_engine.dispose()

    def test_concurrent_invitation_acceptance_creates_single_membership(self):
        db = self.SessionLocal()
        try:
            inst = Institute(
                name="Concurrent Test Institute",
                slug="concurrent-test-inst",
                email="conc@test.edu",
                status="APPROVED",
                timezone="Asia/Kolkata",
            )
            inviter = User(
                name="Inviter",
                email="inviter@test.edu",
                password_hash=hash_password("pass1234"),
                is_platform_super_admin=False,
                is_active=True,
                requires_email_verification=False,
                token_version=1,
            )
            invitee = User(
                name="Invitee",
                email="invitee@test.edu",
                password_hash=hash_password("pass1234"),
                is_platform_super_admin=False,
                is_active=True,
                requires_email_verification=True,
                email_verified_at=datetime.now(timezone.utc),
                token_version=1,
            )
            db.add_all([inst, inviter, invitee])
            db.flush()

            raw_token, token_digest = generate_secure_token()
            inv = InstituteInvitation(
                institute_id=inst.id,
                invited_email="invitee@test.edu",
                role="TEACHER",
                token_hash=token_digest,
                status="PENDING",
                invited_by=inviter.id,
                expires_at=datetime.now(timezone.utc) + timedelta(hours=24),
            )
            db.add(inv)
            db.commit()
            inst_id, invitee_id, inv_id = inst.id, invitee.id, inv.id
        finally:
            db.close()

        barrier = threading.Barrier(2)

        def _worker():
            session = self.SessionLocal()
            try:
                u = session.query(User).filter(User.id == invitee_id).first()
                barrier.wait(timeout=10)
                return accept_invitation(
                    payload=InvitationAcceptRequest(token=raw_token),
                    user=u,
                    db=session,
                )
            finally:
                session.close()

        successes = []
        conflicts = []
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(_worker), pool.submit(_worker)]
            for fut in futures:
                try:
                    successes.append(fut.result())
                except HTTPException as exc:
                    conflicts.append(exc)

        self.assertEqual(len(successes), 1)
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0].status_code, 409)

        verify_db = self.SessionLocal()
        try:
            mem_count = (
                verify_db.query(InstituteMembership)
                .filter(
                    InstituteMembership.institute_id == inst_id,
                    InstituteMembership.user_id == invitee_id,
                )
                .count()
            )
            self.assertEqual(mem_count, 1)

            inv_row = (
                verify_db.query(InstituteInvitation)
                .filter(InstituteInvitation.id == inv_id)
                .first()
            )
            self.assertEqual(inv_row.status, "ACCEPTED")

            audit_count = (
                verify_db.query(AuditLog)
                .filter(
                    AuditLog.institute_id == inst_id,
                    AuditLog.action == "MEMBERSHIP_INVITATION_ACCEPTED",
                    AuditLog.entity_id == str(inv_id),
                )
                .count()
            )
            self.assertEqual(audit_count, 1)
        finally:
            verify_db.close()


if __name__ == "__main__":
    unittest.main()
