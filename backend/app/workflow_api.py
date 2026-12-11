from datetime import datetime, timezone
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from .agent_orchestrator import AgentOrchestrator
from .auth_dependencies import AuthenticatedSession, get_current_session, require_csrf
from .database import get_db_session
from .models import (
    AuditLog,
    ProcessingJob,
    UploadedFile,
    WorkflowExecution,
)
from .permissions import ROLE_PERMISSIONS


router = APIRouter(prefix="/api/workflows", tags=["agent-workflows"])
_MAPPING_HEADER = AgentOrchestrator._safe_reviewer_student_id_header


class WorkflowStatusResponse(BaseModel):
    workflow_id: UUID
    upload_id: UUID
    upload_filename: str
    upload_status: str
    job_status: str | None
    status: str
    current_stage: str | None
    progress_percent: int
    column_mappings: dict[str, int]
    available_attributes: list[str]
    missing_attributes: list[str]
    validation_results: dict[str, Any]
    accepted_record_count: int
    rejected_record_count: int
    awaiting_clarification_record_count: int = 0
    retry_count: int
    error_details: dict[str, Any]
    stage_statuses: dict[str, str]
    stage_reasons: dict[str, str]
    analytics_results: dict[str, Any]
    approved_requirement_results: list[dict[str, Any]] = Field(default_factory=list)
    model_results: dict[str, Any]
    model_evaluation_results: dict[str, Any]
    ai_insights: dict[str, Any]
    dashboard_snapshot_id: UUID | None
    clarification_details: dict[str, Any]
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class WorkflowResumeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    column_mappings: dict[str, int] = Field(default_factory=dict, max_length=9)
    sheet_name: str | int | None = None
    header_row: int | None = Field(default=None, ge=1)
    confirm_placement_dataset: bool = False
    grading_scale: Literal["4-point", "10-point", "percentage"] | None = None
    salary_unit: Literal["INR/year", "USD/year", "EUR/year"] | None = None
    reprocess: bool = False


def _permission_names(identity: AuthenticatedSession) -> set[str]:
    return {
        permission
        for role in identity.role_names
        for permission in ROLE_PERMISSIONS.get(role, frozenset())
    }


def _is_reviewer(identity: AuthenticatedSession) -> bool:
    return "validation:correct" in _permission_names(identity)


def _require_workflow_visibility(
    identity: AuthenticatedSession, workflow: WorkflowExecution
) -> None:
    permissions = _permission_names(identity)
    if "validation:correct" in permissions:
        return
    if (
        "datasets:upload" not in permissions
        or workflow.triggered_by_user_id != identity.user_id
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Workflow not found",
        )


def workflow_status_response(
    workflow: WorkflowExecution,
    upload: UploadedFile,
    job: ProcessingJob | None,
) -> WorkflowStatusResponse:
    output = workflow.output_data or {}
    progress = int(output.get("progress_percent", 0))
    stage_statuses = dict(output.get("stage_statuses", {}))
    if workflow.status in {"completed", "completed_with_unavailable_stages"}:
        progress = 100
        if stage_statuses.get("column_mapping") == "requires_clarification":
            stage_statuses["column_mapping"] = "completed"
    return WorkflowStatusResponse(
        workflow_id=workflow.id,
        upload_id=upload.id,
        upload_filename=upload.original_filename,
        upload_status=upload.status,
        job_status=job.status if job else None,
        status=workflow.status,
        current_stage=workflow.current_stage,
        progress_percent=max(0, min(progress, 100)),
        column_mappings=workflow.column_mappings or {},
        available_attributes=workflow.available_attributes or [],
        missing_attributes=workflow.missing_attributes or [],
        validation_results=workflow.validation_results or {},
        accepted_record_count=workflow.accepted_record_count,
        rejected_record_count=(workflow.validation_results or {}).get("invalid", workflow.rejected_record_count),
        awaiting_clarification_record_count=(workflow.validation_results or {}).get("requires_clarification", 0),
        retry_count=workflow.retry_count,
        error_details=workflow.error_details or {},
        stage_statuses=stage_statuses,
        stage_reasons=output.get("stage_reasons", {}),
        analytics_results=output.get("analytics_results", {}),
        approved_requirement_results=output.get(
            "approved_requirement_results", []
        ),
        model_results=output.get("model_results", {}),
        model_evaluation_results=output.get(
            "model_evaluation_results", {}
        ),
        ai_insights=output.get("ai_insights", {}),
        dashboard_snapshot_id=(
            UUID(output["dashboard_snapshot_id"])
            if output.get("dashboard_snapshot_id")
            else None
        ),
        clarification_details=output.get("clarification_details", {}),
        created_at=workflow.created_at,
        started_at=workflow.started_at,
        finished_at=workflow.finished_at,
    )


def _load_related(
    db: Session, workflow: WorkflowExecution
) -> tuple[UploadedFile, ProcessingJob | None]:
    upload = db.get(UploadedFile, workflow.uploaded_file_id)
    if upload is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Workflow not found",
        )
    job = db.scalar(
        select(ProcessingJob).where(
            ProcessingJob.uploaded_file_id == upload.id,
            ProcessingJob.job_type == "process_upload",
        )
    )
    return upload, job


@router.get("", response_model=list[WorkflowStatusResponse])
def list_workflows(
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    workflow_status: str | None = Query(default=None, alias="status", max_length=40),
    identity: AuthenticatedSession = Depends(get_current_session),
    db: Session = Depends(get_db_session),
) -> list[WorkflowStatusResponse]:
    permissions = _permission_names(identity)
    reviewer = "validation:correct" in permissions
    if not reviewer and "datasets:upload" not in permissions:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to view workflows",
        )
    statement = (
        select(WorkflowExecution)
        .join(UploadedFile, WorkflowExecution.uploaded_file_id == UploadedFile.id)
        .order_by(WorkflowExecution.created_at.desc())
    )
    if not reviewer:
        statement = statement.where(
            WorkflowExecution.triggered_by_user_id == identity.user_id
        )
    if workflow_status:
        statement = statement.where(WorkflowExecution.status == workflow_status)
    workflows = db.scalars(statement.offset(offset).limit(limit)).all()
    result = []
    for workflow in workflows:
        upload, job = _load_related(db, workflow)
        result.append(workflow_status_response(workflow, upload, job))
    return result


@router.get("/{workflow_id}", response_model=WorkflowStatusResponse)
def get_workflow(
    workflow_id: UUID,
    identity: AuthenticatedSession = Depends(get_current_session),
    db: Session = Depends(get_db_session),
) -> WorkflowStatusResponse:
    workflow = db.get(WorkflowExecution, workflow_id)
    if workflow is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Workflow not found",
        )
    _require_workflow_visibility(identity, workflow)
    upload, job = _load_related(db, workflow)
    return workflow_status_response(workflow, upload, job)


@router.post(
    "/{workflow_id}/resume",
    response_model=WorkflowStatusResponse,
)
def resume_workflow(
    workflow_id: UUID,
    request: WorkflowResumeRequest,
    identity: AuthenticatedSession = Depends(get_current_session),
    _csrf: AuthenticatedSession = Depends(require_csrf),
    db: Session = Depends(get_db_session),
) -> WorkflowStatusResponse:
    if not _is_reviewer(identity):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only authorized reviewers can resolve workflow clarifications",
        )

    workflow = db.scalar(
        select(WorkflowExecution)
        .where(WorkflowExecution.id == workflow_id)
        .with_for_update()
    )
    if workflow is None or workflow.uploaded_file_id is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Workflow not found",
        )
    if workflow.status != "awaiting_clarification":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This workflow is not waiting for clarification",
        )
    upload = db.get(UploadedFile, workflow.uploaded_file_id)
    job = db.scalar(
        select(ProcessingJob)
        .where(
            ProcessingJob.uploaded_file_id == workflow.uploaded_file_id,
            ProcessingJob.job_type == "process_upload",
        )
        .with_for_update()
    )
    if upload is None or job is None or job.status != "waiting_review":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The workflow is not available for reviewer resumption",
        )

    output = workflow.output_data or {}
    clarification = output.get("clarification_details", {})
    inspection = output.get("inspection", {})
    columns = inspection.get("columns", [])
    valid_indices = {
        column.get("source_column_index")
        for column in columns
        if isinstance(column, dict)
    }
    if request.reprocess:
        resume_action = {"action": "reprocess"}
    elif clarification.get("type") == "dataset_units":
        questions = clarification.get("dataset_questions", {})
        selections = {
            field: value
            for field, value in (("grading_scale", request.grading_scale), ("salary_unit", request.salary_unit))
            if value is not None
        }
        if not selections or set(selections).difference(questions):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Confirm at least one pending dataset unit",
            )
        resume_action = {"action": "dataset_units_resolved", **selections}
    elif clarification.get("type") == "dataset_structure":
        if request.column_mappings:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Resolve dataset structure before submitting column mappings",
            )
        if (
            request.sheet_name is None
            and request.header_row is None
            and not request.confirm_placement_dataset
        ):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Select a worksheet or header row, or confirm the dataset type",
            )
        if (
            clarification.get("dataset_type_confirmation_required")
            and not request.confirm_placement_dataset
        ):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Confirm that this dataset contains placement records",
            )
        worksheets = inspection.get("worksheet_names", [])
        if request.sheet_name is not None and (
            isinstance(request.sheet_name, bool)
            or (
                isinstance(request.sheet_name, str)
                and request.sheet_name not in worksheets
            )
            or (
                isinstance(request.sheet_name, int)
                and not 0 <= request.sheet_name < len(worksheets)
            )
        ):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="The selected worksheet was not inspected",
            )
        candidate_rows = inspection.get("candidate_header_rows", [])
        if (
            request.header_row is not None
            and request.header_row not in candidate_rows
        ):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="The selected header row was not inspected",
            )
        resume_action = {
            "action": "dataset_options_resolved",
            "sheet_name": request.sheet_name,
            "header_row": request.header_row,
            "confirm_placement_dataset": request.confirm_placement_dataset,
        }
    else:
        if request.sheet_name is not None or request.header_row is not None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="This workflow requires column mappings, not dataset options",
            )
        if not request.column_mappings:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Provide at least one column mapping",
            )
        if set(request.column_mappings).difference(
            {"student_id", "cohort", "branch", "cgpa", "grading_scale",
             "internship_count", "skills", "placement_status", "annual_salary"}
        ):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="The mapping contains an unsupported canonical attribute",
            )
        if any(index not in valid_indices for index in request.column_mappings.values()):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="The mapping references a column that was not inspected",
            )
        mappings = {
            **(workflow.column_mappings or {}),
            **request.column_mappings,
        }
        if len(set(mappings.values())) != len(mappings):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="A source column cannot be mapped to multiple attributes",
            )
        student_index = mappings.get("student_id")
        student_header = next(
            (
                column["name"]
                for column in columns
                if column.get("source_column_index") == student_index
            ),
            "",
        )
        if not _MAPPING_HEADER(student_header):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Student identity must map to a student, roll, or registration identifier column",
            )
        if any(word in student_header.casefold() for word in ("name", "email", "phone", "mobile")):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Personal contact columns cannot be used as the student identifier",
            )
        pending = set(clarification.get("pending_fields", []))
        if pending.difference(request.column_mappings):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Resolve every pending column mapping before resuming",
            )
        resume_action = {
            "action": "mapping_resolved",
            "column_mappings": request.column_mappings,
        }

    job.status = "queued"
    job.available_at = datetime.now(timezone.utc)
    job.locked_at = None
    job.locked_by = None
    job.last_error = None
    job.payload = {**(job.payload or {}), "resume_action": resume_action}
    workflow.status = "queued"
    workflow.error_details = {}
    workflow.error_message = None
    workflow.finished_at = None
    upload.status = "queued"
    db.add(
        AuditLog(
            actor_user_id=identity.user_id,
            action="workflow.clarification_resolved",
            entity_type="workflow_execution",
            entity_id=workflow.id,
            details={"action": resume_action["action"]},
        )
    )
    db.commit()
    db.refresh(workflow)
    db.refresh(upload)
    return workflow_status_response(workflow, upload, job)
