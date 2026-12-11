from collections.abc import Callable

from fastapi import Depends, HTTPException, status

from .auth_dependencies import AuthenticatedSession, get_current_session


ADMINISTRATOR = "administrator"
PLACEMENT_STAFF = "placement_staff"
AUTHORIZED_REVIEWER = "authorized_reviewer"

ROLE_PERMISSIONS = {
    ADMINISTRATOR: frozenset({"users:manage", "permissions:manage", "audit:read", "datasets:delete"}),
    PLACEMENT_STAFF: frozenset(
        {"datasets:upload", "dashboards:read", "predictions:read", "requirements:submit", "students:read"}
    ),
    AUTHORIZED_REVIEWER: frozenset(
        {"records:review", "validation:correct", "requirements:approve", "students:read"}
    ),
}


def require_permission(permission: str) -> Callable[..., AuthenticatedSession]:
    def authorize(
        identity: AuthenticatedSession = Depends(get_current_session),
    ) -> AuthenticatedSession:
        if not any(
            permission in ROLE_PERMISSIONS.get(role, frozenset())
            for role in identity.role_names
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have permission to perform this action",
            )
        return identity

    return authorize
