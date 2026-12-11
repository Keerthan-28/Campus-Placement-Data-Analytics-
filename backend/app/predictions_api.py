import hashlib
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Body, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .auth_dependencies import AuthenticatedSession, require_csrf
from .database import get_db_session
from .model_service import (
    ModelArtifactError,
    ModelUnavailableError,
    PlacementModelService,
)
from .models import (
    AuditLog,
    ImportedPlacementRecord,
    PlacementPrediction,
    UploadedFile,
)
from .permissions import require_permission
from .students import find_student_by_number


router = APIRouter(prefix="/api/predictions", tags=["predictions"])


class StudentPredictionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    salary_unit: Literal["INR/year", "USD/year", "EUR/year"] | None = None


class StudentPredictionResponse(BaseModel):
    placement_prediction_id: UUID
    model_version_id: UUID
    predicted_placement: bool
    placement_probability: float
    probabilities: dict[str, float]
    salary_prediction_id: UUID | None = None
    salary_model_version_id: UUID | None = None
    estimated_annual_salary: float | None = None
    salary_unit: str | None = None
    salary_prediction_reason: str | None = None


@router.get("/summary")
def prediction_summary(
    _identity: AuthenticatedSession = Depends(
        require_permission("predictions:read")
    ),
    db: Session = Depends(get_db_session),
) -> dict[str, Any]:
    grouped = db.execute(
        select(
            PlacementPrediction.predicted_placement,
            func.count().label("prediction_count"),
        )
        .where(PlacementPrediction.predicted_placement.is_not(None))
        .group_by(PlacementPrediction.predicted_placement)
    ).all()
    counts = {bool(placed): int(count) for placed, count in grouped}
    total = sum(counts.values())
    mean_probability = db.scalar(
        select(func.avg(PlacementPrediction.placement_probability)).where(
            PlacementPrediction.placement_probability.is_not(None)
        )
    )
    return {
        "prediction_count": total,
        "predicted_placed_count": counts.get(True, 0),
        "predicted_not_placed_count": counts.get(False, 0),
        "mean_placement_probability": (
            round(float(mean_probability), 4)
            if mean_probability is not None
            else None
        ),
    }


def get_model_service() -> PlacementModelService:
    return PlacementModelService()


@router.get("/models")
def list_models(
    _identity: AuthenticatedSession = Depends(
        require_permission("predictions:read")
    ),
    service: PlacementModelService = Depends(get_model_service),
) -> list[dict[str, Any]]:
    return service.list_models()


@router.post(
    "/students/{student_id:path}",
    response_model=StudentPredictionResponse,
)
def predict_student(
    student_id: str,
    request: StudentPredictionRequest = Body(default=StudentPredictionRequest()),
    identity: AuthenticatedSession = Depends(require_csrf),
    _permission: AuthenticatedSession = Depends(
        require_permission("predictions:read")
    ),
    db: Session = Depends(get_db_session),
    service: PlacementModelService = Depends(get_model_service),
) -> StudentPredictionResponse:
    identifier = student_id.strip()
    if not 1 <= len(identifier) <= 80:
        raise HTTPException(status_code=400, detail="Enter a student number or record UUID")
    try:
        resolved_id = UUID(identifier)
    except ValueError:
        student = find_student_by_number(db, identifier)
        if student is None:
            raise HTTPException(status_code=404, detail="Student placement record not found")
        resolved_id = student.id

    record = db.scalar(
        select(ImportedPlacementRecord)
        .join(
            UploadedFile,
            UploadedFile.id == ImportedPlacementRecord.uploaded_file_id,
        )
        .where(
            ImportedPlacementRecord.student_id == resolved_id,
            ImportedPlacementRecord.classification == "valid",
        )
        .order_by(
            UploadedFile.uploaded_at.desc(),
            ImportedPlacementRecord.updated_at.desc(),
        )
        .limit(1)
    )
    if record is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Student placement record not found",
        )

    data = record.normalized_data or {}
    grading_scale = data.get("grading_scale")
    if not isinstance(grading_scale, str) or grading_scale not in {
        "4-point",
        "10-point",
        "percentage",
    }:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="A confirmed grading scale is required for prediction",
        )
    raw_cols = PlacementModelService._raw_column_map(record.raw_data)
    features = {
        **raw_cols,
        "cgpa": data.get("cgpa"),
        "internship_count": data.get("internship_count"),
        "skills": PlacementModelService._skills(data.get("skills")),
        "branch": data.get("branch"),
    }

    try:
        placement = service.predict_placement(features, grading_scale)
    except ModelUnavailableError as error:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(error),
        ) from error
    except ModelArtifactError as error:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The trained placement model is unavailable",
        ) from error

    salary_unit = request.salary_unit
    salary = None
    salary_reason = None
    if isinstance(salary_unit, str) and salary_unit in {
        "INR/year",
        "USD/year",
        "EUR/year",
    }:
        try:
            salary = service.predict_salary(
                features, grading_scale, salary_unit
            )
        except ModelUnavailableError:
            salary = None
            salary_reason = (
                "No trained salary model is available for this grading scale "
                "and salary unit."
            )
        except ModelArtifactError as error:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="The trained salary model is unavailable",
            ) from error

    placement_prediction_id = _persist_prediction(
        db,
        student_id=resolved_id,
        model_version_id=UUID(placement["model_version_id"]),
        idempotency_key=_prediction_key(
            "placement",
            resolved_id,
            placement["model_version_id"],
            record.id,
            record.updated_at.isoformat(),
        ),
        predicted_placement=placement["predicted_placement"],
        placement_probability=placement["placement_probability"],
        estimated_annual_salary=None,
    )
    salary_prediction_id = None
    salary_model_version_id = None
    estimated_salary = None
    if salary is not None:
        salary_model_version_id = UUID(salary["model_version_id"])
        salary_prediction_id = _persist_prediction(
            db,
            student_id=resolved_id,
            model_version_id=salary_model_version_id,
            idempotency_key=_prediction_key(
                "salary",
                resolved_id,
                salary["model_version_id"],
                record.id,
                record.updated_at.isoformat(),
            ),
            predicted_placement=None,
            placement_probability=None,
            estimated_annual_salary=Decimal(
                str(salary["estimated_annual_salary"])
            ),
        )
        estimated_salary = salary["estimated_annual_salary"]
    elif not isinstance(salary_unit, str) or salary_unit not in {
        "INR/year",
        "USD/year",
        "EUR/year",
    }:
        salary_reason = (
            "A confirmed salary unit is required for a salary estimate."
        )

    db.add(
        AuditLog(
            actor_user_id=identity.user_id,
            action="student.placement_prediction_created",
            entity_type="student",
            entity_id=resolved_id,
            details={
                "placement_model_version_id": placement["model_version_id"],
                "salary_model_version_id": (
                    salary["model_version_id"] if salary else None
                ),
            },
        )
    )
    db.commit()
    return StudentPredictionResponse(
        placement_prediction_id=placement_prediction_id,
        model_version_id=UUID(placement["model_version_id"]),
        predicted_placement=placement["predicted_placement"],
        placement_probability=placement["placement_probability"],
        probabilities=placement["probabilities"],
        salary_prediction_id=salary_prediction_id,
        salary_model_version_id=salary_model_version_id,
        estimated_annual_salary=estimated_salary,
        salary_unit=salary["salary_unit"] if salary else None,
        salary_prediction_reason=salary_reason,
    )


def _persist_prediction(
    db: Session,
    *,
    student_id: UUID,
    model_version_id: UUID,
    idempotency_key: str,
    predicted_placement: bool | None,
    placement_probability: float | None,
    estimated_annual_salary: Decimal | None,
) -> UUID:
    prediction = db.scalar(
        select(PlacementPrediction).where(
            PlacementPrediction.idempotency_key == idempotency_key
        )
    )
    if prediction is None:
        prediction = PlacementPrediction(
            student_id=student_id,
            model_version_id=model_version_id,
            idempotency_key=idempotency_key,
            predicted_placement=predicted_placement,
            placement_probability=placement_probability,
            estimated_annual_salary=estimated_annual_salary,
        )
        db.add(prediction)
        db.flush()
    return prediction.id


def _prediction_key(
    task: str,
    student_id: UUID,
    model_version_id: str,
    source_record_id: UUID,
    source_revision: str,
) -> str:
    value = (
        f"{task}:{student_id}:{source_record_id}:{source_revision}:"
        f"{model_version_id}"
    )
    return hashlib.sha256(value.encode("utf-8")).hexdigest()
