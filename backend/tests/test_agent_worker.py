import io
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.agent_worker import DurableAgentWorker, WorkerSettings
from app.llm_service import LLMUnavailableError
from app.models import Base, ProcessingJob, User, WorkflowExecution
from app.upload_manager import UploadManager


class DurableAgentWorkerTests(unittest.TestCase):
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
        with Session(self.engine) as session:
            user = User(
                email=f"{uuid.uuid4()}@example.edu",
                password_hash="test-hash",
                full_name="Placement Officer",
            )
            session.add(user)
            session.commit()
            self.owner_id = user.id
        self.temp_dir = tempfile.TemporaryDirectory()
        self.upload_manager = UploadManager(
            Path(self.temp_dir.name), max_upload_size_mb=1
        )
        self.settings = WorkerSettings(
            poll_interval_seconds=0.2,
            lease_seconds=30,
            concurrency=1,
            retry_base_seconds=1,
        )
        self.worker = DurableAgentWorker(
            orchestrator=None,
            engine=self.engine,
            settings=self.settings,
        )

    def tearDown(self):
        self.engine.dispose()
        self.temp_dir.cleanup()

    def create_upload(self):
        with Session(self.engine) as session:
            return self.upload_manager.save_upload(
                io.BytesIO(
                    b"Student ID,Placement Status\nSTU-1,Placed\n"
                ),
                "placements.csv",
                self.owner_id,
                session,
            )

    def test_claim_is_atomic_and_stale_processing_jobs_are_recoverable(self):
        upload = self.create_upload()

        first = self.worker.claim_next_job()

        self.assertIsNotNone(first)
        self.assertEqual(first.upload_id, upload.id)
        self.assertIsNone(self.worker.claim_next_job())
        with Session(self.engine) as session:
            job = session.scalar(
                select(ProcessingJob).where(
                    ProcessingJob.uploaded_file_id == upload.id
                )
            )
            job.locked_at = datetime.now(timezone.utc) - timedelta(seconds=31)
            session.commit()

        recovered = self.worker.claim_next_job()

        self.assertIsNotNone(recovered)
        self.assertEqual(recovered.job_id, first.job_id)
        with Session(self.engine) as session:
            job = session.get(ProcessingJob, first.job_id)
            self.assertEqual(job.status, "processing")
            self.assertEqual(job.attempt_count, 2)

    def test_reviewer_resume_is_claimed_without_spending_retry_attempt(self):
        upload = self.create_upload()
        with Session(self.engine) as session:
            job = session.scalar(
                select(ProcessingJob).where(
                    ProcessingJob.uploaded_file_id == upload.id
                )
            )
            workflow = session.scalar(
                select(WorkflowExecution).where(
                    WorkflowExecution.uploaded_file_id == upload.id
                )
            )
            job.status = "queued"
            job.payload = {
                **job.payload,
                "resume_action": {"action": "mapping_resolved"},
            }
            workflow.status = "queued"
            session.commit()
            job_id = job.id

        claimed = self.worker.claim_next_job()

        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.resume_action, {"action": "mapping_resolved"})
        with Session(self.engine) as session:
            self.assertEqual(session.get(ProcessingJob, job_id).attempt_count, 0)

    def test_ollama_failure_is_recorded_and_retried_with_backoff(self):
        self.create_upload()
        claimed = self.worker.claim_next_job()

        self.worker._schedule_retry(
            claimed,
            LLMUnavailableError("Local Ollama service is unavailable"),
        )

        with Session(self.engine) as session:
            job = session.get(ProcessingJob, claimed.job_id)
            workflow = session.get(WorkflowExecution, claimed.workflow_id)
            self.assertEqual(job.status, "queued")
            self.assertEqual(job.attempt_count, 1)
            available_at = job.available_at
            if available_at.tzinfo is None:
                available_at = available_at.replace(tzinfo=timezone.utc)
            self.assertGreater(
                available_at,
                datetime.now(timezone.utc) - timedelta(seconds=1),
            )
            self.assertEqual(workflow.status, "queued")
            self.assertEqual(workflow.retry_count, 1)
            self.assertEqual(
                workflow.error_details["code"],
                "LLMUnavailableError",
            )


if __name__ == "__main__":
    unittest.main()
