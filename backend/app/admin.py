import re
from datetime import datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from .auth import PublicUser, public_user
from .auth_dependencies import AuthenticatedSession, require_csrf
from .database import get_db_session
from .models import AuditLog, AuthSession, Role, User
from .permissions import ADMINISTRATOR, ROLE_PERMISSIONS, require_permission
from .security import hash_password


router = APIRouter(prefix="/api/admin", tags=["administration"])
RoleName = Literal["administrator", "placement_staff", "authorized_reviewer"]
_EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_USERNAME_PATTERN = re.compile(r"^[a-z0-9._-]{3,80}$")


class UserCreate(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    username: str | None = Field(default=None, min_length=3, max_length=80)
    full_name: str = Field(min_length=1, max_length=200)
    password: str = Field(min_length=12, max_length=128)
    roles: list[RoleName] = Field(min_length=1)


class UserUpdate(BaseModel):
    roles: list[RoleName] | None = Field(default=None, min_length=1)
    is_active: bool | None = None


class UserSummary(BaseModel):
    id: UUID
    email: str
    username: str | None
    full_name: str
    is_active: bool
    roles: list[str]
    created_at: datetime


class RoleSummary(BaseModel):
    name: str
    description: str | None
    permissions: list[str]


class AuditSummary(BaseModel):
    id: UUID
    actor_user_id: UUID | None
    action: str
    entity_type: str
    entity_id: UUID | None
    details: dict
    created_at: datetime


def _user_summary(user: User) -> UserSummary:
    return UserSummary(
        id=user.id,
        email=user.email,
        username=user.username,
        full_name=user.full_name,
        is_active=user.is_active,
        roles=sorted(role.name for role in user.roles),
        created_at=user.created_at,
    )


def _requested_roles(db: Session, names: list[str]) -> list[Role]:
    unique_names = set(names)
    roles = list(db.scalars(select(Role).where(Role.name.in_(unique_names))))
    if len(roles) != len(unique_names):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="One or more requested roles are not available",
        )
    return roles


def _active_administrators(db: Session) -> list[User]:
    return list(
        db.scalars(
            select(User)
            .join(User.roles)
            .where(User.is_active.is_(True), Role.name == ADMINISTRATOR)
            .with_for_update()
        ).unique()
    )


@router.get("/roles", response_model=list[RoleSummary])
def list_roles(
    _identity: AuthenticatedSession = Depends(require_permission("permissions:manage")),
    db: Session = Depends(get_db_session),
) -> list[RoleSummary]:
    roles = db.scalars(select(Role).order_by(Role.name)).all()
    return [
        RoleSummary(
            name=role.name,
            description=role.description,
            permissions=sorted(ROLE_PERMISSIONS.get(role.name, frozenset())),
        )
        for role in roles
    ]


@router.get("/users", response_model=list[UserSummary])
def list_users(
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    _identity: AuthenticatedSession = Depends(require_permission("users:manage")),
    db: Session = Depends(get_db_session),
) -> list[UserSummary]:
    users = db.scalars(
        select(User)
        .options(selectinload(User.roles))
        .order_by(User.email)
        .offset(offset)
        .limit(limit)
    ).all()
    return [_user_summary(user) for user in users]


@router.post("/users", response_model=PublicUser, status_code=status.HTTP_201_CREATED)
def create_user(
    payload: UserCreate,
    identity: AuthenticatedSession = Depends(require_permission("users:manage")),
    _csrf: AuthenticatedSession = Depends(require_csrf),
    db: Session = Depends(get_db_session),
) -> PublicUser:
    email = payload.email.strip().casefold()
    username = payload.username.strip().casefold() if payload.username else None
    full_name = payload.full_name.strip()
    if (
        not _EMAIL_PATTERN.fullmatch(email)
        or not full_name
        or (username is not None and not _USERNAME_PATTERN.fullmatch(username))
    ):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="A valid email, username, and non-empty name are required",
        )

    user = User(
        email=email,
        username=username,
        full_name=full_name,
        password_hash=hash_password(payload.password),
        roles=_requested_roles(db, payload.roles),
    )
    db.add(user)
    try:
        db.flush()
        db.add(
            AuditLog(
                actor_user_id=identity.user_id,
                action="admin.user_created",
                entity_type="user",
                entity_id=user.id,
                details={"roles": sorted({role.name for role in user.roles})},
            )
        )
        db.commit()
        db.refresh(user)
    except IntegrityError as error:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A user with this email address or username already exists",
        ) from error
    return public_user(user)


@router.patch("/users/{user_id}", response_model=PublicUser)
def update_user(
    user_id: UUID,
    payload: UserUpdate,
    identity: AuthenticatedSession = Depends(require_permission("users:manage")),
    _csrf: AuthenticatedSession = Depends(require_csrf),
    db: Session = Depends(get_db_session),
) -> PublicUser:
    if not payload.model_fields_set or (
        "roles" in payload.model_fields_set and payload.roles is None
    ) or ("is_active" in payload.model_fields_set and payload.is_active is None):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Provide at least one valid user field to update",
        )

    user = db.scalar(
        select(User)
        .options(selectinload(User.roles))
        .where(User.id == user_id)
        .with_for_update()
    )
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    new_roles = (
        _requested_roles(db, payload.roles)
        if "roles" in payload.model_fields_set and payload.roles is not None
        else user.roles
    )
    roles_changed = {role.id for role in user.roles} != {role.id for role in new_roles}
    active_changed = payload.is_active is not None and payload.is_active != user.is_active
    new_is_active = payload.is_active if payload.is_active is not None else user.is_active
    removes_admin_access = (
        user.is_active
        and any(role.name == ADMINISTRATOR for role in user.roles)
        and (
            not new_is_active
            or not any(role.name == ADMINISTRATOR for role in new_roles)
        )
    )
    if removes_admin_access and len(_active_administrators(db)) <= 1:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The last active administrator cannot be disabled or demoted",
        )

    user.roles = new_roles
    user.is_active = new_is_active
    if not user.is_active:
        db.execute(
            update(AuthSession)
            .where(AuthSession.user_id == user.id, AuthSession.revoked_at.is_(None))
            .values(revoked_at=func.now())
        )
    db.add(
        AuditLog(
            actor_user_id=identity.user_id,
            action=(
                "admin.user_deactivated"
                if active_changed and not new_is_active
                else "admin.user_activated"
                if active_changed
                else "admin.user_roles_updated"
                if roles_changed
                else "admin.user_updated"
            ),
            entity_type="user",
            entity_id=user.id,
            details={
                "roles": sorted(role.name for role in new_roles),
                "is_active": new_is_active,
            },
        )
    )
    db.commit()
    db.refresh(user)
    return public_user(user)


@router.get("/audit", response_model=list[AuditSummary])
def list_audit_logs(
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    _identity: AuthenticatedSession = Depends(require_permission("audit:read")),
    db: Session = Depends(get_db_session),
) -> list[AuditSummary]:
    entries = db.scalars(
        select(AuditLog)
        .order_by(AuditLog.created_at.desc(), AuditLog.id)
        .offset(offset)
        .limit(limit)
    ).all()
    return [AuditSummary.model_validate(entry, from_attributes=True) for entry in entries]
