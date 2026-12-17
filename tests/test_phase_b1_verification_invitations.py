import sys
import unittest
from datetime import datetime, timedelta, timezone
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


from app.api.auth import login, register_institute, resend_verification, verify_email
from app.api.memberships import (
    accept_invitation,
    create_invitation,
    list_invitations,
    revoke_invitation,
)
from app.core.dependencies import (
    get_current_user,
    get_tenant_context,
    get_token_payload,
)
from app.core.security import hash_password
from app.core.tokens import generate_secure_token, hash_token
from app.database.base import Base
import app.main  # noqa: F401
import app.models  # noqa: F401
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
    ResendVerificationRequest,
    VerifyEmailRequest,
)
from app.schemas.membership import InvitationAcceptRequest, InvitationCreateRequest
from app.services.email.base import (
    EmailDeliveryError,
    EmailMessage,
    EmailProviderUnavailableError,
)
from app.services.email.console_provider import ConsoleEmailProvider
from app.services.email.smtp_provider import SMTPEmailProvider


class _CapturingProvider:
    def __init__(self):
        self.messages: list[EmailMessage] = []

    def send(self, message: EmailMessage) -> None:
        self.messages.append(message)

    def extract_token(self, index: int = -1) -> str:
        return (
            self.messages[index]
            .body_text.split("token=")[1]
            .splitlines()[0]
            .strip()
        )


class PhaseB1VerificationInvitationsTestCase(unittest.TestCase):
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

        self.inst1 = Institute(
            id=1,
            name="Lovely Professional University",
            slug="lovely-professional-university",
            email="eca@gmail.com",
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
        # Grandfathered legacy user (requires_email_verification=False, email_verified_at=None)
        self.legacy_admin = User(
            id=1,
            name="Legacy Admin",
            email="admin@school.com",
            password_hash=hash_password("pass1234"),
            is_platform_super_admin=False,
            is_active=True,
            requires_email_verification=False,
            email_verified_at=None,
            token_version=1,
        )
        self.inst2_admin = User(
            id=2,
            name="Admin Two",
            email="admin2@inst.com",
            password_hash=hash_password("pass1234"),
            is_platform_super_admin=False,
            is_active=True,
            requires_email_verification=False,
            token_version=1,
        )
        self.verified_user = User(
            id=3,
            name="Verified Invite User",
            email="invitee@inst.com",
            password_hash=hash_password("pass1234"),
            is_platform_super_admin=False,
            is_active=True,
            requires_email_verification=True,
            email_verified_at=datetime.now(timezone.utc),
            token_version=1,
        )
        self.other_user = User(
            id=4,
            name="Other User",
            email="other@inst.com",
            password_hash=hash_password("pass1234"),
            is_platform_super_admin=False,
            is_active=True,
            requires_email_verification=True,
            email_verified_at=datetime.now(timezone.utc),
            token_version=1,
        )
        self.unverified_user = User(
            id=5,
            name="Unverified User",
            email="unverified@inst.com",
            password_hash=hash_password("pass1234"),
            is_platform_super_admin=False,
            is_active=True,
            requires_email_verification=True,
            email_verified_at=None,
            token_version=1,
        )
        self.db.add_all(
            [
                self.inst1,
                self.inst2,
                self.legacy_admin,
                self.inst2_admin,
                self.verified_user,
                self.other_user,
                self.unverified_user,
            ]
        )
        self.db.flush()
        self.db.add_all(
            [
                InstituteMembership(
                    user_id=1, institute_id=1, role="INSTITUTE_ADMIN", is_active=True
                ),
                InstituteMembership(
                    user_id=2, institute_id=2, role="INSTITUTE_ADMIN", is_active=True
                ),
            ]
        )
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

    def test_01_legacy_admin_retains_login_without_email_verified_at(self):
        res = login(
            LoginRequest(email="admin@school.com", password="pass1234"), db=self.db
        )
        self.assertEqual(res.institute_id, 1)
        self.assertEqual(res.role, "INSTITUTE_ADMIN")

    def test_02_registration_verification_flow_and_token_rules(self):
        cap = _CapturingProvider()
        with patch("app.api.auth.get_email_provider", return_value=cap):
            reg = register_institute(
                InstituteRegisterRequest(
                    name="Verify School",
                    slug="verify-school",
                    email="school@verify.edu",
                    timezone="Asia/Kolkata",
                    admin=InstituteRegisterAdminInput(
                        name="New Admin",
                        email="newadmin@verify.edu",
                        password="password123",
                    ),
                ),
                db=self.db,
            )
        self.assertEqual(reg.email_delivery_status, "SENT")
        raw_token = cap.extract_token()

        # Login before verification is rejected
        with self.assertRaises(HTTPException) as pre_login:
            login(
                LoginRequest(email="newadmin@verify.edu", password="password123"),
                db=self.db,
            )
        self.assertEqual(pre_login.exception.status_code, 403)

        # Invalid token rejected
        with self.assertRaises(HTTPException) as bad_tok:
            verify_email(VerifyEmailRequest(token="not-a-valid-token"), db=self.db)
        self.assertEqual(bad_tok.exception.status_code, 400)

        # Add an extra unused token to verify invalidation of other outstanding tokens
        new_user = (
            self.db.query(User).filter(User.email == "newadmin@verify.edu").first()
        )
        _, extra_hash = generate_secure_token()
        extra_tok = EmailVerificationToken(
            user_id=new_user.id,
            token_hash=extra_hash,
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        )
        self.db.add(extra_tok)
        self.db.commit()

        # Valid token verifies email
        ver_res = verify_email(VerifyEmailRequest(token=raw_token), db=self.db)
        self.assertTrue(ver_res.verified)
        self.db.refresh(new_user)
        self.db.refresh(extra_tok)
        self.assertIsNotNone(new_user.email_verified_at)
        self.assertIsNotNone(extra_tok.used_at)

        # Reused token rejected
        with self.assertRaises(HTTPException) as reuse:
            verify_email(VerifyEmailRequest(token=raw_token), db=self.db)
        self.assertEqual(reuse.exception.status_code, 400)

        # Expired token rejected
        raw_exp, hash_exp = generate_secure_token()
        self.db.add(
            EmailVerificationToken(
                user_id=self.unverified_user.id,
                token_hash=hash_exp,
                expires_at=datetime.now(timezone.utc) - timedelta(minutes=5),
            )
        )
        self.db.commit()
        with self.assertRaises(HTTPException) as exp_ctx:
            verify_email(VerifyEmailRequest(token=raw_exp), db=self.db)
        self.assertEqual(exp_ctx.exception.status_code, 400)

        # After verification, institute is still PENDING so tenant login returns 403 (not email error)
        with self.assertRaises(HTTPException) as pend_ctx:
            login(
                LoginRequest(email="newadmin@verify.edu", password="password123"),
                db=self.db,
            )
        self.assertEqual(pend_ctx.exception.status_code, 403)
        self.assertIn("No active membership", pend_ctx.exception.detail)

        # Approve institute -> login now succeeds
        inst = self.db.query(Institute).filter(Institute.id == reg.institute_id).first()
        inst.status = "APPROVED"
        self.db.commit()
        ok_login = login(
            LoginRequest(email="newadmin@verify.edu", password="password123"),
            db=self.db,
        )
        self.assertEqual(ok_login.institute_id, reg.institute_id)

    def test_03_invitation_lifecycle_security_and_isolation(self):
        ctx1 = self._ctx("admin@school.com", "pass1234")
        ctx2 = self._ctx("admin2@inst.com", "pass1234")
        cap = _CapturingProvider()

        with patch("app.api.memberships.get_email_provider", return_value=cap):
            inv = create_invitation(
                payload=InvitationCreateRequest(
                    email="invitee@inst.com", role="TEACHER"
                ),
                ctx=ctx1,
                db=self.db,
            )
            self.assertEqual(inv.status, "PENDING")
            self.assertNotIn("token_hash", inv.model_dump())

            # Duplicate pending invitation rejected
            with self.assertRaises(HTTPException) as dup:
                create_invitation(
                    payload=InvitationCreateRequest(
                        email="invitee@inst.com", role="VIEWER"
                    ),
                    ctx=ctx1,
                    db=self.db,
                )
            self.assertEqual(dup.exception.status_code, 409)

        raw_token = cap.extract_token()

        # List invitations returns history without token_hash
        listed = list_invitations(ctx=ctx1, db=self.db)
        self.assertEqual(len(listed), 1)
        self.assertNotIn("token_hash", listed[0].model_dump())

        # Cross-institute isolation: inst2 admin cannot list or revoke inst1's invitation
        self.assertEqual(len(list_invitations(ctx=ctx2, db=self.db)), 0)
        with self.assertRaises(HTTPException) as cross_rev:
            revoke_invitation(invitation_id=inv.id, ctx=ctx2, db=self.db)
        self.assertEqual(cross_rev.exception.status_code, 404)

        # Wrong user cannot accept
        with self.assertRaises(HTTPException) as wrong_u:
            accept_invitation(
                payload=InvitationAcceptRequest(token=raw_token),
                user=self.other_user,
                db=self.db,
            )
        self.assertEqual(wrong_u.exception.status_code, 403)

        # Unverified user cannot accept
        raw_unv, hash_unv = generate_secure_token()
        self.db.add(
            InstituteInvitation(
                institute_id=1,
                invited_email="unverified@inst.com",
                role="VIEWER",
                token_hash=hash_unv,
                status="PENDING",
                invited_by=1,
                expires_at=datetime.now(timezone.utc) + timedelta(hours=24),
            )
        )
        self.db.commit()
        with self.assertRaises(HTTPException) as unv_ctx:
            accept_invitation(
                payload=InvitationAcceptRequest(token=raw_unv),
                user=self.unverified_user,
                db=self.db,
            )
        self.assertEqual(unv_ctx.exception.status_code, 403)

        # Intended verified user accepts -> membership created with exact role
        mem = accept_invitation(
            payload=InvitationAcceptRequest(token=raw_token),
            user=self.verified_user,
            db=self.db,
        )
        self.assertEqual(mem.role, "TEACHER")
        self.assertEqual(mem.institute_id, 1)

        # Reused invitation rejected
        with self.assertRaises(HTTPException) as reuse:
            accept_invitation(
                payload=InvitationAcceptRequest(token=raw_token),
                user=self.verified_user,
                db=self.db,
            )
        self.assertEqual(reuse.exception.status_code, 409)

        # Expired invitation rejected
        raw_exp, hash_exp = generate_secure_token()
        self.db.add(
            InstituteInvitation(
                institute_id=1,
                invited_email="other@inst.com",
                role="VIEWER",
                token_hash=hash_exp,
                status="PENDING",
                invited_by=1,
                expires_at=datetime.now(timezone.utc) - timedelta(minutes=1),
            )
        )
        self.db.commit()
        with self.assertRaises(HTTPException) as exp_inv:
            accept_invitation(
                payload=InvitationAcceptRequest(token=raw_exp),
                user=self.other_user,
                db=self.db,
            )
        self.assertEqual(exp_inv.exception.status_code, 400)

        # Revoked invitation rejected
        with patch("app.api.memberships.get_email_provider", return_value=cap):
            inv_rev = create_invitation(
                payload=InvitationCreateRequest(
                    email="other@inst.com", role="ATTENDANCE_OPERATOR"
                ),
                ctx=ctx1,
                db=self.db,
            )
        raw_rev_tok = cap.extract_token()
        revoked = revoke_invitation(invitation_id=inv_rev.id, ctx=ctx1, db=self.db)
        self.assertEqual(revoked.status, "REVOKED")
        with self.assertRaises(HTTPException) as rev_acc:
            accept_invitation(
                payload=InvitationAcceptRequest(token=raw_rev_tok),
                user=self.other_user,
                db=self.db,
            )
        self.assertEqual(rev_acc.exception.status_code, 409)

        # Platform role cannot be invited
        with self.assertRaises(ValidationError):
            InvitationCreateRequest(
                email="other@inst.com", role="PLATFORM_SUPER_ADMIN"
            )

        # Audit logs recorded
        actions = {a.action for a in self.db.query(AuditLog).all()}
        self.assertTrue(
            {
                "MEMBERSHIP_INVITED",
                "MEMBERSHIP_INVITATION_ACCEPTED",
                "MEMBERSHIP_INVITATION_EXPIRED",
                "MEMBERSHIP_INVITATION_REVOKED",
            }.issubset(actions)
        )

    def test_04_email_provider_safety_and_delivery_failure(self):
        # Console provider works in development, blocked in production
        ConsoleEmailProvider(environment="development")
        with self.assertRaises(EmailProviderUnavailableError):
            ConsoleEmailProvider(environment="production")

        # Missing SMTP config fails safely
        with self.assertRaises(EmailProviderUnavailableError):
            SMTPEmailProvider(
                host=None,
                port=587,
                username=None,
                password=None,
                from_email="noreply@example.com",
            )

        # Delivery failure on register_institute returns PENDING_DELIVERY (not SENT)
        class FailingProvider:
            def send(self, msg):
                raise EmailDeliveryError("SMTP down")

        with patch("app.api.auth.get_email_provider", return_value=FailingProvider()):
            reg = register_institute(
                InstituteRegisterRequest(
                    name="Failing Mail School",
                    slug="failing-mail-school",
                    email="fail@school.edu",
                    timezone="Asia/Kolkata",
                    admin=InstituteRegisterAdminInput(
                        name="Admin F",
                        email="adminf@school.edu",
                        password="password123",
                    ),
                ),
                db=self.db,
            )
        self.assertEqual(reg.email_delivery_status, "PENDING_DELIVERY")
        self.assertIn("could not be delivered", reg.message)

        # Delivery failure on create_invitation rolls back invitation
        ctx1 = self._ctx("admin@school.com", "pass1234")
        with patch("app.api.memberships.get_email_provider", return_value=FailingProvider()):
            with self.assertRaises(HTTPException) as inv_fail:
                create_invitation(
                    payload=InvitationCreateRequest(
                        email="failinv@inst.com", role="VIEWER"
                    ),
                    ctx=ctx1,
                    db=self.db,
                )
        self.assertEqual(inv_fail.exception.status_code, 503)
        self.assertEqual(
            self.db.query(InstituteInvitation)
            .filter(InstituteInvitation.invited_email == "failinv@inst.com")
            .count(),
            0,
        )

    def test_05_resend_verification_cooldown_cap_and_uniform_responses(self):
        cap = _CapturingProvider()
        # Disabled provider -> 503 (never falsely reports delivery)
        with patch(
            "app.api.auth.get_email_provider",
            side_effect=EmailProviderUnavailableError("disabled"),
        ):
            with self.assertRaises(HTTPException) as unavail:
                resend_verification(
                    ResendVerificationRequest(email="unverified@inst.com"),
                    db=self.db,
                )
            self.assertEqual(unavail.exception.status_code, 503)

        # Backdate an initial token by 120s so first resend is outside 60s cooldown
        now_utc = datetime.now(timezone.utc)
        _, h0 = generate_secure_token()
        old_tok = EmailVerificationToken(
            user_id=self.unverified_user.id,
            token_hash=h0,
            expires_at=now_utc + timedelta(hours=24),
            created_at=now_utc - timedelta(seconds=120),
        )
        self.db.add(old_tok)
        self.db.commit()

        with patch("app.api.auth.get_email_provider", return_value=cap):
            r1 = resend_verification(
                ResendVerificationRequest(email="unverified@inst.com"),
                db=self.db,
            )
            self.assertEqual(len(cap.messages), 1)
            self.db.refresh(old_tok)
            self.assertIsNotNone(old_tok.used_at)

            # Second call immediately inside 60s cooldown is throttled (no email sent, uniform 200)
            r2 = resend_verification(
                ResendVerificationRequest(email="unverified@inst.com"),
                db=self.db,
            )
            self.assertEqual(r1.message, r2.message)
            self.assertEqual(len(cap.messages), 1)

            # Unknown email, already-verified email, and legacy admin get exact same uniform response
            r_unknown = resend_verification(
                ResendVerificationRequest(email="doesnotexist@inst.com"),
                db=self.db,
            )
            r_verified = resend_verification(
                ResendVerificationRequest(email="invitee@inst.com"),
                db=self.db,
            )
            r_legacy = resend_verification(
                ResendVerificationRequest(email="admin@school.com"),
                db=self.db,
            )
            self.assertEqual(r_unknown.message, r1.message)
            self.assertEqual(r_verified.message, r1.message)
            self.assertEqual(r_legacy.message, r1.message)
            self.assertEqual(len(cap.messages), 1)

            # Simulate 5 tokens already created within the last hour (hourly cap = 5)
            # Backdate latest token past 60s cooldown so cooldown does not mask hourly cap
            latest = (
                self.db.query(EmailVerificationToken)
                .filter(EmailVerificationToken.user_id == self.unverified_user.id)
                .order_by(EmailVerificationToken.id.desc())
                .first()
            )
            latest.created_at = now_utc - timedelta(minutes=10)
            for idx in range(3):
                _, hx = generate_secure_token()
                self.db.add(
                    EmailVerificationToken(
                        user_id=self.unverified_user.id,
                        token_hash=hx,
                        expires_at=now_utc + timedelta(hours=24),
                        created_at=now_utc - timedelta(minutes=20 + idx),
                    )
                )
            self.db.commit()

            # 5 tokens exist in last hour -> 6th request is throttled
            r_cap = resend_verification(
                ResendVerificationRequest(email="unverified@inst.com"),
                db=self.db,
            )
            self.assertEqual(r_cap.message, r1.message)
            self.assertEqual(len(cap.messages), 1)

    def test_06_full_model_registry_fk_resolution_and_registration(self):
        expected_tables = {
            "admins",
            "attendance",
            "audit_logs",
            "classes",
            "devices",
            "email_verification_tokens",
            "embedding_sync_changes",
            "face_embeddings",
            "institute_invitations",
            "institute_memberships",
            "institutes",
            "sections",
            "students",
            "users",
        }
        self.assertTrue(expected_tables.issubset(set(Base.metadata.tables.keys())))

        # Verify every foreign key target across Base.metadata resolves cleanly
        for table in Base.metadata.tables.values():
            for fk in table.foreign_keys:
                self.assertIsNotNone(fk.column)

        cap = _CapturingProvider()
        with patch("app.api.auth.get_email_provider", return_value=cap):
            res = register_institute(
                InstituteRegisterRequest(
                    name="Registry Check Academy",
                    slug="registry-check-academy",
                    email="regcheck@academy.edu",
                    timezone="Asia/Kolkata",
                    admin=InstituteRegisterAdminInput(
                        name="Admin Reg",
                        email="adminreg@academy.edu",
                        password="password123",
                    ),
                ),
                db=self.db,
            )
        self.assertEqual(res.status, "PENDING")
        self.assertEqual(res.email_delivery_status, "SENT")


if __name__ == "__main__":
    unittest.main()
