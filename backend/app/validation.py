from datetime import datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload

from .auth_dependencies import AuthenticatedSession, get_current_session, require_csrf
from .database import get_db_session
from .models import ImportedPlacementRecord, UploadedFile
from .permissions import ROLE_PERMISSIONS
from .placement_data_manager import (
    PlacementDataManager,
    StudentIdentifierConflictError,
    ValidationRecordNotFoundError,
)


router = APIRouter(prefix="/api/validation", tags=["validation"])
_MANAGER: PlacementDataManager | None = None


class RecordCorrectionRequest(BaseModel):
    corrections: dict[str, Any]


class ValidationRecordResponse(BaseModel):
    id: UUID
    upload_id: UUID
    upload_filename: str
    source_sheet: str
    source_row_number: int
    student_number: str | None
    classification: str
    raw_data: dict[str, Any]
    normalized_data: dict[str, Any]
    validation_reasons: list[dict[str, Any]]
    reviewed_at: datetime | None


class ValidationQueueResponse(BaseModel):
    total: int
    records: list[ValidationRecordResponse]


def get_placement_data_manager() -> PlacementDataManager:
    global _MANAGER
    if _MANAGER is None:
        _MANAGER = PlacementDataManager()
    return _MANAGER


def _permission_names(identity: AuthenticatedSession) -> set[str]:
    return {
        permission
        for role in identity.role_names
        for permission in ROLE_PERMISSIONS.get(role, frozenset())
    }


def _record_response(
    record: ImportedPlacementRecord, upload_filename: str
) -> ValidationRecordResponse:
    return ValidationRecordResponse(
        id=record.id,
        upload_id=record.uploaded_file_id,
        upload_filename=upload_filename,
        source_sheet=record.source_sheet,
        source_row_number=record.source_row_number,
        student_number=record.student_number,
        classification=record.classification,
        raw_data=record.raw_data,
        normalized_data=record.normalized_data,
        validation_reasons=record.validation_reasons,
        reviewed_at=record.reviewed_at,
    )


@router.post(
    "/uploads/{upload_id}/process",
)
def process_upload(
    upload_id: UUID,
    identity: AuthenticatedSession = Depends(get_current_session),
    _csrf: AuthenticatedSession = Depends(require_csrf),
    db: Session = Depends(get_db_session),
) -> None:
    permissions = _permission_names(identity)
    reviewer = "validation:correct" in permissions
    if not reviewer and "datasets:upload" not in permissions:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to process uploads",
        )
    upload = db.get(UploadedFile, upload_id)
    if upload is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Upload not found")
    if not reviewer and upload.owner_user_id != identity.user_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Upload not found")

    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={
            "code": "automatic_processing",
            "message": (
                "Uploads are processed automatically by the agent worker; "
                "manual processing is disabled."
            ),
        },
    )


@router.get("/review-queue", response_model=ValidationQueueResponse)
def review_queue(
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    _identity: AuthenticatedSession = Depends(
        # Authorization is checked independently of the React navigation.
        get_current_session
    ),
    db: Session = Depends(get_db_session),
) -> ValidationQueueResponse:
    identity = _identity
    if "validation:correct" not in _permission_names(identity):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to review validation records",
        )
    filters = ImportedPlacementRecord.classification != "valid"
    total = db.scalar(
        select(func.count())
        .select_from(ImportedPlacementRecord)
        .where(filters)
    ) or 0
    records = db.scalars(
        select(ImportedPlacementRecord)
        .options(joinedload(ImportedPlacementRecord.uploaded_file))
        .where(filters)
        .order_by(
            ImportedPlacementRecord.created_at,
            ImportedPlacementRecord.source_row_number,
        )
        .offset(offset)
        .limit(limit)
    ).all()
    return ValidationQueueResponse(
        total=total,
        records=[
            _record_response(record, record.uploaded_file.original_filename)
            for record in records
        ],
    )


@router.patch(
    "/records/{record_id}",
    response_model=ValidationRecordResponse,
)
def correct_record(
    record_id: UUID,
    request: RecordCorrectionRequest,
    identity: AuthenticatedSession = Depends(get_current_session),
    _csrf: AuthenticatedSession = Depends(require_csrf),
    db: Session = Depends(get_db_session),
    manager: PlacementDataManager = Depends(get_placement_data_manager),
) -> ValidationRecordResponse:
    if "validation:correct" not in _permission_names(identity):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to correct validation records",
        )
    try:
        record = manager.resolve_record(
            record_id,
            request.corrections,
            reviewer_user_id=identity.user_id,
        )
    except ValidationRecordNotFoundError as error:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(error)) from error
    except StudentIdentifierConflictError as error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "student_identifier_conflict", "message": str(error)},
        ) from error
    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": "invalid_correction", "message": str(error)},
        ) from error

    upload = db.get(UploadedFile, record.uploaded_file_id)
    if upload is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Upload not found")
    return _record_response(record, upload.original_filename)
