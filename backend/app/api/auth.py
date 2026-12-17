from datetime import datetime, timedelta, timezone
import secrets
from typing import Optional, Union

from app.core.auth import (
    TOKEN_SCOPE_PLATFORM,
    TOKEN_SCOPE_SELECT,
    TOKEN_SCOPE_TENANT,
    create_access_token,
)
from app.core.config import (
    ACCESS_TOKEN_EXPIRE_MINUTES,
    AUTH_COOKIE_NAME,
    COOKIE_SAMESITE,
    COOKIE_SECURE,
    CSRF_COOKIE_NAME,
    EMAIL_VERIFICATION_EXPIRE_HOURS,
    FRONTEND_BASE_URL,
    LOGIN_RATE_LIMIT,
    LOGIN_RATE_WINDOW_SECONDS,
    REGISTER_RATE_LIMIT,
    REGISTER_RATE_WINDOW_SECONDS,
    RESEND_VERIFICATION_COOLDOWN_SECONDS,
    SELECTION_TOKEN_EXPIRE_MINUTES,
)
from app.core.dependencies import get_token_payload
from app.core.rate_limit import SlidingWindowRateLimiter, resolve_client_ip
from app.core.security import hash_password, verify_password
from app.core.tokens import generate_secure_token, hash_token
from app.database.session import get_db
from app.models.audit_log import AuditLog
from app.models.email_verification_token import EmailVerificationToken
from app.models.institute import Institute
from app.models.institute_membership import InstituteMembership
from app.models.user import User
from app.schemas.auth import (
    InstituteOption,
    InstituteRegisterRequest,
    InstituteRegisterResponse,
    InstituteSelectionRequiredResponse,
    LoginRequest,
    ResendVerificationRequest,
    ResendVerificationResponse,
    SelectInstituteRequest,
    TokenResponse,
    VerifyEmailRequest,
    VerifyEmailResponse,
)
from app.services.email import EmailDeliveryError, EmailMessage, get_email_provider
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import func
from sqlalchemy.orm import Session

router = APIRouter()

_login_rate_limiter = SlidingWindowRateLimiter(
    name="human_auth_login",
    limit=LOGIN_RATE_LIMIT,
    window_seconds=LOGIN_RATE_WINDOW_SECONDS,
    detail="Too many login attempts. Please try again later.",
)

_register_rate_limiter = SlidingWindowRateLimiter(
    name="human_auth_register_institute",
    limit=REGISTER_RATE_LIMIT,
    window_seconds=REGISTER_RATE_WINDOW_SECONDS,
    detail="Too many institute registration attempts. Please try again later.",
)


def reset_login_rate_limiter() -> None:
    """Clear human login rate-limit counters (for isolated tests)."""
    _login_rate_limiter.reset()


def reset_register_rate_limiter() -> None:
    """Clear institute registration rate-limit counters (for isolated tests)."""
    _register_rate_limiter.reset()


def _set_auth_cookies(response: Optional[Response], access_token: str) -> None:
    """Attach HttpOnly session cookie and readable CSRF double-submit cookie."""
    if response is None:
        return
    max_age = ACCESS_TOKEN_EXPIRE_MINUTES * 60
    csrf_token = secrets.token_urlsafe(32)
    response.set_cookie(
        key=AUTH_COOKIE_NAME,
        value=access_token,
        max_age=max_age,
        httponly=True,
        secure=COOKIE_SECURE,
        samesite=COOKIE_SAMESITE,
        path="/",
    )
    response.set_cookie(
        key=CSRF_COOKIE_NAME,
        value=csrf_token,
        max_age=max_age,
        httponly=False,
        secure=COOKIE_SECURE,
        samesite=COOKIE_SAMESITE,
        path="/",
    )


def _clear_auth_cookies(response: Response) -> None:
    response.delete_cookie(key=AUTH_COOKIE_NAME, path="/")
    response.delete_cookie(key=CSRF_COOKIE_NAME, path="/")


@router.post(
    "/login",
    response_model=Union[TokenResponse, InstituteSelectionRequiredResponse],
)
def login(
    payload: LoginRequest,
    response: Response,
    request: Request = None,
    db: Session = Depends(get_db),
):
    if request is not None:
        client_ip = resolve_client_ip(request)
        _login_rate_limiter.enforce(client_ip)
    user = db.query(User).filter(User.email == payload.email).first()

    if not user or not verify_password(payload.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Invalid credentials")

    if not user.is_active:
        raise HTTPException(status_code=403, detail="User account is inactive")

    if user.requires_email_verification and user.email_verified_at is None:
        raise HTTPException(
            status_code=403,
            detail="Email verification required before signing in",
        )

    rows = (
        db.query(InstituteMembership, Institute)
        .join(Institute, InstituteMembership.institute_id == Institute.id)
        .filter(InstituteMembership.user_id == user.id)
        .all()
    )
    eligible = [
        (membership, institute)
        for membership, institute in rows
        if membership.is_active and institute.status == "APPROVED"
    ]

    if payload.institute_id is not None or payload.institute_slug is not None:
        matched = [
            (m, i)
            for m, i in eligible
            if (payload.institute_id is None or i.id == payload.institute_id)
            and (payload.institute_slug is None or i.slug == payload.institute_slug)
        ]
        if not matched:
            raise HTTPException(
                status_code=403,
                detail="Access to requested institute is not permitted",
            )
        membership, institute = matched[0]
        token = create_access_token(
            subject=str(user.id),
            token_version=user.token_version,
            scope=TOKEN_SCOPE_TENANT,
            institute_id=institute.id,
        )
        _set_auth_cookies(response, token)
        return TokenResponse(
            access_token=token,
            token_type="bearer",
            scope=TOKEN_SCOPE_TENANT,
            institute_id=institute.id,
            role=membership.role,
        )

    if user.is_platform_super_admin:
        token = create_access_token(
            subject=str(user.id),
            token_version=user.token_version,
            scope=TOKEN_SCOPE_PLATFORM,
        )
        _set_auth_cookies(response, token)
        return TokenResponse(
            access_token=token,
            token_type="bearer",
            scope=TOKEN_SCOPE_PLATFORM,
            role="PLATFORM_SUPER_ADMIN",
        )

    if len(eligible) == 1:
        membership, institute = eligible[0]
        token = create_access_token(
            subject=str(user.id),
            token_version=user.token_version,
            scope=TOKEN_SCOPE_TENANT,
            institute_id=institute.id,
        )
        _set_auth_cookies(response, token)
        return TokenResponse(
            access_token=token,
            token_type="bearer",
            scope=TOKEN_SCOPE_TENANT,
            institute_id=institute.id,
            role=membership.role,
        )

    if len(eligible) > 1:
        selection_token = create_access_token(
            subject=str(user.id),
            token_version=user.token_version,
            scope=TOKEN_SCOPE_SELECT,
            expires_minutes=SELECTION_TOKEN_EXPIRE_MINUTES,
        )
        return InstituteSelectionRequiredResponse(
            requires_institute_selection=True,
            selection_token=selection_token,
            token_type="bearer",
            institutes=[
                InstituteOption(
                    institute_id=institute.id,
                    name=institute.name,
                    slug=institute.slug,
                    role=membership.role,
                )
                for membership, institute in eligible
            ],
        )

    raise HTTPException(
        status_code=403,
        detail="No active membership in an approved institute",
    )


@router.post("/select-institute", response_model=TokenResponse)
def select_institute(
    body: SelectInstituteRequest,
    response: Response,
    payload: dict = Depends(get_token_payload),
    db: Session = Depends(get_db),
):
    if payload.get("scope") != TOKEN_SCOPE_SELECT:
        raise HTTPException(status_code=401, detail="Selection-scoped token required")

    user = db.query(User).filter(User.id == int(payload["sub"])).first()
    if not user:
        raise HTTPException(status_code=401, detail="User not found")
    if not user.is_active:
        raise HTTPException(status_code=403, detail="User account is inactive")

    if user.requires_email_verification and user.email_verified_at is None:
        raise HTTPException(
            status_code=403,
            detail="Email verification required before signing in",
        )
    if user.token_version != payload["tv"]:
        raise HTTPException(status_code=401, detail="Token has been invalidated")

    institute = db.query(Institute).filter(Institute.id == body.institute_id).first()
    if not institute:
        raise HTTPException(status_code=403, detail="Institute not found")
    if institute.status != "APPROVED":
        raise HTTPException(
            status_code=403,
            detail=f"Institute is not approved (status: {institute.status})",
        )

    membership = (
        db.query(InstituteMembership)
        .filter(
            InstituteMembership.user_id == user.id,
            InstituteMembership.institute_id == institute.id,
        )
        .first()
    )
    if not membership or not membership.is_active:
        raise HTTPException(status_code=403, detail="Active institute membership required")

    token = create_access_token(
        subject=str(user.id),
        token_version=user.token_version,
        scope=TOKEN_SCOPE_TENANT,
        institute_id=institute.id,
    )
    _set_auth_cookies(response, token)
    return TokenResponse(
        access_token=token,
        token_type="bearer",
        scope=TOKEN_SCOPE_TENANT,
        institute_id=institute.id,
        role=membership.role,
    )


@router.post("/logout")
def logout(response: Response):
    """Clear HttpOnly authentication and CSRF cookies."""
    _clear_auth_cookies(response)
    return {"message": "Signed out"}


@router.post(
    "/register-institute",
    response_model=InstituteRegisterResponse,
    status_code=status.HTTP_201_CREATED,
)
def register_institute(
    payload: InstituteRegisterRequest,
    request: Request = None,
    db: Session = Depends(get_db),
):
    if request is not None:
        client_ip = resolve_client_ip(request)
        _register_rate_limiter.enforce(client_ip)
    existing_institute = (
        db.query(Institute).filter(Institute.slug == payload.slug).first()
    )
    if existing_institute:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An institute with this slug already exists",
        )

    existing_user = (
        db.query(User)
        .filter(func.lower(User.email) == payload.admin.email.lower())
        .first()
    )
    if existing_user:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "An account with this administrator email already exists. "
                "Please sign in before requesting an additional institute membership."
            ),
        )

    try:
        institute = Institute(
            name=payload.name,
            slug=payload.slug,
            email=payload.email,
            phone=payload.phone,
            address=payload.address,
            timezone=payload.timezone,
            status="PENDING",
        )
        db.add(institute)

        user = User(
            name=payload.admin.name,
            email=payload.admin.email,
            password_hash=hash_password(payload.admin.password),
            is_platform_super_admin=False,
            is_active=True,
            requires_email_verification=True,
            email_verified_at=None,
            token_version=1,
        )
        db.add(user)
        db.flush()

        membership = InstituteMembership(
            user_id=user.id,
            institute_id=institute.id,
            role="INSTITUTE_ADMIN",
            is_active=True,
        )
        db.add(membership)

        raw_token, token_digest = generate_secure_token()
        now_utc = datetime.now(timezone.utc)
        db.add(
            EmailVerificationToken(
                user_id=user.id,
                token_hash=token_digest,
                expires_at=now_utc + timedelta(hours=EMAIL_VERIFICATION_EXPIRE_HOURS),
            )
        )

        db.add(
            AuditLog(
                institute_id=institute.id,
                actor_user_id=user.id,
                action="INSTITUTE_REGISTERED",
                entity_type="institute",
                entity_id=str(institute.id),
                details={"slug": institute.slug, "status": "PENDING"},
            )
        )
        db.add(
            AuditLog(
                institute_id=institute.id,
                actor_user_id=user.id,
                action="EMAIL_VERIFICATION_REQUESTED",
                entity_type="user",
                entity_id=str(user.id),
                details={"source": "register_institute"},
            )
        )
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise

    verify_url = f"{FRONTEND_BASE_URL}/verify-email?token={raw_token}"
    try:
        provider = get_email_provider()
        provider.send(
            EmailMessage(
                to_email=user.email,
                subject="Verify your email address — Face Attendance SaaS",
                body_text=(
                    f"Hello {user.name},\n\n"
                    f"Please verify your email address by visiting:\n{verify_url}\n\n"
                    f"This link expires in {EMAIL_VERIFICATION_EXPIRE_HOURS} hours."
                ),
            )
        )
        delivery_status = "SENT"
        msg = "Institute registration submitted. Please verify your email address; your institute is pending platform approval."
    except EmailDeliveryError:
        delivery_status = "PENDING_DELIVERY"
        msg = (
            "Institute registration submitted, but the verification email could not be "
            "delivered at this time. Use resend-verification once email delivery is available."
        )

    return InstituteRegisterResponse(
        institute_id=institute.id,
        name=institute.name,
        slug=institute.slug,
        status=institute.status,
        email_delivery_status=delivery_status,
        message=msg,
    )


def _as_utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


@router.post("/verify-email", response_model=VerifyEmailResponse)
def verify_email(payload: VerifyEmailRequest, db: Session = Depends(get_db)):
    token_digest = hash_token(payload.token)
    token_row = (
        db.query(EmailVerificationToken)
        .filter(EmailVerificationToken.token_hash == token_digest)
        .first()
    )
    now_utc = datetime.now(timezone.utc)

    if (
        not token_row
        or token_row.used_at is not None
        or _as_utc(token_row.expires_at) <= now_utc
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired verification token",
        )

    user = db.query(User).filter(User.id == token_row.user_id).first()
    if not user or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired verification token",
        )

    try:
        if user.email_verified_at is None:
            user.email_verified_at = now_utc
        token_row.used_at = now_utc

        # Invalidate any other outstanding unused tokens for this user
        (
            db.query(EmailVerificationToken)
            .filter(
                EmailVerificationToken.user_id == user.id,
                EmailVerificationToken.id != token_row.id,
                EmailVerificationToken.used_at.is_(None),
            )
            .update({EmailVerificationToken.used_at: now_utc}, synchronize_session=False)
        )

        db.add(
            AuditLog(
                institute_id=None,
                actor_user_id=user.id,
                action="EMAIL_VERIFIED",
                entity_type="user",
                entity_id=str(user.id),
                details={"verified_at": now_utc.isoformat()},
            )
        )
        db.commit()
    except Exception:
        db.rollback()
        raise

    return VerifyEmailResponse(
        verified=True,
        message="Email address verified successfully.",
    )


@router.post("/resend-verification", response_model=ResendVerificationResponse)
def resend_verification(
    payload: ResendVerificationRequest, db: Session = Depends(get_db)
):
    try:
        provider = get_email_provider()
    except EmailDeliveryError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Email delivery provider is currently unavailable",
        )

    uniform_msg = (
        "If an unverified account exists for this email, a verification link has been sent."
    )
    user = (
        db.query(User)
        .filter(func.lower(User.email) == payload.email.lower())
        .first()
    )
    if (
        not user
        or not user.is_active
        or not user.requires_email_verification
        or user.email_verified_at is not None
    ):
        return ResendVerificationResponse(message=uniform_msg)

    now_utc = datetime.now(timezone.utc)
    latest_token = (
        db.query(EmailVerificationToken)
        .filter(EmailVerificationToken.user_id == user.id)
        .order_by(EmailVerificationToken.id.desc())
        .first()
    )
    if (
        latest_token
        and (now_utc - _as_utc(latest_token.created_at)).total_seconds()
        < RESEND_VERIFICATION_COOLDOWN_SECONDS
    ):
        return ResendVerificationResponse(message=uniform_msg)

    recent_count = (
        db.query(EmailVerificationToken)
        .filter(
            EmailVerificationToken.user_id == user.id,
            EmailVerificationToken.created_at >= now_utc - timedelta(hours=1),
        )
        .count()
    )
    if recent_count >= 5:
        return ResendVerificationResponse(message=uniform_msg)

    try:
        raw_token, token_digest = generate_secure_token()
        (
            db.query(EmailVerificationToken)
            .filter(
                EmailVerificationToken.user_id == user.id,
                EmailVerificationToken.used_at.is_(None),
            )
            .update({EmailVerificationToken.used_at: now_utc}, synchronize_session=False)
        )
        db.add(
            EmailVerificationToken(
                user_id=user.id,
                token_hash=token_digest,
                expires_at=now_utc + timedelta(hours=EMAIL_VERIFICATION_EXPIRE_HOURS),
            )
        )
        db.add(
            AuditLog(
                institute_id=None,
                actor_user_id=user.id,
                action="EMAIL_VERIFICATION_REQUESTED",
                entity_type="user",
                entity_id=str(user.id),
                details={"source": "resend_verification"},
            )
        )
        db.commit()
    except Exception:
        db.rollback()
        raise

    verify_url = f"{FRONTEND_BASE_URL}/verify-email?token={raw_token}"
    try:
        provider.send(
            EmailMessage(
                to_email=user.email,
                subject="Verify your email address — Face Attendance SaaS",
                body_text=(
                    f"Hello {user.name},\n\n"
                    f"Please verify your email address by visiting:\n{verify_url}\n\n"
                    f"This link expires in {EMAIL_VERIFICATION_EXPIRE_HOURS} hours."
                ),
            )
        )
    except EmailDeliveryError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Email delivery provider is currently unavailable",
        )

    return ResendVerificationResponse(message=uniform_msg)
