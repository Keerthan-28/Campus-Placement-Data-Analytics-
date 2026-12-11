from decimal import Decimal
import io
import tempfile
import unittest
import uuid
from pathlib import Path

from sqlalchemy import create_engine, event, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.models import (
    Base,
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
    User,
)
from app.placement_data_manager import PlacementDataManager
from app.upload_manager import UploadManager


class PlacementDataManagerTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite+pysqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )

        @event.listens_for(self.engine, "connect")
        def enable_foreign_keys(connection, _):
            cursor = connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        Base.metadata.create_all(self.engine)
        with Session(self.engine) as db:
            user = User(
                email=f"{uuid.uuid4()}@example.edu",
                password_hash="test-hash",
                full_name="Placement Officer",
            )
            db.add(user)
            db.commit()
            self.owner_id = user.id

        self.temp_dir = tempfile.TemporaryDirectory()
        self.storage = Path(self.temp_dir.name)
        self.upload_manager = UploadManager(self.storage, max_upload_size_mb=1)
        self.manager = PlacementDataManager(
            self.engine,
            storage_dir=self.storage,
        )

    def tearDown(self):
        self.temp_dir.cleanup()
        self.engine.dispose()

    def create_upload(self, content, filename="placements.csv"):
        with Session(self.engine) as db:
            return self.upload_manager.save_upload(
                io.BytesIO(content),
                filename,
                self.owner_id,
                db,
            )

    def test_processing_preserves_row_provenance_and_is_idempotent(self):
        upload = self.create_upload(
            b"Student ID,Cohort,Branch,CGPA,Grading Scale,Internship Count,Placement Status\n"
            b"S-1,2025,CSE,8.5,10-point,1,Placed\n"
            b"S-2,2025,ECE,7.5,10-point,0,\n"
        )

        first = self.manager.process_upload(upload.id, actor_user_id=self.owner_id)
        second = self.manager.process_upload(upload.id, actor_user_id=self.owner_id)

        self.assertEqual(first["record_counts"]["valid"], 1)
        self.assertEqual(first["record_counts"]["requires_clarification"], 1)
        self.assertEqual(first["inserted_students"], 1)
        self.assertEqual(second["inserted_students"], 0)
        self.assertEqual(second["updated_students"], 1)
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(Student)), 1)
            records = db.scalars(
                select(ImportedPlacementRecord).order_by(
                    ImportedPlacementRecord.source_row_number
                )
            ).all()
            self.assertEqual([record.source_row_number for record in records], [2, 3])
            self.assertEqual(records[0].source_sheet, "CSV")
            self.assertEqual(records[1].raw_data["columns"][0]["value"], "S-2")
            job = db.scalar(
                select(ProcessingJob).where(
                    ProcessingJob.uploaded_file_id == upload.id
                )
            )
            self.assertEqual(job.status, "completed")

    def test_reviewer_correction_accepts_record_and_updates_upload_status(self):
        upload = self.create_upload(
            b"Student ID,Placement Status\nS-2,Pending\n"
        )
        self.manager.process_upload(upload.id, actor_user_id=self.owner_id)
        with Session(self.engine) as db:
            record = db.scalar(select(ImportedPlacementRecord))

        corrected = self.manager.resolve_record(
            record.id,
            {"placement_status": "Not Placed"},
            reviewer_user_id=self.owner_id,
        )

        self.assertEqual(corrected.classification, "valid")
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(Student)), 1)
            self.assertEqual(db.get(UploadedFile, upload.id).status, "processed")
            issue = db.scalar(
                select(DataValidationIssue).where(
                    DataValidationIssue.record_id == record.id
                )
            )
            self.assertIsNotNone(issue.resolved_at)

    def test_student_identity_is_case_insensitive_across_uploads(self):
        first = self.create_upload(
            b"Student ID,Cohort,Placement Status\nStudent-A,2025,Placed\n",
            "first.csv",
        )
        second = self.create_upload(
            b"Student ID,Cohort,Placement Status\nstudent-a,2026,Not Placed\n",
            "second.csv",
        )

        self.manager.process_upload(first.id, actor_user_id=self.owner_id)
        self.manager.process_upload(second.id, actor_user_id=self.owner_id)

        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(Student)), 1)
            self.assertEqual(db.scalar(select(Student.graduation_year)), 2026)
            self.assertEqual(
                db.scalar(select(func.count()).select_from(ImportedPlacementRecord)),
                2,
            )

    def test_case_insensitive_student_unique_index_prevents_duplicate_rows(self):
        with Session(self.engine) as db:
            db.add(Student(student_number="Case-ID", full_name=None))
            db.commit()
            db.add(Student(student_number="case-id", full_name=None))
            with self.assertRaises(IntegrityError):
                db.commit()

    def test_failed_insert_rolls_back_students_records_and_job_state(self):
        upload = self.create_upload(
            b"Student ID,Placement Status\nS-rollback,Placed\n"
        )

        def fail_student_insert(_mapper, _connection, _target):
            raise RuntimeError("simulated insert failure")

        event.listen(Student, "before_insert", fail_student_insert)
        try:
            with self.assertRaisesRegex(RuntimeError, "simulated insert failure"):
                self.manager.process_upload(upload.id, actor_user_id=self.owner_id)
        finally:
            event.remove(Student, "before_insert", fail_student_insert)

        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(Student)), 0)
            self.assertEqual(
                db.scalar(
                    select(func.count()).select_from(ImportedPlacementRecord)
                ),
                0,
            )
            self.assertEqual(db.get(UploadedFile, upload.id).status, "queued")
            job = db.scalar(
                select(ProcessingJob).where(
                    ProcessingJob.uploaded_file_id == upload.id
                )
            )
            self.assertEqual(job.status, "queued")

    def test_normalized_placement_salary_and_skills_storage_and_backfill(self):
        upload = self.create_upload(
            (
                b"Student ID,Branch,Placement Status,Annual Salary in INR,Skills\n"
                b'S-1,CSE,Placed,650000,"Python, SQL"\n'
                b"S-2,ECE,Not Placed,,\n"
                b"S-3,MECH,Placed,,none\n"
            ),
            "normalized.csv",
        )
        self.manager.process_upload(upload.id, actor_user_id=self.owner_id)

        with Session(self.engine) as db:
            recruitments = db.scalars(select(Recruitment)).all()
            placements = db.scalars(select(PlacementRecord)).all()
            salaries = db.scalars(select(SalaryDetails)).all()
            skills = db.scalars(select(Skill)).all()
            student_skills = db.scalars(select(StudentSkill)).all()

            self.assertEqual(len(recruitments), 1)
            self.assertEqual(len(placements), 3)
            self.assertTrue(
                all(
                    str(p.external_reference).startswith(f"upload:{upload.id}:row:")
                    for p in placements
                )
            )
            self.assertEqual(len(salaries), 1)
            self.assertEqual(salaries[0].annual_ctc, Decimal("650000.00"))
            self.assertEqual(salaries[0].currency, "INR")
            self.assertEqual({s.name for s in skills}, {"Python", "SQL"})
            self.assertEqual(len(student_skills), 2)

            # Re-running backfill and importing a second upload for S-1 without a skills column
            # keeps existing StudentSkill links instead of wiping them with None.
        backfill = self.manager.backfill_normalized_records(upload.id)
        self.assertEqual(backfill["records_processed"], 3)
        self.assertEqual(backfill["placements_synced"], 3)
        self.assertEqual(backfill["salaries_synced"], 1)

        second = self.create_upload(
            b"Student ID,Branch,Placement Status\nS-1,CSE,Placed\n",
            "followup.csv",
        )
        self.manager.process_upload(second.id, actor_user_id=self.owner_id)
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(StudentSkill)), 2)
            self.assertEqual(db.scalar(select(func.count()).select_from(PlacementRecord)), 4)
            self.assertEqual(db.scalar(select(func.count()).select_from(SalaryDetails)), 1)


if __name__ == "__main__":
    unittest.main()
