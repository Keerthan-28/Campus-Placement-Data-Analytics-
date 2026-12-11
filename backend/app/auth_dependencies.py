from dataclasses import dataclass
from uuid import UUID

from fastapi import Depends, HTTPException, Request, Response, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from .database import get_db_session
from .models import AuthSession, User
from .security import (
    AUTH_COOKIE_NAME,
    AUTH_COOKIE_PATH,
    AUTH_COOKIE_SECURE,
    csrf_token_matches,
    hash_session_token,
)


@dataclass(frozen=True)
class AuthenticatedSession:
    user: User
    session: AuthSession
    raw_token: str
    role_names: frozenset[str]

    @property
    def user_id(self) -> UUID:
        return self.user.id


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(
        key=AUTH_COOKIE_NAME,
        path=AUTH_COOKIE_PATH,
        secure=AUTH_COOKIE_SECURE,
        httponly=True,
        samesite="strict",
    )


def get_current_session(
    request: Request,
    response: Response,
    db: Session = Depends(get_db_session),
) -> AuthenticatedSession:
    raw_token = request.cookies.get(AUTH_COOKIE_NAME)
    if not raw_token or len(raw_token) > 128:
        clear_session_cookie(response)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication is required",
        )

    auth_session = db.scalar(
        select(AuthSession).where(
            AuthSession.token_hash == hash_session_token(raw_token),
            AuthSession.revoked_at.is_(None),
            AuthSession.expires_at > func.now(),
        )
    )
    user = None
    if auth_session is not None:
        user = db.scalar(
            select(User)
            .options(selectinload(User.roles))
            .where(User.id == auth_session.user_id, User.is_active.is_(True))
        )

    if auth_session is None or user is None:
        clear_session_cookie(response)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication is required",
        )

    return AuthenticatedSession(
        user=user,
        session=auth_session,
        raw_token=raw_token,
        role_names=frozenset(role.name for role in user.roles),
    )


def require_csrf(
    request: Request,
    identity: AuthenticatedSession = Depends(get_current_session),
) -> AuthenticatedSession:
    if not csrf_token_matches(identity.raw_token, request.headers.get("X-CSRF-Token")):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="A valid CSRF token is required",
        )
    return identity
