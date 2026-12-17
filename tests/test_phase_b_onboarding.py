import sys
import unittest
from pathlib import Path
from unittest.mock import patch

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(element, compiler, **kw):
    return "JSON"


from app.api.auth import login, register_institute, verify_email
from app.api.memberships import (
    accept_invitation,
    create_invitation,
    deactivate_membership,
    list_memberships,
    update_membership,
)
from app.api.platform import (
    approve_institute,
    get_institute_detail,
    list_institutes,
    reactivate_institute,
    reject_institute,
    suspend_institute,
)
from app.core.dependencies import (
    get_current_user,
    get_platform_super_admin,
    get_tenant_context,
    get_token_payload,
    require_roles,
)
from app.core.security import hash_password
from app.models.audit_log import AuditLog
from app.models.device import Device
from app.models.email_verification_token import EmailVerificationToken
from app.models.institute import Institute
from app.models.institute_invitation import InstituteInvitation
from app.models.institute_membership import InstituteMembership
from app.models.user import User
from app.schemas.auth import (
    InstituteRegisterAdminInput,
    InstituteRegisterRequest,
    LoginRequest,
    VerifyEmailRequest,
)
from app.schemas.membership import (
    InvitationAcceptRequest,
    InvitationCreateRequest,
    MembershipUpdateRequest,
)
from app.schemas.platform import InstituteReasonRequest


class PhaseBOnboardingTestCase(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        User.__table__.create(self.engine)
        Institute.__table__.create(self.engine)
        InstituteMembership.__table__.create(self.engine)
        EmailVerificationToken.__table__.create(self.engine)
        InstituteInvitation.__table__.create(self.engine)
        Device.__table__.create(self.engine)
        AuditLog.__table__.create(self.engine)
        SessionTesting = sessionmaker(
            autocommit=False, autoflush=False, bind=self.engine
        )
        self.db = SessionTesting()

        self.super_admin = User(
            id=10,
            name="Super Admin",
            email="super@platform.com",
            password_hash=hash_password("superpass123"),
            is_platform_super_admin=True,
            is_active=True,
            token_version=1,
        )
        self.inst1 = Institute(
            id=1,
            name="Institute One",
            slug="institute-one",
            email="one@inst.com",
            status="APPROVED",
            timezone="Asia/Kolkata",
        )
        self.inst2 = Institute(
            id=2,
            name="Institute Two",
            slug="institute-two",
            email="two@inst.com",
            status="APPROVED",
            timezone="Asia/Kolkata",
        )
        self.admin1 = User(
            id=1,
            name="Admin One",
            email="admin1@inst.com",
            password_hash=hash_password("pass1234"),
            is_platform_super_admin=False,
            is_active=True,
            token_version=1,
        )
        self.admin2 = User(
            id=2,
            name="Admin Two",
            email="admin2@inst.com",
            password_hash=hash_password("pass1234"),
            is_platform_super_admin=False,
            is_active=True,
            token_version=1,
        )
        self.teacher_user = User(
            id=3,
            name="Teacher User",
            email="teacher@inst.com",
            password_hash=hash_password("pass1234"),
            is_platform_super_admin=False,
            is_active=True,
            token_version=1,
        )
        self.db.add_all(
            [
                self.super_admin,
                self.inst1,
                self.inst2,
                self.admin1,
                self.admin2,
                self.teacher_user,
            ]
        )
        self.db.flush()
        self.mem1 = InstituteMembership(
            user_id=1, institute_id=1, role="INSTITUTE_ADMIN", is_active=True
        )
        self.mem2 = InstituteMembership(
            user_id=2, institute_id=2, role="INSTITUTE_ADMIN", is_active=True
        )
        self.db.add_all([self.mem1, self.mem2])
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def _ctx(self, email: str, password: str):
        res = login(LoginRequest(email=email, password=password), db=self.db)
        creds = HTTPAuthorizationCredentials(
            scheme="Bearer", credentials=res.access_token
        )
        payload = get_token_payload(creds)
        user = get_current_user(payload=payload, db=self.db)
        return get_tenant_context(payload=payload, user=user, db=self.db)

    def test_01_valid_registration_pending_and_no_password_leak(self):
        req = InstituteRegisterRequest(
            name="Sunrise Coaching",
            slug="sunrise-coaching",
            email="contact@sunrise.edu",
            timezone="Asia/Kolkata",
            admin=InstituteRegisterAdminInput(
                name="Principal",
                email="principal@sunrise.edu",
                password="strongpassword1",
            ),
        )
        res = register_institute(req, db=self.db)
        self.assertEqual(res.status, "PENDING")
        self.assertEqual(res.slug, "sunrise-coaching")
        dumped = res.model_dump()
        self.assertNotIn("password", dumped)
        self.assertNotIn("password_hash", dumped)
        self.assertNotIn("access_token", dumped)

        # Pending institute cannot log into tenant context
        with self.assertRaises(HTTPException) as ctx:
            login(
                LoginRequest(
                    email="principal@sunrise.edu", password="strongpassword1"
                ),
                db=self.db,
            )
        self.assertEqual(ctx.exception.status_code, 403)

        audit = (
            self.db.query(AuditLog)
            .filter(AuditLog.action == "INSTITUTE_REGISTERED")
            .first()
        )
        self.assertIsNotNone(audit)
        self.assertEqual(audit.institute_id, res.institute_id)

    def test_02_03_04_registration_validation_errors(self):
        # Duplicate slug
        with self.assertRaises(HTTPException) as ctx_slug:
            register_institute(
                InstituteRegisterRequest(
                    name="Dup",
                    slug="institute-one",
                    email="dup@inst.com",
                    timezone="Asia/Kolkata",
                    admin=InstituteRegisterAdminInput(
                        name="A", email="newuser@inst.com", password="password123"
                    ),
                ),
                db=self.db,
            )
        self.assertEqual(ctx_slug.exception.status_code, 409)

        # Existing admin email
        with self.assertRaises(HTTPException) as ctx_email:
            register_institute(
                InstituteRegisterRequest(
                    name="New Inst",
                    slug="new-inst",
                    email="new@inst.com",
                    timezone="Asia/Kolkata",
                    admin=InstituteRegisterAdminInput(
                        name="A", email="admin1@inst.com", password="password123"
                    ),
                ),
                db=self.db,
            )
        self.assertEqual(ctx_email.exception.status_code, 409)

        # Invalid timezone
        with self.assertRaises(ValidationError):
            InstituteRegisterRequest(
                name="Bad TZ",
                slug="bad-tz",
                email="badtz@inst.com",
                timezone="Mars/Olympus",
                admin=InstituteRegisterAdminInput(
                    name="A", email="tz@inst.com", password="password123"
                ),
            )

    def test_05_non_super_admin_blocked_from_platform_endpoints(self):
        res = login(
            LoginRequest(email="admin1@inst.com", password="pass1234"), db=self.db
        )
        payload = get_token_payload(
            HTTPAuthorizationCredentials(scheme="Bearer", credentials=res.access_token)
        )
        user = get_current_user(payload=payload, db=self.db)
        with self.assertRaises(HTTPException) as ctx:
            get_platform_super_admin(payload=payload, user=user)
        self.assertEqual(ctx.exception.status_code, 403)

    def test_06_07_08_09_10_platform_lifecycle_and_invalid_transitions(self):
        reg = register_institute(
            InstituteRegisterRequest(
                name="Lifecycle Academy",
                slug="lifecycle-academy",
                email="life@academy.edu",
                timezone="Asia/Kolkata",
                admin=InstituteRegisterAdminInput(
                    name="Admin L", email="adminl@academy.edu", password="password123"
                ),
            ),
            db=self.db,
        )
        inst_id = reg.institute_id

        # List & detail
        pending_list = list_institutes(
            status="PENDING", page=1, limit=20, super_admin=self.super_admin, db=self.db
        )
        self.assertTrue(any(i.id == inst_id for i in pending_list))
        detail = get_institute_detail(
            institute_id=inst_id, super_admin=self.super_admin, db=self.db
        )
        self.assertEqual(detail.total_memberships, 1)

        # Cannot suspend a PENDING institute
        with self.assertRaises(HTTPException) as bad_susp:
            suspend_institute(
                institute_id=inst_id,
                payload=InstituteReasonRequest(reason="Not yet approved"),
                super_admin=self.super_admin,
                db=self.db,
            )
        self.assertEqual(bad_susp.exception.status_code, 409)

        # Approve PENDING -> APPROVED
        approved = approve_institute(
            institute_id=inst_id, super_admin=self.super_admin, db=self.db
        )
        self.assertEqual(approved.status, "APPROVED")
        self.assertEqual(approved.approved_by, self.super_admin.id)

        # Cannot approve again
        with self.assertRaises(HTTPException) as bad_app:
            approve_institute(
                institute_id=inst_id, super_admin=self.super_admin, db=self.db
            )
        self.assertEqual(bad_app.exception.status_code, 409)

        # Suspend APPROVED -> SUSPENDED
        suspended = suspend_institute(
            institute_id=inst_id,
            payload=InstituteReasonRequest(reason="Policy review"),
            super_admin=self.super_admin,
            db=self.db,
        )
        self.assertEqual(suspended.status, "SUSPENDED")

        # Reactivate SUSPENDED -> APPROVED
        reactivated = reactivate_institute(
            institute_id=inst_id, super_admin=self.super_admin, db=self.db
        )
        self.assertEqual(reactivated.status, "APPROVED")
        self.assertEqual(reactivated.approved_by, self.super_admin.id)

        # Reject a separate PENDING institute
        reg2 = register_institute(
            InstituteRegisterRequest(
                name="Reject Academy",
                slug="reject-academy",
                email="rej@academy.edu",
                timezone="Asia/Kolkata",
                admin=InstituteRegisterAdminInput(
                    name="Admin R", email="adminr@academy.edu", password="password123"
                ),
            ),
            db=self.db,
        )
        rejected = reject_institute(
            institute_id=reg2.institute_id,
            payload=InstituteReasonRequest(reason="Incomplete documentation"),
            super_admin=self.super_admin,
            db=self.db,
        )
        self.assertEqual(rejected.status, "REJECTED")

        # Verify audit logs created
        actions = {
            a.action
            for a in self.db.query(AuditLog).all()
        }
        self.assertTrue(
            {
                "INSTITUTE_REGISTERED",
                "INSTITUTE_APPROVED",
                "INSTITUTE_SUSPENDED",
                "INSTITUTE_REACTIVATED",
                "INSTITUTE_REJECTED",
            }.issubset(actions)
        )

    def test_11_to_16_membership_management_isolation_and_guards(self):
        ctx1 = self._ctx("admin1@inst.com", "pass1234")
        ctx2 = self._ctx("admin2@inst.com", "pass1234")

        # List own memberships only
        mems1 = list_memberships(ctx=ctx1, db=self.db)
        self.assertEqual(len(mems1), 1)
        self.assertEqual(mems1[0].email, "admin1@inst.com")

        # Create invitation & accept as teacher_user (using captured link token)
        sent_tokens = []

        class CaptureProvider:
            def send(self, msg):
                sent_tokens.append(msg.body_text.split("token=")[1].splitlines()[0].strip())

        with patch("app.api.memberships.get_email_provider", return_value=CaptureProvider()):
            inv = create_invitation(
                payload=InvitationCreateRequest(
                    email="teacher@inst.com", role="TEACHER"
                ),
                ctx=ctx1,
                db=self.db,
            )
            self.assertEqual(inv.role, "TEACHER")
            self.assertEqual(inv.status, "PENDING")

            # Duplicate pending invitation rejected
            with self.assertRaises(HTTPException) as dup:
                create_invitation(
                    payload=InvitationCreateRequest(
                        email="teacher@inst.com", role="VIEWER"
                    ),
                    ctx=ctx1,
                    db=self.db,
                )
            self.assertEqual(dup.exception.status_code, 409)

        created = accept_invitation(
            payload=InvitationAcceptRequest(token=sent_tokens[0]),
            user=self.teacher_user,
            db=self.db,
        )
        self.assertEqual(created.role, "TEACHER")
        self.assertEqual(created.institute_id, 1)

        # Platform role cannot be invited
        with self.assertRaises(ValidationError):
            InvitationCreateRequest(
                email="teacher@inst.com", role="PLATFORM_SUPER_ADMIN"
            )

        # Cross-tenant membership access blocked (admin2 cannot update/deactivate inst1's membership)
        with self.assertRaises(HTTPException) as cross_patch:
            update_membership(
                membership_id=created.id,
                payload=MembershipUpdateRequest(role="VIEWER"),
                ctx=ctx2,
                db=self.db,
            )
        self.assertEqual(cross_patch.exception.status_code, 404)

        with self.assertRaises(HTTPException) as cross_del:
            deactivate_membership(membership_id=created.id, ctx=ctx2, db=self.db)
        self.assertEqual(cross_del.exception.status_code, 404)

        # Platform role cannot be updated
        with self.assertRaises(ValidationError):
            MembershipUpdateRequest(role="PLATFORM_SUPER_ADMIN")

        # Last active INSTITUTE_ADMIN cannot be deactivated
        with self.assertRaises(HTTPException) as last_admin:
            deactivate_membership(membership_id=self.mem1.id, ctx=ctx1, db=self.db)
        self.assertEqual(last_admin.exception.status_code, 400)

        # Role change & deactivation on teacher membership succeed with audit logs
        updated = update_membership(
            membership_id=created.id,
            payload=MembershipUpdateRequest(role="ATTENDANCE_OPERATOR"),
            ctx=ctx1,
            db=self.db,
        )
        self.assertEqual(updated.role, "ATTENDANCE_OPERATOR")

        # Self-role-escalation blocked
        with self.assertRaises(HTTPException) as self_esc:
            update_membership(
                membership_id=self.mem1.id,
                payload=MembershipUpdateRequest(role="VIEWER"),
                ctx=ctx1,
                db=self.db,
            )
        self.assertEqual(self_esc.exception.status_code, 403)

        # Granting INSTITUTE_ADMIN is audited with elevated_admin_grant=True
        elevated = update_membership(
            membership_id=created.id,
            payload=MembershipUpdateRequest(role="INSTITUTE_ADMIN"),
            ctx=ctx1,
            db=self.db,
        )
        self.assertEqual(elevated.role, "INSTITUTE_ADMIN")
        admin_grant_log = (
            self.db.query(AuditLog)
            .filter(
                AuditLog.action == "MEMBERSHIP_ROLE_CHANGED",
                AuditLog.entity_id == str(created.id),
            )
            .order_by(AuditLog.id.desc())
            .first()
        )
        self.assertTrue(admin_grant_log.details["elevated_admin_grant"])

        deactivated = deactivate_membership(
            membership_id=created.id, ctx=ctx1, db=self.db
        )
        self.assertFalse(deactivated.is_active)

    def test_17_audit_log_not_created_on_rollback(self):
        before_count = self.db.query(AuditLog).count()
        with patch.object(self.db, "commit", side_effect=RuntimeError("DB failure")):
            with self.assertRaises(RuntimeError):
                register_institute(
                    InstituteRegisterRequest(
                        name="Rollback Inst",
                        slug="rollback-inst",
                        email="rb@inst.com",
                        timezone="Asia/Kolkata",
                        admin=InstituteRegisterAdminInput(
                            name="RB", email="rbuser@inst.com", password="password123"
                        ),
                    ),
                    db=self.db,
                )
        after_count = self.db.query(AuditLog).count()
        self.assertEqual(before_count, after_count)


if __name__ == "__main__":
    unittest.main()
