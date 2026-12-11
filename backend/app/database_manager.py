from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from typing import Any, Iterator
from uuid import UUID

from sqlalchemy import Engine, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from .database import get_engine
from .models import Student


class StudentNotFoundError(LookupError):
    pass


class StudentIdentityError(ValueError):
    pass


class StudentIdentityConflictError(StudentIdentityError):
    pass


_STUDENT_FIELDS = {
    "student_number",
    "email",
    "full_name",
    "phone",
    "department",
    "program",
    "graduation_year",
}


class DatabaseManager:
    def __init__(self, engine: Engine | None = None):
        self.engine = engine or get_engine()
        self.session_factory = sessionmaker(bind=self.engine, expire_on_commit=False)

    @contextmanager
    def transaction(self) -> Iterator[Session]:
        with self.session_factory.begin() as session:
            yield session

    def upsert_student(self, values: Mapping[str, Any]) -> Student:
        return self.upsert_students([values])[0]

    def upsert_students(self, records: Sequence[Mapping[str, Any]]) -> list[Student]:
        normalized = [self._normalize_student_values(record) for record in records]
        if not normalized:
            return []

        for attempt in range(2):
            try:
                with self.transaction() as session:
                    students = []
                    for values in normalized:
                        student = self._find_student(session, values)
                        if student is None:
                            if not values.get("full_name"):
                                raise StudentIdentityError("full_name is required for a new student")
                            student = Student(**values)
                            session.add(student)
                        else:
                            self._apply_values(student, values)
                        session.flush()
                        session.refresh(student)
                        students.append(student)
                return students
            except IntegrityError as error:
                if attempt:
                    raise StudentIdentityConflictError(
                        "A student number or email is already assigned to another student"
                    ) from error
        raise RuntimeError("Student upsert retry ended unexpectedly")

    def update_student(self, student_id: UUID, updates: Mapping[str, Any]) -> Student:
        values = self._normalize_student_values(updates, require_identity=False)
        if not values:
            raise StudentIdentityError("At least one student field must be provided")

        try:
            with self.transaction() as session:
                student = session.scalar(select(Student).where(Student.id == student_id).with_for_update())
                if student is None:
                    raise StudentNotFoundError(f"Student {student_id} does not exist")

                conflicting_student = self._find_student(session, values)
                if conflicting_student is not None and conflicting_student.id != student.id:
                    raise StudentIdentityConflictError(
                        "The student number or email belongs to another student"
                    )

                self._apply_values(student, values)
                session.flush()
                session.refresh(student)
                return student
        except IntegrityError as error:
            raise StudentIdentityConflictError(
                "A student number or email is already assigned to another student"
            ) from error

    def get_student(self, student_id: UUID) -> Student | None:
        with self.session_factory() as session:
            return session.get(Student, student_id)

    def count_students(self) -> int:
        with self.session_factory() as session:
            return session.scalar(select(func.count()).select_from(Student)) or 0

    @staticmethod
    def _normalize_student_values(
        values: Mapping[str, Any], require_identity: bool = True
    ) -> dict[str, Any]:
        unknown = set(values) - _STUDENT_FIELDS
        if unknown:
            raise StudentIdentityError(f"Unsupported student fields: {', '.join(sorted(unknown))}")

        normalized = dict(values)
        for key in ("student_number", "email"):
            if key in normalized:
                value = normalized[key]
                if value is not None and not isinstance(value, str):
                    raise StudentIdentityError(f"{key} must be a string")
                value = value.strip() if value else None
                normalized[key] = value.casefold() if key == "email" and value else value

        for key, value in normalized.items():
            if isinstance(value, str):
                normalized[key] = value.strip() or None

        if "full_name" in normalized and not normalized["full_name"]:
            raise StudentIdentityError("full_name cannot be empty")

        if "graduation_year" in normalized and normalized["graduation_year"] is not None:
            if not isinstance(normalized["graduation_year"], int):
                raise StudentIdentityError("graduation_year must be an integer")

        if require_identity and not normalized.get("student_number") and not normalized.get("email"):
            raise StudentIdentityError("student_number or email is required to identify a student")
        return normalized

    @staticmethod
    def _find_student(session: Session, values: Mapping[str, Any]) -> Student | None:
        matches = []
        if values.get("student_number"):
            student = session.scalar(
                select(Student).where(Student.student_number == values["student_number"]).with_for_update()
            )
            if student is not None:
                matches.append(student)
        if values.get("email"):
            student = session.scalar(select(Student).where(Student.email == values["email"]).with_for_update())
            if student is not None and all(student.id != existing.id for existing in matches):
                matches.append(student)

        if len(matches) > 1:
            raise StudentIdentityConflictError(
                "The student number and email identify different existing students"
            )
        return matches[0] if matches else None

    @staticmethod
    def _apply_values(student: Student, values: Mapping[str, Any]) -> None:
        for key, value in values.items():
            setattr(student, key, value)
