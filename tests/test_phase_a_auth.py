import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Ensure backend/ is on sys.path and backend/.env is loaded
BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from jose import jwt
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.auth import login, select_institute
from app.api.me import get_me
from app.core.auth import (
    TOKEN_SCOPE_PLATFORM,
    TOKEN_SCOPE_SELECT,
    TOKEN_SCOPE_TENANT,
    create_access_token,
    decode_access_token,
)
from app.core.config import ALGORITHM, SECRET_KEY
from app.core.dependencies import (
    get_current_user,
    get_platform_super_admin,
    get_tenant_context,
    get_token_payload,
    require_roles,
)
from app.core.security import hash_password, verify_password
from app.models.institute import Institute
from app.models.institute_membership import InstituteMembership
from app.models.user import User
from app.schemas.auth import LoginRequest, SelectInstituteRequest


class PhaseAAuthTestCase(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        User.__table__.create(self.engine)
        Institute.__table__.create(self.engine)
        InstituteMembership.__table__.create(self.engine)
        SessionTesting = sessionmaker(
            autocommit=False, autoflush=False, bind=self.engine
        )
        self.db = SessionTesting()

        # Seed Institute 1 (APPROVED) and Institute 2 (APPROVED) and Institute 3 (SUSPENDED)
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
            name="Second Academy",
            slug="second-academy",
            email="second@example.com",
            status="APPROVED",
            timezone="Asia/Kolkata",
        )
        self.inst3 = Institute(
            id=3,
            name="Suspended Institute",
            slug="suspended-institute",
            email="susp@example.com",
            status="SUSPENDED",
            timezone="Asia/Kolkata",
        )
        self.db.add_all([self.inst1, self.inst2, self.inst3])

        # Migrated single-institute admin
        self.admin_hash = hash_password("admin123")
        self.user1 = User(
            id=1,
            name="Administrator",
            email="admin@school.com",
            password_hash=self.admin_hash,
            is_platform_super_admin=False,
            is_active=True,
            token_version=1,
        )
        # Multi-institute user
        self.user2 = User(
            id=2,
            name="Multi User",
            email="multi@school.com",
            password_hash=hash_password("multi123"),
            is_platform_super_admin=False,
            is_active=True,
            token_version=1,
        )
        # Platform Super Admin
        self.super_admin = User(
            id=3,
            name="Platform Super Admin",
            email="super@platform.com",
            password_hash=hash_password("super123"),
            is_platform_super_admin=True,
            is_active=True,
            token_version=1,
        )
        # Inactive user
        self.inactive_user = User(
            id=4,
            name="Inactive User",
            email="inactive@school.com",
            password_hash=hash_password("pass1234"),
            is_platform_super_admin=False,
            is_active=False,
            token_version=1,
        )
        self.db.add_all(
            [self.user1, self.user2, self.super_admin, self.inactive_user]
        )

        self.db.add_all(
            [
                InstituteMembership(
                    user_id=1, institute_id=1, role="INSTITUTE_ADMIN", is_active=True
                ),
                InstituteMembership(
                    user_id=2, institute_id=1, role="TEACHER", is_active=True
                ),
                InstituteMembership(
                    user_id=2, institute_id=2, role="VIEWER", is_active=True
                ),
                InstituteMembership(
                    user_id=2, institute_id=3, role="INSTITUTE_ADMIN", is_active=True
                ),
            ]
        )
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def _creds(self, token: str) -> HTTPAuthorizationCredentials:
        return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)

    def test_01_02_03_04_login_single_institute_and_jwt_claims(self):
        self.assertTrue(verify_password("admin123", self.user1.password_hash))
        res = login(
            LoginRequest(email="admin@school.com", password="admin123"), db=self.db
        )
        self.assertEqual(res.token_type, "bearer")
        self.assertEqual(res.scope, TOKEN_SCOPE_TENANT)
        self.assertEqual(res.institute_id, 1)
        self.assertEqual(res.role, "INSTITUTE_ADMIN")

        claims = decode_access_token(res.access_token)
        self.assertEqual(claims["sub"], "1")
        self.assertNotEqual(claims["sub"], "admin@school.com")
        self.assertEqual(claims["tv"], 1)
        self.assertEqual(claims["scope"], TOKEN_SCOPE_TENANT)
        self.assertEqual(claims["inst_id"], 1)
        self.assertIn("iat", claims)
        self.assertIn("exp", claims)
        self.assertIn("jti", claims)

    def test_05_me_endpoint_tenant_and_platform(self):
        tenant_res = login(
            LoginRequest(email="admin@school.com", password="admin123"), db=self.db
        )
        payload = get_token_payload(self._creds(tenant_res.access_token))
        user = get_current_user(payload=payload, db=self.db)
        me = get_me(payload=payload, user=user, db=self.db)
        self.assertEqual(me.id, 1)
        self.assertEqual(me.email, "admin@school.com")
        self.assertEqual(me.institute_id, 1)
        self.assertEqual(me.institute_name, "Lovely Professional University")
        self.assertEqual(me.role, "INSTITUTE_ADMIN")
        self.assertEqual(me.scope, TOKEN_SCOPE_TENANT)

        plat_res = login(
            LoginRequest(email="super@platform.com", password="super123"), db=self.db
        )
        p_payload = get_token_payload(self._creds(plat_res.access_token))
        p_user = get_current_user(payload=p_payload, db=self.db)
        p_me = get_me(payload=p_payload, user=p_user, db=self.db)
        self.assertEqual(p_me.scope, TOKEN_SCOPE_PLATFORM)
        self.assertTrue(p_me.is_platform_super_admin)
        self.assertIsNone(p_me.institute_id)
        self.assertEqual(p_me.role, "PLATFORM_SUPER_ADMIN")

    def test_06_wrong_password_and_nonexistent_user_401(self):
        with self.assertRaises(HTTPException) as ctx1:
            login(LoginRequest(email="admin@school.com", password="wrong"), db=self.db)
        self.assertEqual(ctx1.exception.status_code, 401)

        with self.assertRaises(HTTPException) as ctx2:
            login(LoginRequest(email="nobody@school.com", password="wrong"), db=self.db)
        self.assertEqual(ctx2.exception.status_code, 401)

    def test_07_inactive_user_rejected(self):
        with self.assertRaises(HTTPException) as ctx:
            login(
                LoginRequest(email="inactive@school.com", password="pass1234"),
                db=self.db,
            )
        self.assertEqual(ctx.exception.status_code, 403)

        token = create_access_token("4", 1, TOKEN_SCOPE_TENANT, institute_id=1)
        payload = get_token_payload(self._creds(token))
        with self.assertRaises(HTTPException) as ctx2:
            get_current_user(payload=payload, db=self.db)
        self.assertEqual(ctx2.exception.status_code, 403)

    def test_08_token_version_mismatch_rejected(self):
        res = login(
            LoginRequest(email="admin@school.com", password="admin123"), db=self.db
        )
        self.user1.token_version = 2
        self.db.commit()

        payload = get_token_payload(self._creds(res.access_token))
        with self.assertRaises(HTTPException) as ctx:
            get_current_user(payload=payload, db=self.db)
        self.assertEqual(ctx.exception.status_code, 401)

    def test_09_expired_token_rejected(self):
        now = datetime.now(timezone.utc)
        expired_jwt = jwt.encode(
            {
                "sub": "1",
                "tv": 1,
                "scope": TOKEN_SCOPE_TENANT,
                "inst_id": 1,
                "iat": int((now - timedelta(hours=2)).timestamp()),
                "exp": int((now - timedelta(hours=1)).timestamp()),
                "jti": "expired123",
            },
            SECRET_KEY,
            algorithm=ALGORITHM,
        )
        with self.assertRaises(HTTPException) as ctx:
            get_token_payload(self._creds(expired_jwt))
        self.assertEqual(ctx.exception.status_code, 401)

    def test_10_tenant_token_cannot_access_platform_dependency(self):
        res = login(
            LoginRequest(email="admin@school.com", password="admin123"), db=self.db
        )
        payload = get_token_payload(self._creds(res.access_token))
        user = get_current_user(payload=payload, db=self.db)
        with self.assertRaises(HTTPException) as ctx:
            get_platform_super_admin(payload=payload, user=user)
        self.assertEqual(ctx.exception.status_code, 403)

    def test_11_platform_token_cannot_access_tenant_dependency(self):
        res = login(
            LoginRequest(email="super@platform.com", password="super123"), db=self.db
        )
        payload = get_token_payload(self._creds(res.access_token))
        user = get_current_user(payload=payload, db=self.db)
        with self.assertRaises(HTTPException) as ctx:
            get_tenant_context(payload=payload, user=user, db=self.db)
        self.assertEqual(ctx.exception.status_code, 403)

    def test_12_16_multi_institute_selection_and_invalid_selection(self):
        res = login(
            LoginRequest(email="multi@school.com", password="multi123"), db=self.db
        )
        self.assertTrue(res.requires_institute_selection)
        self.assertEqual(len(res.institutes), 2)  # Only APPROVED inst1 and inst2

        sel_payload = get_token_payload(self._creds(res.selection_token))
        # Selection token cannot be used as normal user token
        with self.assertRaises(HTTPException) as ctx_use:
            get_current_user(payload=sel_payload, db=self.db)
        self.assertEqual(ctx_use.exception.status_code, 401)

        # Valid selection of institute 2 -> role VIEWER
        token_res = select_institute(
            body=SelectInstituteRequest(institute_id=2),
            payload=sel_payload,
            db=self.db,
        )
        self.assertEqual(token_res.institute_id, 2)
        self.assertEqual(token_res.role, "VIEWER")

        # Invalid selection of suspended institute 3 -> 403
        with self.assertRaises(HTTPException) as ctx_susp:
            select_institute(
                body=SelectInstituteRequest(institute_id=3),
                payload=sel_payload,
                db=self.db,
            )
        self.assertEqual(ctx_susp.exception.status_code, 403)

        # Invalid selection of non-member institute -> 403
        with self.assertRaises(HTTPException) as ctx_nonmem:
            select_institute(
                body=SelectInstituteRequest(institute_id=999),
                payload=sel_payload,
                db=self.db,
            )
        self.assertEqual(ctx_nonmem.exception.status_code, 403)

    def test_13_inactive_membership_rejected(self):
        res = login(
            LoginRequest(email="admin@school.com", password="admin123"), db=self.db
        )
        mem = (
            self.db.query(InstituteMembership)
            .filter(
                InstituteMembership.user_id == 1,
                InstituteMembership.institute_id == 1,
            )
            .first()
        )
        mem.is_active = False
        self.db.commit()

        payload = get_token_payload(self._creds(res.access_token))
        user = get_current_user(payload=payload, db=self.db)
        with self.assertRaises(HTTPException) as ctx:
            get_tenant_context(payload=payload, user=user, db=self.db)
        self.assertEqual(ctx.exception.status_code, 403)

    def test_14_suspended_institute_rejected(self):
        res = login(
            LoginRequest(email="admin@school.com", password="admin123"), db=self.db
        )
        self.inst1.status = "SUSPENDED"
        self.db.commit()

        payload = get_token_payload(self._creds(res.access_token))
        user = get_current_user(payload=payload, db=self.db)
        with self.assertRaises(HTTPException) as ctx:
            get_tenant_context(payload=payload, user=user, db=self.db)
        self.assertEqual(ctx.exception.status_code, 403)

    def test_15_unauthorized_role_returns_403(self):
        # User 2 in institute 2 has VIEWER role
        res = login(
            LoginRequest(
                email="multi@school.com", password="multi123", institute_id=2
            ),
            db=self.db,
        )
        payload = get_token_payload(self._creds(res.access_token))
        user = get_current_user(payload=payload, db=self.db)
        ctx = get_tenant_context(payload=payload, user=user, db=self.db)

        checker = require_roles("INSTITUTE_ADMIN", "TEACHER")
        with self.assertRaises(HTTPException) as exc:
            checker(ctx=ctx)
        self.assertEqual(exc.exception.status_code, 403)

        viewer_checker = require_roles("VIEWER")
        self.assertEqual(viewer_checker(ctx=ctx).role, "VIEWER")


if __name__ == "__main__":
    unittest.main()
