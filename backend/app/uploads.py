import logging
from datetime import datetime
from uuid import NAMESPACE_URL, UUID, uuid5

from fastapi import APIRouter, Depends, File, HTTPException, Query, Response, UploadFile, status
from pydantic import BaseModel
from sqlalchemy import delete, inspect, select, text
from sqlalchemy.orm import Session

from .auth_dependencies import AuthenticatedSession, require_csrf, get_current_session
from .database import get_db_session
from .models import (
    AnalyticsResult,
    AuditLog,
    DashboardSnapshot,
    DataValidationIssue,
    ProcessingJob,
    Recruitment,
    UploadedFile,
    WorkflowExecution,
)
from .permissions import ROLE_PERMISSIONS, require_permission
from .placement_data_manager import PlacementDataManager
from .upload_manager import (
    DuplicateUploadError,
    InvalidUploadedFileError,
    UploadManager,
    UploadStorageError,
    UploadTooLargeError,
    UnsupportedFileTypeError,
)
from .workflow_api import WorkflowStatusResponse, workflow_status_response


router = APIRouter(prefix="/api/uploads", tags=["uploads"])
_UPLOAD_MANAGER = UploadManager()
_LOGGER = logging.getLogger(__name__)


class UploadSummary(BaseModel):
    id: UUID
    original_filename: str
    sha256: str
    size_bytes: int
    content_type: str | None
    status: str
    error_message: str | None
    uploaded_at: datetime
    updated_at: datetime
    processing_job_id: UUID | None
    processing_job_status: str | None
    attempt_count: int | None
    max_attempts: int | None
    workflow: WorkflowStatusResponse | None


class ValidationIssueResponse(BaseModel):
    id: UUID
    row_number: int | None
    column_name: str | None
    issue_code: str
    message: str
    severity: str
    details: dict
    resolved_at: datetime | None
    created_at: datetime


class UploadLimits(BaseModel):
    max_size_mb: int
    allowed_extensions: list[str]


def _can_view_all_uploads(identity: AuthenticatedSession) -> bool:
    return any(
        {"validation:correct", "datasets:delete"}.intersection(ROLE_PERMISSIONS.get(role, ()))
        for role in identity.role_names
    )


def _require_upload_visibility(
    identity: AuthenticatedSession, uploaded_file: UploadedFile
) -> None:
    if _can_view_all_uploads(identity):
        return
    if (
        "datasets:upload" not in {
            permission
            for role in identity.role_names
            for permission in ROLE_PERMISSIONS.get(role, frozenset())
        }
        or uploaded_file.owner_user_id != identity.user_id
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Upload not found",
        )


def _summary(uploaded_file: UploadedFile, db: Session) -> UploadSummary:
    job = db.scalar(
        select(ProcessingJob).where(
            ProcessingJob.uploaded_file_id == uploaded_file.id
        )
    )
    workflow = db.scalar(
        select(WorkflowExecution).where(
            WorkflowExecution.uploaded_file_id == uploaded_file.id
        )
    )
    return UploadSummary(
        id=uploaded_file.id,
        original_filename=uploaded_file.original_filename,
        sha256=uploaded_file.sha256,
        size_bytes=uploaded_file.size_bytes,
        content_type=uploaded_file.content_type,
        status=uploaded_file.status,
        error_message=uploaded_file.error_message,
        uploaded_at=uploaded_file.uploaded_at,
        updated_at=uploaded_file.updated_at,
        processing_job_id=job.id if job else None,
        processing_job_status=job.status if job else None,
        attempt_count=job.attempt_count if job else None,
        max_attempts=job.max_attempts if job else None,
        workflow=(
            workflow_status_response(workflow, uploaded_file, job)
            if workflow is not None
            else None
        ),
    )


@router.get("/limits", response_model=UploadLimits)
def upload_limits(
    _identity: AuthenticatedSession = Depends(
        require_permission("datasets:upload")
    ),
) -> UploadLimits:
    return UploadLimits(
        max_size_mb=_UPLOAD_MANAGER.max_upload_size_mb,
        allowed_extensions=[".csv", ".xlsx", ".xls"],
    )


@router.post("", response_model=UploadSummary, status_code=status.HTTP_202_ACCEPTED)
def upload_dataset(
    file: UploadFile = File(...),
    identity: AuthenticatedSession = Depends(
        require_permission("datasets:upload")
    ),
    _csrf: AuthenticatedSession = Depends(require_csrf),
    db: Session = Depends(get_db_session),
) -> UploadSummary:
    try:
        uploaded_file = _UPLOAD_MANAGER.save_upload(
            source=file.file,
            original_filename=file.filename,
            owner_user_id=identity.user_id,
            db=db,
        )
    except UploadTooLargeError as error:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail={
                "code": "file_too_large",
                "message": str(error),
                "max_size_mb": _UPLOAD_MANAGER.max_upload_size_mb,
            },
        ) from error
    except UnsupportedFileTypeError as error:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail={"code": "unsupported_file_type", "message": str(error)},
        ) from error
    except DuplicateUploadError as error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "duplicate_upload",
                "message": "This file has already been uploaded by your account",
                "upload_id": str(error.upload_id),
            },
        ) from error
    except InvalidUploadedFileError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "invalid_file_structure",
                "message": str(error),
                "upload_id": str(error.upload_id),
            },
        ) from error
    except UploadStorageError as error:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": "upload_storage_unavailable", "message": str(error)},
        ) from error
    finally:
        file.file.close()
    return _summary(uploaded_file, db)


@router.get("", response_model=list[UploadSummary])
def upload_history(
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    identity: AuthenticatedSession = Depends(get_current_session),
    db: Session = Depends(get_db_session),
) -> list[UploadSummary]:
    view_all = _can_view_all_uploads(identity)
    if not view_all and not any(
        "datasets:upload" in ROLE_PERMISSIONS.get(role, frozenset())
        for role in identity.role_names
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to view uploads",
        )

    statement = select(UploadedFile).order_by(UploadedFile.uploaded_at.desc())
    if not view_all:
        statement = statement.where(UploadedFile.owner_user_id == identity.user_id)
    uploads = db.scalars(statement.offset(offset).limit(limit)).all()
    return [_summary(upload, db) for upload in uploads]


@router.get("/{upload_id}", response_model=UploadSummary)
def upload_status(
    upload_id: UUID,
    identity: AuthenticatedSession = Depends(get_current_session),
    db: Session = Depends(get_db_session),
) -> UploadSummary:
    if not _can_view_all_uploads(identity) and not any(
        "datasets:upload" in ROLE_PERMISSIONS.get(role, frozenset())
        for role in identity.role_names
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to view uploads",
        )
    uploaded_file = db.get(UploadedFile, upload_id)
    if uploaded_file is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Upload not found",
        )
    _require_upload_visibility(identity, uploaded_file)
    return _summary(uploaded_file, db)


@router.delete("/{upload_id}", status_code=204, response_class=Response)
def delete_upload(
    upload_id: UUID,
    identity: AuthenticatedSession = Depends(require_permission("datasets:delete")),
    _csrf: AuthenticatedSession = Depends(require_csrf),
    db: Session = Depends(get_db_session),
) -> Response:
    upload = db.get(UploadedFile, upload_id)
    if upload is None:
        raise HTTPException(status_code=404, detail="Upload not found")

    # Match the worker's job-first lock order. A reviewer can hold the workflow
    # lock first, so skip locked rows and let the administrator retry.
    job = _lock_upload_child(db, ProcessingJob, upload_id)
    workflow = _lock_upload_child(db, WorkflowExecution, upload_id)
    upload = db.scalar(select(UploadedFile).where(UploadedFile.id == upload_id).with_for_update())
    if upload is None:
        raise HTTPException(status_code=404, detail="Upload not found")
    if (
        (job and job.status in {"queued", "processing"})
        or (workflow and workflow.status in {"queued", "running"})
    ):
        raise HTTPException(status_code=409, detail="Wait for this upload to finish processing before deleting it")

    storage_root = _UPLOAD_MANAGER.storage_dir.resolve()
    source = (storage_root / upload.storage_key).resolve()
    if not source.is_relative_to(storage_root / "originals"):
        raise HTTPException(status_code=503, detail="The stored file path is unavailable")
    staged = source.with_name(f".{source.name}.deleting")
    try:
        source.replace(staged)
    except FileNotFoundError:
        pass
    except OSError as error:
        raise HTTPException(status_code=503, detail="The uploaded file could not be removed") from error

    try:
        db.execute(delete(AnalyticsResult).where(AnalyticsResult.uploaded_file_id == upload_id))
        db.execute(delete(Recruitment).where(
            Recruitment.id == PlacementDataManager._upload_recruitment_id(upload_id)
        ))
        snapshot_id = uuid5(NAMESPACE_URL, f"campus-placement:dashboard-snapshot:{upload_id}")
        db.execute(delete(DashboardSnapshot).where(DashboardSnapshot.id == snapshot_id))
        if workflow:
            _delete_workflow_checkpoints(db, workflow.id)
        db.add(AuditLog(
            actor_user_id=identity.user_id,
            action="upload.deleted",
            entity_type="uploaded_file",
            entity_id=upload_id,
            details={"original_filename": upload.original_filename},
        ))
        db.execute(delete(UploadedFile).where(UploadedFile.id == upload_id))
        db.commit()
    except Exception:
        db.rollback()
        if staged.exists():
            staged.replace(source)
        raise
    try:
        staged.unlink(missing_ok=True)
    except OSError:
        _LOGGER.exception("Could not remove a staged upload after deletion", extra={"upload_id": str(upload_id)})
    return Response(status_code=204)


def _lock_upload_child(db: Session, model, upload_id: UUID):
    query = select(model).where(model.uploaded_file_id == upload_id)
    if model is ProcessingJob:
        query = query.where(ProcessingJob.job_type == "process_upload")
    row = db.scalar(query.with_for_update(skip_locked=True))
    if row is None and db.scalar(query) is not None:
        raise HTTPException(status_code=409, detail="The upload is being updated. Try again shortly")
    return row


def _delete_workflow_checkpoints(db: Session, workflow_id: UUID) -> None:
    inspector = inspect(db.connection())
    for table in ("checkpoint_writes", "checkpoint_blobs", "checkpoints"):
        if inspector.has_table(table):
            db.execute(text(f"DELETE FROM {table} WHERE thread_id = :thread_id"), {"thread_id": str(workflow_id)})


@router.get(
    "/{upload_id}/validation-issues",
    response_model=list[ValidationIssueResponse],
)
def upload_validation_issues(
    upload_id: UUID,
    identity: AuthenticatedSession = Depends(get_current_session),
    db: Session = Depends(get_db_session),
) -> list[ValidationIssueResponse]:
    permissions = {
        permission
        for role in identity.role_names
        for permission in ROLE_PERMISSIONS.get(role, ())
    }
    reviewer = "validation:correct" in permissions
    if not reviewer and "datasets:upload" not in permissions:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to view validation issues",
        )
    uploaded_file = db.get(UploadedFile, upload_id)
    if uploaded_file is None or (not reviewer and uploaded_file.owner_user_id != identity.user_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Upload not found",
        )
    issues = db.scalars(
        select(DataValidationIssue)
        .where(DataValidationIssue.uploaded_file_id == upload_id)
        .order_by(DataValidationIssue.created_at, DataValidationIssue.id)
    ).all()
    return [
        ValidationIssueResponse.model_validate(issue, from_attributes=True)
        for issue in issues
    ]
