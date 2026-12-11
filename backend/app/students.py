from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .auth_dependencies import AuthenticatedSession
from .database import get_db_session
from .models import AuditLog, Student
from .permissions import require_permission


router = APIRouter(prefix="/api/students", tags=["students"])


class StudentResponse(BaseModel):
    id: UUID
    student_number: str | None
    email: str | None
    full_name: str | None
    phone: str | None
    department: str | None
    program: str | None
    graduation_year: int | None
    created_at: datetime
    updated_at: datetime


@router.get("/{student_id}", response_model=StudentResponse)
def get_student(
    student_id: UUID,
    identity: AuthenticatedSession = Depends(require_permission("students:read")),
    db: Session = Depends(get_db_session),
) -> Student:
    return _record_view(db.get(Student, student_id), identity, db)


@router.get("", response_model=StudentResponse)
def lookup_student(
    identifier: str = Query(min_length=1, max_length=80),
    identity: AuthenticatedSession = Depends(require_permission("students:read")),
    db: Session = Depends(get_db_session),
) -> Student:
    identifier = identifier.strip()
    if not identifier:
        raise HTTPException(status_code=400, detail="Enter a student number or record UUID")
    student = find_student_by_number(db, identifier)
    if student is None:
        try:
            student_id = UUID(identifier)
        except ValueError:
            pass
        else:
            student = db.get(Student, student_id)
    return _record_view(student, identity, db)


def find_student_by_number(db: Session, student_number: str) -> Student | None:
    return db.scalar(
        select(Student).where(func.lower(Student.student_number) == func.lower(student_number))
    )


def _record_view(
    student: Student | None, identity: AuthenticatedSession, db: Session
) -> Student:
    if student is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Student not found",
        )
    db.add(
        AuditLog(
            actor_user_id=identity.user_id,
            action="student.record_viewed",
            entity_type="student",
            entity_id=student.id,
            details={},
        )
    )
    db.commit()
    return student
