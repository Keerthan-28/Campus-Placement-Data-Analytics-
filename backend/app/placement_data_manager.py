import os
import unicodedata
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path, PurePosixPath
from typing import Any, Iterator, Mapping
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import Engine, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from .data_ingestion import DataIngestion, DataIngestionError, DataIssue
from .data_preprocessor import DataPreprocessor
from .data_validator import (
    DataValidationBatch,
    DataValidator,
    RecordClassification,
    ValidatedPlacementRecord,
)
from .database import get_engine
from .models import (
    AuditLog,
    DataValidationIssue,
    ImportedPlacementRecord,
    PlacementRecord,
    ProcessingJob,
    Recruitment,
    SalaryDetails,
    Skill,
    Student,
    StudentSkill,
    UploadedFile,
    WorkflowExecution,
)


class UploadNotFoundError(LookupError):
    pass


class ValidationRecordNotFoundError(LookupError):
    pass


class UploadStorageUnavailableError(OSError):
    pass


class StudentIdentifierConflictError(ValueError):
    pass


class PlacementDataManager:
    def __init__(
        self,
        engine: Engine | None = None,
        *,
        storage_dir: str | Path | None = None,
        ingestion: DataIngestion | None = None,
        preprocessor: DataPreprocessor | None = None,
        validator: DataValidator | None = None,
    ):
        self.engine = engine or get_engine()
        self.session_factory = sessionmaker(
            bind=self.engine, expire_on_commit=False
        )
        self.storage_dir = Path(
            storage_dir or os.getenv("UPLOAD_DIR", "/app/uploads")
        ).expanduser()
        self.ingestion = ingestion or DataIngestion()
        self.preprocessor = preprocessor or DataPreprocessor()
        self.validator = validator or DataValidator()

    @contextmanager
    def transaction(self) -> Iterator[Session]:
        with self.session_factory.begin() as session:
            yield session

    def process_upload(
        self,
        upload_id: UUID,
        *,
        actor_user_id: UUID | None = None,
        sheet_name: str | int | None = None,
        header_row: int | None = None,
        column_mapping: Mapping[str, int] | None = None,
        confirmed_grading_scale: str | None = None,
        confirmed_salary_unit: str | None = None,
        managed_by_workflow: bool = False,
    ) -> dict[str, Any]:
        try:
            for attempt in range(2):
                try:
                    return self._process_upload_transaction(
                        upload_id,
                        actor_user_id=actor_user_id,
                        sheet_name=sheet_name,
                        header_row=header_row,
                        column_mapping=column_mapping,
                        confirmed_grading_scale=confirmed_grading_scale,
                        confirmed_salary_unit=confirmed_salary_unit,
                        managed_by_workflow=managed_by_workflow,
                    )
                except IntegrityError:
                    if attempt:
                        raise
        except DataIngestionError as error:
            self._record_ingestion_failure(upload_id, actor_user_id, error)
            raise
        raise RuntimeError("Upload processing retry ended unexpectedly")

    def _process_upload_transaction(
        self,
        upload_id: UUID,
        *,
        actor_user_id: UUID | None,
        sheet_name: str | int | None,
        header_row: int | None,
        column_mapping: Mapping[str, int] | None,
        confirmed_grading_scale: str | None = None,
        confirmed_salary_unit: str | None = None,
        managed_by_workflow: bool = False,
    ) -> dict[str, Any]:
        with self.transaction() as session:
            upload = session.scalar(
                select(UploadedFile)
                .where(UploadedFile.id == upload_id)
                .with_for_update()
            )
            if upload is None:
                raise UploadNotFoundError("Upload not found")
            source_path = self._stored_upload_path(upload)
            ingestion = self.ingestion.ingest(
                source_path,
                upload.original_filename,
                sheet_name=sheet_name,
                header_row=header_row,
                column_mapping=column_mapping,
            )
            preprocessing = self.preprocessor.process(
                ingestion,
                confirmed_grading_scale=confirmed_grading_scale,
                confirmed_salary_unit=confirmed_salary_unit,
            )
            batch = self.validator.validate(preprocessing)
            counters: Counter[str] = Counter()
            inserted_students = 0
            updated_students = 0
            source_sheet = preprocessing.source_sheet or "CSV"

            recruitment = self._get_or_create_upload_recruitment(session, upload)
            skill_cache: dict[str, Skill] = {}
            for validated in batch.records:
                existing = session.scalar(
                    select(ImportedPlacementRecord)
                    .where(
                        ImportedPlacementRecord.uploaded_file_id == upload.id,
                        ImportedPlacementRecord.source_sheet == source_sheet,
                        ImportedPlacementRecord.source_row_number
                        == validated.source_row_number,
                    )
                    .with_for_update()
                )
                if existing is not None and existing.reviewed_at is not None:
                    counters[existing.classification] += 1
                    continue

                student = None
                if validated.classification is RecordClassification.VALID:
                    student, was_inserted = self._upsert_student(
                        session, validated.normalized_data
                    )
                    if was_inserted:
                        inserted_students += 1
                    else:
                        updated_students += 1

                record = existing or ImportedPlacementRecord(
                    uploaded_file_id=upload.id,
                    source_sheet=source_sheet,
                    source_row_number=validated.source_row_number,
                )
                record.student_id = student.id if student is not None else None
                record.student_number = self._student_number(
                    validated.normalized_data.get("student_id")
                )
                record.classification = validated.classification.value
                record.raw_data = validated.raw_data
                record.normalized_data = validated.normalized_data
                record.validation_reasons = self._reason_payload(validated.issues)
                if existing is None:
                    session.add(record)
                session.flush()
                if student is not None and validated.classification is RecordClassification.VALID:
                    self._sync_normalized_entities(
                        session,
                        upload,
                        record,
                        student,
                        recruitment=recruitment,
                        skill_cache=skill_cache,
                    )
                self._synchronize_record_issues(
                    session,
                    record,
                    upload.id,
                    source_sheet,
                    validated.source_row_number,
                    validated.issues,
                )
                counters[validated.classification.value] += 1

            self._synchronize_global_issues(
                session, upload.id, source_sheet, batch.global_issues
            )
            counts = {
                classification.value: counters[classification.value]
                for classification in RecordClassification
            }
            dataset_questions = {
                issue.details["field"]: issue.details["affected_record_count"]
                for issue in batch.global_issues
                if issue.issue_code in {"unknown_grading_scale", "unknown_salary_unit"}
            }
            upload.status = (
                "processed"
                if counts[RecordClassification.INVALID.value] == 0
                and counts[RecordClassification.REQUIRES_CLARIFICATION.value] == 0
                and not dataset_questions
                else "requires_review"
            )
            upload.error_message = None
            job = session.scalar(
                select(ProcessingJob)
                .where(
                    ProcessingJob.uploaded_file_id == upload.id,
                    ProcessingJob.job_type == "process_upload",
                )
                .with_for_update()
            )
            if job is None:
                job = ProcessingJob(
                    uploaded_file_id=upload.id,
                    job_type="process_upload",
                )
                session.add(job)
            if not managed_by_workflow:
                job.status = "completed"
                job.locked_at = None
                job.locked_by = None
            job.last_error = None
            job.result = {
                "record_counts": counts,
                "dataset_questions": dataset_questions,
                "inserted_students": inserted_students,
                "updated_students": updated_students,
            }
            session.add(
                AuditLog(
                    actor_user_id=actor_user_id,
                    action="upload.validation_completed",
                    entity_type="uploaded_file",
                    entity_id=upload.id,
                    details={
                        "record_counts": counts,
                        "inserted_students": inserted_students,
                        "updated_students": updated_students,
                    },
                )
            )
            return {
                "upload_id": str(upload.id),
                "status": upload.status,
                "record_counts": counts,
                "dataset_questions": dataset_questions,
                "inserted_students": inserted_students,
                "updated_students": updated_students,
            }

    def resolve_record(
        self,
        record_id: UUID,
        corrections: Mapping[str, Any],
        *,
        reviewer_user_id: UUID,
    ) -> ImportedPlacementRecord:
        allowed_fields = {
            "student_id",
            "cohort",
            "branch",
            "cgpa",
            "grading_scale",
            "internship_count",
            "skills",
            "placement_status",
            "annual_salary",
            "annual_salary_unit",
        }
        unknown = set(corrections).difference(allowed_fields)
        if unknown:
            raise ValueError(f"Unsupported correction fields: {', '.join(sorted(unknown))}")
        if not corrections:
            raise ValueError("Provide at least one corrected field")

        with self.transaction() as session:
            record = session.scalar(
                select(ImportedPlacementRecord)
                .where(ImportedPlacementRecord.id == record_id)
                .with_for_update()
            )
            if record is None:
                raise ValidationRecordNotFoundError("Validation record not found")

            normalized = dict(record.normalized_data)
            normalized.update(corrections)
            validated = self.validator.validate_record(
                normalized,
                source_row_number=record.source_row_number,
                raw_data=record.raw_data,
            )
            student_number = self._student_number(
                validated.normalized_data.get("student_id")
            )
            if (
                validated.classification is RecordClassification.VALID
                and student_number
                and session.scalar(
                    select(ImportedPlacementRecord.id).where(
                        ImportedPlacementRecord.uploaded_file_id
                        == record.uploaded_file_id,
                        ImportedPlacementRecord.id != record.id,
                        func.lower(ImportedPlacementRecord.student_number)
                        == student_number.casefold(),
                    )
                )
                is not None
            ):
                validated = self.validator.validate_record(
                    validated.normalized_data,
                    source_row_number=record.source_row_number,
                    raw_data=record.raw_data,
                    prior_issues=(
                        DataIssue(
                            issue_code="duplicate_student_identifier",
                            message="Another row in this upload uses the same student identifier.",
                            severity="clarification",
                            column_name="Student ID",
                            source_row_number=record.source_row_number,
                        ),
                    ),
                )

            student = None
            if validated.classification is RecordClassification.VALID:
                student, _ = self._upsert_student(session, validated.normalized_data)

            record.student_id = student.id if student is not None else None
            record.student_number = self._student_number(
                validated.normalized_data.get("student_id")
            )
            record.classification = validated.classification.value
            record.normalized_data = validated.normalized_data
            record.validation_reasons = self._reason_payload(validated.issues)
            record.reviewed_by_user_id = reviewer_user_id
            record.reviewed_at = datetime.now(timezone.utc)
            session.flush()
            if student is not None and validated.classification is RecordClassification.VALID:
                upload = session.get(UploadedFile, record.uploaded_file_id)
                if upload is not None:
                    self._sync_normalized_entities(session, upload, record, student)
            self._synchronize_record_issues(
                session,
                record,
                record.uploaded_file_id,
                record.source_sheet,
                record.source_row_number,
                validated.issues,
            )
            session.add(
                AuditLog(
                    actor_user_id=reviewer_user_id,
                    action="validation.record_corrected",
                    entity_type="imported_placement_record",
                    entity_id=record.id,
                    details={"classification": record.classification},
                )
            )
            remaining_review_records = session.scalar(
                select(func.count())
                .select_from(ImportedPlacementRecord)
                .where(
                    ImportedPlacementRecord.uploaded_file_id
                    == record.uploaded_file_id,
                    ImportedPlacementRecord.classification == "requires_clarification",
                )
            ) or 0
            unresolved_global_issues = session.scalar(
                select(func.count())
                .select_from(DataValidationIssue)
                .where(
                    DataValidationIssue.uploaded_file_id == record.uploaded_file_id,
                    DataValidationIssue.record_id.is_(None),
                    DataValidationIssue.row_number.is_(None),
                    DataValidationIssue.resolved_at.is_(None),
                    DataValidationIssue.severity.in_(("error", "clarification")),
                )
            ) or 0
            upload = session.get(UploadedFile, record.uploaded_file_id)
            if upload is not None:
                upload.status = (
                    "processed"
                    if remaining_review_records == 0 and unresolved_global_issues == 0
                    else "requires_review"
                )
            job = session.scalar(
                select(ProcessingJob).where(
                    ProcessingJob.uploaded_file_id == record.uploaded_file_id,
                    ProcessingJob.job_type == "process_upload",
                )
            )
            if job is not None:
                record_counts = session.execute(
                    select(
                        ImportedPlacementRecord.classification,
                        func.count(),
                    )
                    .where(
                        ImportedPlacementRecord.uploaded_file_id
                        == record.uploaded_file_id
                    )
                    .group_by(ImportedPlacementRecord.classification)
                ).all()
                job.result = {
                    **job.result,
                    "record_counts": {
                        classification.value: 0
                        for classification in RecordClassification
                    }
                    | {
                        classification: count
                        for classification, count in record_counts
                    },
                }
                if (
                    job.status == "waiting_review"
                    and remaining_review_records == 0
                    and unresolved_global_issues == 0
                ):
                    job.status = "queued"
                    job.available_at = datetime.now(timezone.utc)
                    job.locked_at = None
                    job.locked_by = None
                    job.last_error = None
                    job.payload = {
                        **(job.payload or {}),
                        "resume_action": {"action": "validation_resolved"},
                    }
                    workflow = session.scalar(
                        select(WorkflowExecution)
                        .where(
                            WorkflowExecution.uploaded_file_id
                            == record.uploaded_file_id
                        )
                        .with_for_update()
                    )
                    if workflow is not None:
                        workflow.status = "queued"
                        workflow.current_stage = "human_clarification"
                        workflow.error_details = {}
                        workflow.error_message = None
                        workflow.finished_at = None
            return record

    @staticmethod
    def _student_number(value: Any) -> str | None:
        if value is None:
            return None
        text = unicodedata.normalize("NFKC", str(value)).strip()
        return text or None

    @classmethod
    def _upsert_student(
        cls, session: Session, normalized_data: Mapping[str, Any]
    ) -> tuple[Student, bool]:
        student_number = cls._student_number(normalized_data.get("student_id"))
        if not student_number:
            raise ValueError("Accepted placement records require a student identifier")
        identity_key = student_number.casefold()
        matches = session.scalars(
            select(Student)
            .where(func.lower(Student.student_number) == identity_key)
            .with_for_update()
        ).all()
        if len(matches) > 1:
            raise StudentIdentifierConflictError(
                "The student identifier matches multiple existing student records"
            )
        department = normalized_data.get("branch")
        graduation_year = cls._graduation_year(normalized_data.get("cohort"))
        if matches:
            student = matches[0]
            if department:
                student.department = department
            if graduation_year is not None:
                student.graduation_year = graduation_year
            return student, False

        student = Student(
            student_number=student_number,
            full_name=None,
            department=department,
            graduation_year=graduation_year,
        )
        session.add(student)
        session.flush()
        return student, True

    @staticmethod
    def _graduation_year(value: Any) -> int | None:
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        if isinstance(value, str) and value.strip().isdigit():
            return int(value.strip())
        return None

    @staticmethod
    def _salary_currency(unit: Any) -> str | None:
        if not isinstance(unit, str):
            return None
        prefix = unit.split("/", 1)[0].strip().upper()
        if len(prefix) == 3 and prefix.isalpha():
            return prefix
        return None

    @staticmethod
    def _decimal_amount(value: Any) -> Decimal | None:
        if value is None or isinstance(value, bool):
            return None
        try:
            amount = Decimal(str(value)).quantize(Decimal("0.01"))
        except (InvalidOperation, ValueError):
            return None
        return amount if amount.is_finite() and amount >= 0 else None

    @staticmethod
    def _upload_recruitment_id(upload_id: UUID) -> UUID:
        return uuid5(NAMESPACE_URL, f"campus-placement:upload-recruitment:{upload_id}")

    def _get_or_create_upload_recruitment(
        self,
        session: Session,
        upload: UploadedFile,
        *,
        academic_year: str | None = None,
    ) -> Recruitment:
        recruitment_id = self._upload_recruitment_id(upload.id)
        recruitment = session.get(Recruitment, recruitment_id)
        if recruitment is None:
            recruitment = Recruitment(
                id=recruitment_id,
                company_name=f"Dataset Import ({upload.original_filename})"[:200],
                job_title="Campus Placement Cohort",
                academic_year=academic_year[:20] if academic_year else None,
                status="completed",
                created_by_user_id=upload.owner_user_id,
            )
            session.add(recruitment)
            session.flush()
        elif academic_year and not recruitment.academic_year:
            recruitment.academic_year = academic_year[:20]
        return recruitment

    def _sync_normalized_entities(
        self,
        session: Session,
        upload: UploadedFile,
        record: ImportedPlacementRecord,
        student: Student,
        *,
        recruitment: Recruitment | None = None,
        skill_cache: dict[str, Skill] | None = None,
    ) -> dict[str, int]:
        counts = {"skills": 0, "placements": 0, "salaries": 0}
        normalized = record.normalized_data or {}

        skills_value = normalized.get("skills")
        if isinstance(skills_value, list):
            cache = skill_cache if skill_cache is not None else {}
            desired_skills: dict[str, str] = {}
            for raw_skill in skills_value:
                cleaned = unicodedata.normalize("NFKC", str(raw_skill)).strip()[:120]
                if cleaned:
                    desired_skills.setdefault(cleaned.casefold(), cleaned)

            desired_skill_ids: set[UUID] = set()
            for key, display_name in desired_skills.items():
                skill = cache.get(key)
                if skill is None:
                    skill = session.scalar(
                        select(Skill).where(func.lower(Skill.name) == key)
                    )
                    if skill is None:
                        skill = Skill(name=display_name)
                        session.add(skill)
                        session.flush()
                    cache[key] = skill
                desired_skill_ids.add(skill.id)

            existing_links = session.scalars(
                select(StudentSkill).where(StudentSkill.student_id == student.id)
            ).all()
            existing_skill_ids = {link.skill_id for link in existing_links}
            for link in existing_links:
                if link.skill_id not in desired_skill_ids:
                    session.delete(link)
            for skill_id in desired_skill_ids:
                if skill_id not in existing_skill_ids:
                    session.add(StudentSkill(student_id=student.id, skill_id=skill_id))
            counts["skills"] = len(desired_skill_ids)

        placement_status = normalized.get("placement_status")
        if not isinstance(placement_status, str) or not placement_status.strip():
            return counts

        grad_year = self._graduation_year(normalized.get("graduation_year"))
        target_recruitment = recruitment or self._get_or_create_upload_recruitment(
            session,
            upload,
            academic_year=str(grad_year) if grad_year is not None else None,
        )
        if grad_year is not None and not target_recruitment.academic_year:
            target_recruitment.academic_year = str(grad_year)[:20]

        status_text = placement_status.strip()[:40]
        placed_at = (
            (upload.uploaded_at or datetime.now(timezone.utc))
            if status_text == "Placed"
            else None
        )
        external_ref = f"upload:{upload.id}:row:{record.source_row_number}"[:160]
        placement = session.scalar(
            select(PlacementRecord).where(
                PlacementRecord.student_id == student.id,
                PlacementRecord.recruitment_id == target_recruitment.id,
            )
        )
        if placement is None:
            placement = PlacementRecord(
                student_id=student.id,
                recruitment_id=target_recruitment.id,
                status=status_text,
                placed_at=placed_at,
                external_reference=external_ref,
            )
            session.add(placement)
            session.flush()
        else:
            placement.status = status_text
            placement.placed_at = placed_at
            placement.external_reference = external_ref
        counts["placements"] = 1

        existing_salary = session.scalar(
            select(SalaryDetails).where(SalaryDetails.placement_id == placement.id)
        )
        annual_ctc = self._decimal_amount(normalized.get("annual_salary"))
        currency = self._salary_currency(normalized.get("annual_salary_unit"))
        if status_text == "Placed" and annual_ctc is not None and currency is not None:
            if existing_salary is None:
                session.add(
                    SalaryDetails(
                        placement_id=placement.id,
                        annual_ctc=annual_ctc,
                        currency=currency,
                    )
                )
            else:
                existing_salary.annual_ctc = annual_ctc
                existing_salary.currency = currency
            counts["salaries"] = 1
        elif existing_salary is not None:
            session.delete(existing_salary)
        return counts

    def backfill_normalized_records(self, upload_id: UUID | None = None) -> dict[str, int]:
        """Synchronize normalized placement, salary, and skill tables from accepted records."""
        summary = {"records_processed": 0, "placements_synced": 0, "salaries_synced": 0}
        with self.transaction() as session:
            stmt = select(ImportedPlacementRecord).where(
                ImportedPlacementRecord.classification == RecordClassification.VALID.value
            )
            if upload_id is not None:
                stmt = stmt.where(ImportedPlacementRecord.uploaded_file_id == upload_id)
            stmt = stmt.order_by(
                ImportedPlacementRecord.uploaded_file_id.asc(),
                ImportedPlacementRecord.source_row_number.asc(),
            )
            records = session.scalars(stmt).all()
            uploads: dict[UUID, UploadedFile | None] = {}
            recruitments: dict[UUID, Recruitment] = {}
            skill_cache: dict[str, Skill] = {}
            for record in records:
                upload = uploads.get(record.uploaded_file_id)
                if record.uploaded_file_id not in uploads:
                    upload = session.get(UploadedFile, record.uploaded_file_id)
                    uploads[record.uploaded_file_id] = upload
                if upload is None:
                    continue
                student = session.get(Student, record.student_id) if record.student_id else None
                if student is None:
                    student, _ = self._upsert_student(session, record.normalized_data or {})
                    record.student_id = student.id
                recruitment = recruitments.get(upload.id)
                if recruitment is None:
                    recruitment = self._get_or_create_upload_recruitment(session, upload)
                    recruitments[upload.id] = recruitment
                synced = self._sync_normalized_entities(
                    session,
                    upload,
                    record,
                    student,
                    recruitment=recruitment,
                    skill_cache=skill_cache,
                )
                summary["records_processed"] += 1
                summary["placements_synced"] += synced["placements"]
                summary["salaries_synced"] += synced["salaries"]
        return summary

    def _stored_upload_path(self, upload: UploadedFile) -> Path:
        key = PurePosixPath(upload.storage_key)
        if key.is_absolute() or any(part in {"", ".", ".."} for part in key.parts):
            raise UploadStorageUnavailableError("The stored upload path is invalid")
        root = self.storage_dir.resolve()
        path = (root / Path(*key.parts)).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise UploadStorageUnavailableError("The stored upload is unavailable")
        return path

    def _record_ingestion_failure(
        self,
        upload_id: UUID,
        actor_user_id: UUID | None,
        error: DataIngestionError,
    ) -> None:
        with self.transaction() as session:
            upload = session.scalar(
                select(UploadedFile)
                .where(UploadedFile.id == upload_id)
                .with_for_update()
            )
            if upload is None:
                return
            upload.status = "failed"
            upload.error_message = str(error)
            job = session.scalar(
                select(ProcessingJob).where(
                    ProcessingJob.uploaded_file_id == upload.id,
                    ProcessingJob.job_type == "process_upload",
                )
            )
            if job is None:
                job = ProcessingJob(
                    uploaded_file_id=upload.id,
                    job_type="process_upload",
                )
                session.add(job)
            job.status = "failed"
            job.last_error = str(error)
            session.add(
                DataValidationIssue(
                    uploaded_file_id=upload.id,
                    issue_code="data_ingestion_failed",
                    message=str(error),
                    severity="error",
                    details={},
                )
            )
            session.add(
                AuditLog(
                    actor_user_id=actor_user_id,
                    action="upload.validation_failed",
                    entity_type="uploaded_file",
                    entity_id=upload.id,
                    details={"issue_code": "data_ingestion_failed"},
                )
            )

    @classmethod
    def _synchronize_record_issues(
        cls,
        session: Session,
        record: ImportedPlacementRecord,
        upload_id: UUID,
        source_sheet: str,
        source_row_number: int,
        issues: tuple[DataIssue, ...],
    ) -> None:
        existing = session.scalars(
            select(DataValidationIssue)
            .where(
                DataValidationIssue.record_id == record.id,
                DataValidationIssue.resolved_at.is_(None),
            )
            .with_for_update()
        ).all()
        current_codes = {issue.issue_code for issue in issues}
        open_by_code: dict[str, DataValidationIssue] = {}
        now = datetime.now(timezone.utc)
        for issue in existing:
            if issue.issue_code in current_codes and issue.issue_code not in open_by_code:
                open_by_code[issue.issue_code] = issue
            else:
                issue.resolved_at = now

        for issue in issues:
            current = open_by_code.get(issue.issue_code)
            if current is not None:
                current.message = issue.message
                current.severity = issue.severity
                current.column_name = issue.column_name
                current.details = cls._reason_payload((issue,))[0]["details"]
                continue
            session.add(
                DataValidationIssue(
                    uploaded_file_id=upload_id,
                    record_id=record.id,
                    source_sheet=source_sheet,
                    row_number=source_row_number,
                    column_name=issue.column_name,
                    issue_code=issue.issue_code,
                    message=issue.message,
                    severity=issue.severity,
                    details=cls._reason_payload((issue,))[0]["details"],
                )
            )

    @classmethod
    def _synchronize_global_issues(
        cls,
        session: Session,
        upload_id: UUID,
        source_sheet: str,
        issues: tuple[DataIssue, ...],
    ) -> None:
        existing = session.scalars(
            select(DataValidationIssue)
            .where(
                DataValidationIssue.uploaded_file_id == upload_id,
                DataValidationIssue.record_id.is_(None),
                DataValidationIssue.row_number.is_(None),
                DataValidationIssue.resolved_at.is_(None),
            )
            .with_for_update()
        ).all()
        current_codes = {issue.issue_code for issue in issues}
        open_by_code: dict[str, DataValidationIssue] = {}
        now = datetime.now(timezone.utc)
        for issue in existing:
            if issue.issue_code in current_codes and issue.issue_code not in open_by_code:
                open_by_code[issue.issue_code] = issue
            else:
                issue.resolved_at = now
        for issue in issues:
            current = open_by_code.get(issue.issue_code)
            details = cls._reason_payload((issue,))[0]["details"]
            if current is not None:
                current.message = issue.message
                current.severity = issue.severity
                current.details = details
                current.source_sheet = source_sheet
                continue
            session.add(
                DataValidationIssue(
                    uploaded_file_id=upload_id,
                    source_sheet=source_sheet,
                    issue_code=issue.issue_code,
                    message=issue.message,
                    severity=issue.severity,
                    details=details,
                )
            )

    @staticmethod
    def _reason_payload(issues: tuple[DataIssue, ...]) -> list[dict[str, Any]]:
        return [
            {
                "issue_code": issue.issue_code,
                "message": issue.message,
                "severity": issue.severity,
                "column_name": issue.column_name,
                "source_row_number": issue.source_row_number,
                "details": DataValidator._json_value(dict(issue.details)),
            }
            for issue in issues
        ]
