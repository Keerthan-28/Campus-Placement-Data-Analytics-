from datetime import datetime, timezone
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .analytics import PlacementAnalyticsService
from .auth_dependencies import AuthenticatedSession, get_current_session, require_csrf
from .database import get_db_session
from .llm_service import (
    LLMInvalidResponseError,
    LLMUnavailableError,
    OllamaLLMService,
    RequirementUnderstanding,
    get_llm_service,
)
from .models import (
    ApprovedAnalyticalRequirement,
    AuditLog,
)
from .permissions import ROLE_PERMISSIONS
from .requirement_manager import ANALYSIS_TO_TOOL, RequirementManager


router = APIRouter(prefix="/api/requirements", tags=["analytical-requirements"])


def get_placement_analytics_service() -> PlacementAnalyticsService:
    return PlacementAnalyticsService()


class RequirementSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    title: str = Field(min_length=1, max_length=200)
    request_text: str = Field(min_length=1, max_length=3000)

    @field_validator("title", "request_text")
    @classmethod
    def reject_blank_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Text cannot be blank")
        return value.strip()


class RequirementDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    decision: Literal["approve", "reject"]


class RequirementResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    title: str
    version: int
    request_text: str
    specification: dict[str, Any]
    status: str
    created_by_user_id: UUID | None
    approved_by_user_id: UUID | None
    approved_at: datetime | None
    created_at: datetime
    updated_at: datetime


def _allows(identity: AuthenticatedSession, permission: str) -> bool:
    return any(
        permission in ROLE_PERMISSIONS.get(role, frozenset())
        for role in identity.role_names
    )


def _require_requirement_access(identity: AuthenticatedSession) -> None:
    if not (
        _allows(identity, "requirements:submit")
        or _allows(identity, "requirements:approve")
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to access analytical requirements",
        )


def _require_reviewer(identity: AuthenticatedSession) -> None:
    if not _allows(identity, "requirements:approve"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only authorized reviewers can approve analytical requirements",
        )


def _require_staff(identity: AuthenticatedSession) -> None:
    if not _allows(identity, "requirements:submit"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only placement staff can submit or execute analytical requirements",
        )


@router.get("", response_model=list[RequirementResponse])
def list_requirements(
    identity: AuthenticatedSession = Depends(get_current_session),
    db: Session = Depends(get_db_session),
) -> list[RequirementResponse]:
    _require_requirement_access(identity)
    statement = select(ApprovedAnalyticalRequirement).order_by(
        ApprovedAnalyticalRequirement.created_at.desc(),
        ApprovedAnalyticalRequirement.version.desc(),
    )
    if not _allows(identity, "requirements:approve"):
        statement = statement.where(
            or_(
                ApprovedAnalyticalRequirement.status == "approved",
                ApprovedAnalyticalRequirement.created_by_user_id
                == identity.user_id,
            )
        )
    return [
        RequirementResponse.model_validate(row)
        for row in db.scalars(statement).all()
    ]


@router.post("", response_model=RequirementResponse, status_code=201)
def submit_requirement(
    request: RequirementSubmission,
    identity: AuthenticatedSession = Depends(get_current_session),
    _csrf: AuthenticatedSession = Depends(require_csrf),
    db: Session = Depends(get_db_session),
    llm: OllamaLLMService = Depends(get_llm_service),
) -> RequirementResponse:
    _require_staff(identity)
    try:
        understanding = llm.understand_requirement(request.request_text)
    except LLMUnavailableError as error:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The local language model is unavailable",
        ) from error
    except LLMInvalidResponseError as error:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="The local language model returned an invalid requirement",
        ) from error
    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(error),
        ) from error

    current_version = db.scalar(
        select(func.max(ApprovedAnalyticalRequirement.version)).where(
            ApprovedAnalyticalRequirement.title == request.title
        )
    )
    requirement = ApprovedAnalyticalRequirement(
        title=request.title,
        version=(current_version or 0) + 1,
        request_text=request.request_text,
        specification=understanding.model_dump(mode="json"),
        status="pending",
        created_by_user_id=identity.user_id,
    )
    db.add(requirement)
    try:
        db.flush()
        db.add(
            AuditLog(
                actor_user_id=identity.user_id,
                action="analytical_requirement.submitted",
                entity_type="analytical_requirement",
                entity_id=requirement.id,
                details={
                    "title": requirement.title,
                    "version": requirement.version,
                    "supported": understanding.supported,
                    "needs_clarification": understanding.needs_clarification,
                },
            )
        )
        db.commit()
    except IntegrityError as error:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A requirement version was submitted concurrently; retry the submission",
        ) from error
    db.refresh(requirement)
    return RequirementResponse.model_validate(requirement)


@router.post("/{requirement_id}/decision", response_model=RequirementResponse)
def decide_requirement(
    requirement_id: UUID,
    request: RequirementDecision,
    identity: AuthenticatedSession = Depends(get_current_session),
    _csrf: AuthenticatedSession = Depends(require_csrf),
    db: Session = Depends(get_db_session),
) -> RequirementResponse:
    _require_reviewer(identity)
    requirement = db.scalar(
        select(ApprovedAnalyticalRequirement)
        .where(ApprovedAnalyticalRequirement.id == requirement_id)
        .with_for_update()
    )
    if requirement is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Analytical requirement not found",
        )
    if requirement.status != "pending":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only pending requirements can be reviewed",
        )
    if request.decision == "approve":
        try:
            specification = RequirementUnderstanding.model_validate(
                requirement.specification
            )
        except ValueError as error:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The saved requirement configuration is invalid",
            ) from error
        if not specification.supported or specification.needs_clarification:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Unsupported or unclear requirements cannot be approved",
            )
        requirement.status = "approved"
        requirement.approved_by_user_id = identity.user_id
        requirement.approved_at = datetime.now(timezone.utc)
    else:
        requirement.status = "rejected"
        requirement.approved_by_user_id = None
        requirement.approved_at = None
    db.add(
        AuditLog(
            actor_user_id=identity.user_id,
            action=f"analytical_requirement.{requirement.status}",
            entity_type="analytical_requirement",
            entity_id=requirement.id,
            details={"title": requirement.title, "version": requirement.version},
        )
    )
    db.commit()
    db.refresh(requirement)
    return RequirementResponse.model_validate(requirement)


@router.post("/{requirement_id}/execute")
def execute_requirement(
    requirement_id: UUID,
    identity: AuthenticatedSession = Depends(get_current_session),
    _csrf: AuthenticatedSession = Depends(require_csrf),
    db: Session = Depends(get_db_session),
    analytics: PlacementAnalyticsService = Depends(
        get_placement_analytics_service
    ),
) -> dict[str, Any]:
    _require_staff(identity)
    requirement = db.get(ApprovedAnalyticalRequirement, requirement_id)
    if requirement is None or requirement.status != "approved":
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Approved analytical requirement not found",
        )
    try:
        specification = RequirementUnderstanding.model_validate(
            requirement.specification
        )
    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The saved requirement configuration is invalid",
        ) from error
    if not specification.supported or specification.needs_clarification:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The approved configuration is not executable",
        )
    if specification.analysis_type not in ANALYSIS_TO_TOOL:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="The selected analysis is not supported",
        )
    manager = RequirementManager(analytics_service=analytics)
    try:
        execution = manager.execute_requirement(
            requirement,
            actor_user_id=identity.user_id,
            persist_result=True,
        )
    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="The approved analysis configuration is unsupported",
        ) from error
    result = execution["tool_output"]
    db.add(
        AuditLog(
            actor_user_id=identity.user_id,
            action="analytical_requirement.executed",
            entity_type="analytical_requirement",
            entity_id=requirement.id,
            details={"title": requirement.title, "version": requirement.version},
        )
    )
    db.commit()
    return {
        "requirement_id": str(requirement.id),
        "title": requirement.title,
        "version": requirement.version,
        "result": result,
    }
