from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from .analytics import PlacementAnalyticsService
from .auth_dependencies import AuthenticatedSession, require_csrf
from .database import get_db_session
from .insights import deterministic_insight_fallback
from .llm_service import (
    ApprovedToolSelection,
    LLMInvalidResponseError,
    LLMUnavailableError,
    OllamaLLMService,
    get_llm_service,
)
from .models import DashboardSnapshot, UploadedFile
from .permissions import require_permission
from .requirement_manager import ANALYSIS_TO_TOOL


router = APIRouter(prefix="/api/analytics", tags=["analytics"])


class AnalyticsQueryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    request_text: str = Field(min_length=1, max_length=3000)
    uploaded_file_id: UUID | None = None

    @field_validator("request_text")
    @classmethod
    def reject_blank_request(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("The analytical request cannot be blank")
        return value


class AnalyticsQueryResponse(BaseModel):
    selection: ApprovedToolSelection
    result: dict[str, Any]


def get_analytics_service() -> PlacementAnalyticsService:
    return PlacementAnalyticsService()


def _require_upload_ownership(
    db: Session,
    uploaded_file_id: UUID,
    identity: AuthenticatedSession,
) -> None:
    upload_id = db.scalar(
        select(UploadedFile.id).where(
            UploadedFile.id == uploaded_file_id,
            UploadedFile.owner_user_id == identity.user_id,
        )
    )
    if upload_id is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Dataset not found",
        )


@router.get("/summary")
def analytics_summary(
    uploaded_file_id: UUID | None = None,
    branch: str | None = Query(default=None, max_length=120),
    cohort: str | None = Query(default=None, max_length=120),
    placement_status: str | None = Query(default=None, max_length=40),
    grading_scale: str | None = Query(default=None, max_length=80),
    identity: AuthenticatedSession = Depends(
        require_permission("dashboards:read")
    ),
    db: Session = Depends(get_db_session),
    service: PlacementAnalyticsService = Depends(get_analytics_service),
) -> dict[str, Any]:
    if uploaded_file_id is not None:
        _require_upload_ownership(db, uploaded_file_id, identity)
    return service.summarize(
        uploaded_file_id,
        filters={
            "branch": branch,
            "cohort": cohort,
            "placement_status": placement_status,
            "grading_scale": grading_scale,
        },
    )


@router.get("/insights")
def latest_dashboard_insights(
    _identity: AuthenticatedSession = Depends(
        require_permission("dashboards:read")
    ),
    db: Session = Depends(get_db_session),
) -> dict[str, Any]:
    snapshot = db.scalar(
        select(DashboardSnapshot)
        .order_by(DashboardSnapshot.created_at.desc())
        .limit(1)
    )
    if snapshot is None:
        return {
            "insights": None,
            "approved_requirement_results": [],
            "created_at": None,
        }
    snapshot_data = snapshot.snapshot_data or {}
    insights = snapshot_data.get("ai_insights", {})
    requirement_results = snapshot_data.get("approved_requirement_results", [])
    if not isinstance(requirement_results, list):
        requirement_results = []
    if not isinstance(insights, dict):
        return {
            "insights": None,
            "approved_requirement_results": requirement_results,
            "created_at": snapshot.created_at,
        }
    if insights.get("verification") != "fact_selection_v1":
        insights = deterministic_insight_fallback(snapshot_data.get("analytics_results", {}), {})
    return {
        "insights": {
            "explanation": insights.get("explanation"),
            "caveats": insights.get("caveats", []),
            "source": insights.get("source"),
        },
        "approved_requirement_results": requirement_results,
        "created_at": snapshot.created_at,
    }


@router.post("/query", response_model=AnalyticsQueryResponse)
def query_analytics(
    request: AnalyticsQueryRequest,
    identity: AuthenticatedSession = Depends(
        require_permission("dashboards:read")
    ),
    _csrf: AuthenticatedSession = Depends(require_csrf),
    db: Session = Depends(get_db_session),
    service: PlacementAnalyticsService = Depends(get_analytics_service),
    llm: OllamaLLMService = Depends(get_llm_service),
) -> AnalyticsQueryResponse:
    if request.uploaded_file_id is not None:
        _require_upload_ownership(db, request.uploaded_file_id, identity)
    try:
        specification = llm.understand_requirement(request.request_text)
    except LLMUnavailableError as error:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The local language model is unavailable",
        ) from error
    except LLMInvalidResponseError as error:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="The local language model returned an invalid tool selection",
        ) from error

    if not specification.supported or specification.needs_clarification:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=" ".join(specification.clarification_questions) or "The analytical request is not supported",
        )
    selection = ApprovedToolSelection(
        tool_name=ANALYSIS_TO_TOOL[specification.analysis_type],
        group_by=specification.group_by,
        reason=specification.interpretation[:400],
    )
    try:
        result = service.execute_tool(
            selection.tool_name,
            group_by=selection.group_by,
            uploaded_file_id=request.uploaded_file_id,
            filters=[item.model_dump() for item in specification.filters],
        )
    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="The selected analysis is not supported",
        ) from error
    return AnalyticsQueryResponse(selection=selection, result=result)
