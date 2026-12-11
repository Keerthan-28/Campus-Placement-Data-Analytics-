import re
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from .auth_dependencies import (
    AuthenticatedSession,
    clear_session_cookie,
    get_current_session,
    require_csrf,
)
from .database import get_db_session
from .models import AuditLog, AuthSession, User
from .permissions import ROLE_PERMISSIONS
from .security import (
    AUTH_COOKIE_NAME,
    AUTH_COOKIE_PATH,
    AUTH_COOKIE_SECURE,
    SESSION_TTL_HOURS,
    burn_password_verification_time,
    csrf_token_for_session,
    hash_session_token,
    new_session_token,
    session_expiry,
    verify_password,
)


router = APIRouter(prefix="/api/auth", tags=["authentication"])
_EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_USERNAME_PATTERN = re.compile(r"^[a-z0-9._-]{3,80}$")


class LoginRequest(BaseModel):
    identifier: str = Field(min_length=1, max_length=320)
    password: str = Field(min_length=1, max_length=128)

    @model_validator(mode="before")
    @classmethod
    def accept_legacy_email_field(cls, values):
        if (
            isinstance(values, dict)
            and "identifier" not in values
            and "email" in values
        ):
            return {**values, "identifier": values["email"]}
        return values


class PublicUser(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    email: str
    username: str | None
    full_name: str
    roles: list[str]
    permissions: list[str]


class AuthenticationResponse(BaseModel):
    user: PublicUser
    csrf_token: str


def public_user(user: User) -> PublicUser:
    roles = sorted(role.name for role in user.roles)
    permissions = sorted(
        {
            permission
            for role in roles
            for permission in ROLE_PERMISSIONS.get(role, frozenset())
        }
    )
    return PublicUser(
        id=user.id,
        email=user.email,
        username=user.username,
        full_name=user.full_name,
        roles=roles,
        permissions=permissions,
    )


@router.post("/login", response_model=AuthenticationResponse)
def login(
    payload: LoginRequest,
    response: Response,
    db: Session = Depends(get_db_session),
) -> AuthenticationResponse:
    identifier = payload.identifier.strip().casefold()
    user = None
    if _EMAIL_PATTERN.fullmatch(identifier):
        user = db.scalar(
            select(User)
            .options(selectinload(User.roles))
            .where(func.lower(User.email) == identifier)
        )
    elif _USERNAME_PATTERN.fullmatch(identifier):
        user = db.scalar(
            select(User)
            .options(selectinload(User.roles))
            .where(func.lower(User.username) == identifier)
        )

    if user is None:
        burn_password_verification_time(payload.password)
    valid_password = user is not None and verify_password(
        payload.password, user.password_hash
    )
    if user is None or not valid_password or not user.is_active:
        db.add(
            AuditLog(
                action="auth.login_failed",
                entity_type="user" if user is not None else "authentication",
                entity_id=user.id if user is not None else None,
                details={"reason": "invalid_credentials"},
            )
        )
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
        )

    token = new_session_token()
    auth_session = AuthSession(
        user_id=user.id,
        token_hash=hash_session_token(token),
        expires_at=session_expiry(),
    )
    db.add(auth_session)
    db.add(
        AuditLog(
            actor_user_id=user.id,
            action="auth.login",
            entity_type="user",
            entity_id=user.id,
            details={},
        )
    )
    db.commit()
    response.set_cookie(
        key=AUTH_COOKIE_NAME,
        value=token,
        max_age=SESSION_TTL_HOURS * 60 * 60,
        path=AUTH_COOKIE_PATH,
        secure=AUTH_COOKIE_SECURE,
        httponly=True,
        samesite="strict",
    )
    return AuthenticationResponse(
        user=public_user(user),
        csrf_token=csrf_token_for_session(token),
    )


@router.get("/me", response_model=AuthenticationResponse)
def current_user(
    identity: AuthenticatedSession = Depends(get_current_session),
) -> AuthenticationResponse:
    return AuthenticationResponse(
        user=public_user(identity.user),
        csrf_token=csrf_token_for_session(identity.raw_token),
    )


@router.post("/logout")
def logout(
    response: Response,
    identity: AuthenticatedSession = Depends(require_csrf),
    db: Session = Depends(get_db_session),
) -> dict[str, str]:
    identity.session.revoked_at = func.now()
    db.add(
        AuditLog(
            actor_user_id=identity.user_id,
            action="auth.logout",
            entity_type="user",
            entity_id=identity.user_id,
            details={},
        )
    )
    db.commit()
    clear_session_cookie(response)
    return {"status": "logged_out"}
