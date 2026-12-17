import hmac
from datetime import datetime, timedelta, timezone

from app.core.config import FRONTEND_BASE_URL, INVITATION_EXPIRE_HOURS
from app.core.dependencies import TenantContext, get_current_user, require_roles
from app.core.tokens import generate_secure_token, hash_token
from app.database.session import get_db
from app.models.audit_log import AuditLog
from app.models.institute import Institute
from app.models.institute_invitation import InstituteInvitation
from app.models.institute_membership import InstituteMembership
from app.models.user import User
from app.schemas.membership import (
    InvitationAcceptRequest,
    InvitationCreateRequest,
    InvitationSummaryResponse,
    MembershipActionResponse,
    MembershipItemResponse,
    MembershipUpdateRequest,
)
from app.services.email import EmailDeliveryError, EmailMessage, get_email_provider
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func
from sqlalchemy.orm import Session

router = APIRouter()


def _ensure_not_last_active_admin(
    db: Session,
    institute_id: int,
    membership: InstituteMembership,
    new_role: str,
    new_is_active: bool,
) -> None:
    """Prevent removing or demoting the last active INSTITUTE_ADMIN of an institute."""
    was_active_admin = membership.is_active and membership.role == "INSTITUTE_ADMIN"
    remains_active_admin = new_is_active and new_role == "INSTITUTE_ADMIN"
    if not was_active_admin or remains_active_admin:
        return

    active_admin_count = (
        db.query(InstituteMembership)
        .filter(
            InstituteMembership.institute_id == institute_id,
            InstituteMembership.role == "INSTITUTE_ADMIN",
            InstituteMembership.is_active == True,
        )
        .count()
    )
    if active_admin_count <= 1:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot remove or deactivate the last active INSTITUTE_ADMIN",
        )


@router.get("", response_model=list[MembershipItemResponse])
def list_memberships(
    ctx: TenantContext = Depends(require_roles("INSTITUTE_ADMIN")),
    db: Session = Depends(get_db),
):
    rows = (
        db.query(InstituteMembership, User)
        .join(User, InstituteMembership.user_id == User.id)
        .filter(InstituteMembership.institute_id == ctx.institute_id)
        .order_by(InstituteMembership.id.asc())
        .all()
    )
    return [
        MembershipItemResponse(
            id=membership.id,
            user_id=user.id,
            name=user.name,
            email=user.email,
            role=membership.role,
            is_active=membership.is_active,
            created_at=membership.created_at,
        )
        for membership, user in rows
    ]


def _as_utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _to_invitation_summary(
    inv: InstituteInvitation, message: str = None
) -> InvitationSummaryResponse:
    return InvitationSummaryResponse(
        id=inv.id,
        institute_id=inv.institute_id,
        invited_email=inv.invited_email,
        role=inv.role,
        status=inv.status,
        invited_by=inv.invited_by,
        expires_at=inv.expires_at,
        accepted_at=inv.accepted_at,
        revoked_at=inv.revoked_at,
        created_at=inv.created_at,
        message=message,
    )


@router.get("/invitations", response_model=list[InvitationSummaryResponse])
def list_invitations(
    ctx: TenantContext = Depends(require_roles("INSTITUTE_ADMIN")),
    db: Session = Depends(get_db),
):
    invitations = (
        db.query(InstituteInvitation)
        .filter(InstituteInvitation.institute_id == ctx.institute_id)
        .order_by(InstituteInvitation.id.desc())
        .all()
    )
    return [_to_invitation_summary(inv) for inv in invitations]


@router.post(
    "/invitations",
    response_model=InvitationSummaryResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_invitation(
    payload: InvitationCreateRequest,
    ctx: TenantContext = Depends(require_roles("INSTITUTE_ADMIN")),
    db: Session = Depends(get_db),
):
    normalized_email = payload.email.strip().lower()

    existing_user = (
        db.query(User).filter(func.lower(User.email) == normalized_email).first()
    )
    if existing_user:
        existing_mem = (
            db.query(InstituteMembership)
            .filter(
                InstituteMembership.institute_id == ctx.institute_id,
                InstituteMembership.user_id == existing_user.id,
            )
            .first()
        )
        if existing_mem:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="User already has a membership in this institute",
            )

    now_utc = datetime.now(timezone.utc)
    pending_inv = (
        db.query(InstituteInvitation)
        .filter(
            InstituteInvitation.institute_id == ctx.institute_id,
            func.lower(InstituteInvitation.invited_email) == normalized_email,
            InstituteInvitation.status == "PENDING",
        )
        .first()
    )
    if pending_inv:
        if _as_utc(pending_inv.expires_at) <= now_utc:
            pending_inv.status = "EXPIRED"
            db.add(
                AuditLog(
                    institute_id=ctx.institute_id,
                    actor_user_id=ctx.user.id,
                    action="MEMBERSHIP_INVITATION_EXPIRED",
                    entity_type="institute_invitation",
                    entity_id=str(pending_inv.id),
                    details={"invited_email": pending_inv.invited_email},
                )
            )
            db.flush()
        else:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A pending invitation already exists for this email",
            )

    try:
        provider = get_email_provider()
    except EmailDeliveryError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Email delivery provider is not configured; invitation was not created",
        )

    raw_token, token_digest = generate_secure_token()
    try:
        invitation = InstituteInvitation(
            institute_id=ctx.institute_id,
            invited_email=normalized_email,
            role=payload.role,
            token_hash=token_digest,
            status="PENDING",
            invited_by=ctx.user.id,
            expires_at=now_utc + timedelta(hours=INVITATION_EXPIRE_HOURS),
        )
        db.add(invitation)
        db.flush()

        db.add(
            AuditLog(
                institute_id=ctx.institute_id,
                actor_user_id=ctx.user.id,
                action="MEMBERSHIP_INVITED",
                entity_type="institute_invitation",
                entity_id=str(invitation.id),
                details={
                    "invited_email": normalized_email,
                    "role": invitation.role,
                    "elevated_admin_grant": invitation.role == "INSTITUTE_ADMIN",
                },
            )
        )

        accept_url = f"{FRONTEND_BASE_URL}/invitations/accept?token={raw_token}"
        provider.send(
            EmailMessage(
                to_email=normalized_email,
                subject=f"Invitation to join {ctx.institute.name} — Face Attendance SaaS",
                body_text=(
                    f"You have been invited to join {ctx.institute.name} with role {invitation.role}.\n\n"
                    f"Sign in with {normalized_email} and accept your invitation at:\n{accept_url}\n\n"
                    f"This invitation expires in {INVITATION_EXPIRE_HOURS} hours."
                ),
            )
        )
        db.commit()
        db.refresh(invitation)
    except EmailDeliveryError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Failed to deliver invitation email; invitation was not created",
        )
    except Exception:
        db.rollback()
        raise

    return _to_invitation_summary(
        invitation, message="Invitation sent successfully."
    )


@router.post("/invitations/accept", response_model=MembershipActionResponse)
def accept_invitation(
    payload: InvitationAcceptRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if user.requires_email_verification and user.email_verified_at is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Email verification required before accepting an invitation",
        )

    token_digest = hash_token(payload.token)
    invitation = (
        db.query(InstituteInvitation)
        .filter(InstituteInvitation.token_hash == token_digest)
        .with_for_update()
        .first()
    )
    if not invitation:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid invitation token",
        )

    now_utc = datetime.now(timezone.utc)
    if invitation.status != "PENDING":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Invitation is no longer pending (status: {invitation.status})",
        )

    if _as_utc(invitation.expires_at) <= now_utc:
        invitation.status = "EXPIRED"
        db.add(
            AuditLog(
                institute_id=invitation.institute_id,
                actor_user_id=user.id,
                action="MEMBERSHIP_INVITATION_EXPIRED",
                entity_type="institute_invitation",
                entity_id=str(invitation.id),
                details={"invited_email": invitation.invited_email},
            )
        )
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invitation has expired",
        )

    if not hmac.compare_digest(
        user.email.strip().lower(), invitation.invited_email.strip().lower()
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invitation was issued for a different email address",
        )

    institute = (
        db.query(Institute)
        .filter(Institute.id == invitation.institute_id)
        .first()
    )
    if not institute or institute.status != "APPROVED":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Institute is not approved",
        )

    existing_mem = (
        db.query(InstituteMembership)
        .filter(
            InstituteMembership.institute_id == invitation.institute_id,
            InstituteMembership.user_id == user.id,
        )
        .first()
    )
    if existing_mem:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="User already has a membership in this institute",
        )

    try:
        membership = InstituteMembership(
            user_id=user.id,
            institute_id=invitation.institute_id,
            role=invitation.role,
            is_active=True,
        )
        db.add(membership)
        db.flush()

        invitation.status = "ACCEPTED"
        invitation.accepted_at = now_utc

        db.add(
            AuditLog(
                institute_id=invitation.institute_id,
                actor_user_id=user.id,
                action="MEMBERSHIP_INVITATION_ACCEPTED",
                entity_type="institute_invitation",
                entity_id=str(invitation.id),
                details={
                    "membership_id": membership.id,
                    "role": membership.role,
                    "elevated_admin_grant": membership.role == "INSTITUTE_ADMIN",
                },
            )
        )
        db.commit()
        db.refresh(membership)
    except Exception:
        db.rollback()
        raise

    return MembershipActionResponse(
        id=membership.id,
        user_id=membership.user_id,
        institute_id=membership.institute_id,
        role=membership.role,
        is_active=membership.is_active,
        message="Invitation accepted successfully.",
    )


@router.post(
    "/invitations/{invitation_id}/revoke",
    response_model=InvitationSummaryResponse,
)
def revoke_invitation(
    invitation_id: int,
    ctx: TenantContext = Depends(require_roles("INSTITUTE_ADMIN")),
    db: Session = Depends(get_db),
):
    invitation = (
        db.query(InstituteInvitation)
        .filter(
            InstituteInvitation.id == invitation_id,
            InstituteInvitation.institute_id == ctx.institute_id,
        )
        .first()
    )
    if not invitation:
        raise HTTPException(status_code=404, detail="Invitation not found")

    if invitation.status != "PENDING":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Only pending invitations can be revoked (status: {invitation.status})",
        )

    now_utc = datetime.now(timezone.utc)
    try:
        invitation.status = "REVOKED"
        invitation.revoked_at = now_utc
        db.add(
            AuditLog(
                institute_id=ctx.institute_id,
                actor_user_id=ctx.user.id,
                action="MEMBERSHIP_INVITATION_REVOKED",
                entity_type="institute_invitation",
                entity_id=str(invitation.id),
                details={"invited_email": invitation.invited_email},
            )
        )
        db.commit()
        db.refresh(invitation)
    except Exception:
        db.rollback()
        raise

    return _to_invitation_summary(invitation, message="Invitation revoked.")


@router.patch("/{membership_id}", response_model=MembershipActionResponse)
def update_membership(
    membership_id: int,
    payload: MembershipUpdateRequest,
    ctx: TenantContext = Depends(require_roles("INSTITUTE_ADMIN")),
    db: Session = Depends(get_db),
):
    membership = (
        db.query(InstituteMembership)
        .filter(
            InstituteMembership.id == membership_id,
            InstituteMembership.institute_id == ctx.institute_id,
        )
        .first()
    )
    if not membership:
        raise HTTPException(status_code=404, detail="Membership not found")

    new_role = payload.role if payload.role is not None else membership.role
    new_is_active = (
        payload.is_active if payload.is_active is not None else membership.is_active
    )

    if membership.user_id == ctx.user.id and new_role != membership.role:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cannot modify your own membership role",
        )
    if membership.user_id == ctx.user.id and new_is_active and not membership.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cannot reactivate your own membership",
        )

    _ensure_not_last_active_admin(
        db=db,
        institute_id=ctx.institute_id,
        membership=membership,
        new_role=new_role,
        new_is_active=new_is_active,
    )

    old_role = membership.role
    old_active = membership.is_active
    membership.role = new_role
    membership.is_active = new_is_active

    action = (
        "MEMBERSHIP_DEACTIVATED"
        if old_active and not new_is_active
        else "MEMBERSHIP_ROLE_CHANGED"
    )

    try:
        db.add(
            AuditLog(
                institute_id=ctx.institute_id,
                actor_user_id=ctx.user.id,
                action=action,
                entity_type="institute_membership",
                entity_id=str(membership.id),
                details={
                    "target_user_id": membership.user_id,
                    "previous_role": old_role,
                    "new_role": new_role,
                    "previous_is_active": old_active,
                    "new_is_active": new_is_active,
                    "elevated_admin_grant": (
                        new_role == "INSTITUTE_ADMIN" and old_role != "INSTITUTE_ADMIN"
                    ),
                },
            )
        )
        db.commit()
        db.refresh(membership)
    except Exception:
        db.rollback()
        raise

    return MembershipActionResponse(
        id=membership.id,
        user_id=membership.user_id,
        institute_id=membership.institute_id,
        role=membership.role,
        is_active=membership.is_active,
        message="Membership updated successfully.",
    )


@router.delete("/{membership_id}", response_model=MembershipActionResponse)
def deactivate_membership(
    membership_id: int,
    ctx: TenantContext = Depends(require_roles("INSTITUTE_ADMIN")),
    db: Session = Depends(get_db),
):
    membership = (
        db.query(InstituteMembership)
        .filter(
            InstituteMembership.id == membership_id,
            InstituteMembership.institute_id == ctx.institute_id,
        )
        .first()
    )
    if not membership:
        raise HTTPException(status_code=404, detail="Membership not found")

    _ensure_not_last_active_admin(
        db=db,
        institute_id=ctx.institute_id,
        membership=membership,
        new_role=membership.role,
        new_is_active=False,
    )

    previous_active = membership.is_active
    membership.is_active = False

    try:
        db.add(
            AuditLog(
                institute_id=ctx.institute_id,
                actor_user_id=ctx.user.id,
                action="MEMBERSHIP_DEACTIVATED",
                entity_type="institute_membership",
                entity_id=str(membership.id),
                details={
                    "target_user_id": membership.user_id,
                    "previous_is_active": previous_active,
                    "new_is_active": False,
                },
            )
        )
        db.commit()
        db.refresh(membership)
    except Exception:
        db.rollback()
        raise

    return MembershipActionResponse(
        id=membership.id,
        user_id=membership.user_id,
        institute_id=membership.institute_id,
        role=membership.role,
        is_active=membership.is_active,
        message="Membership deactivated successfully.",
    )
