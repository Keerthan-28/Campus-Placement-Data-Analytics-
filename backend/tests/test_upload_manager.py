import base64
import hashlib
import io
import stat
import tempfile
import unittest
import uuid
import zlib
from pathlib import Path

from openpyxl import Workbook
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.models import (
    AuditLog,
    Base,
    DataValidationIssue,
    ProcessingJob,
    UploadedFile,
    User,
    WorkflowExecution,
)
from app.upload_manager import (
    DuplicateUploadError,
    InvalidUploadedFileError,
    UploadManager,
    UploadTooLargeError,
    UnsupportedFileTypeError,
)

_XLS_FIXTURE = (
    "eNrtWD1oFEEU/mZzl/shuezFi5AI4QgYNUkjNjbJJqKmMkQtFBH0kttCEi9hPQttjMYrBcFKsQmksYna+IMW2lkIkVgIgnCnpZWgYJHc+t7bWb1TixxoiDLfMt+8efPmZ3fevN3ZV8vp8sL9rgp+whCaUPUTaK7RKUqJsGCD6n2fxTCPU/IN/ikk4rSQzVE8aX0Z4zXk9a7Awr3Ic2LgPaWTmMXYTMHNbiD2yRxyiucwSKxwmzQpdMqs2oUnhbcI3xXLp8LDorkmPEi2ZXUCy85Y317txcetHqlLgft9KG3eimY3OvCCvfjSdRXYRjHinclNb86K7kgLFkHrNuoWXC83XUaGFnARX/ws8Dncqc+yRr+xegXSf63Xx36jv2FFgDn4p8XBSxRTV5qCQHq0eD7vFornVtEPVnGiddbqJLDfnc15xbNUoIg8kv1RgWBH23U7ulU8vYU4jzaR0+LvNg21eufTyqGJceeUaOYkigexfjtPDz4ucwtqnJIa6zv3CfcLX5Fet4ncJZwhL6W8d7xDCwfnxeaq1PbSOHsEr50dNfJOkksfDz/qLn1wdpG8NFq5mFl64yygh949eWrP1zwG1IC6dZPx2AlzpePCO+HOX2JE3LL13H39QmvDGpIipoWDEj8dpe2VlOvtldhzj0NWOx7IAxmueU8mYWBgYGBgYGBgYLA5ofS3PB8w+Gs/qk8MMf1fZ41S1fwm+W9xBDN0FelgegAFyj1caMh/tiKqwr7UOtuE/wsZx2h0D1OYkHlMNey/dOJTtfez7ob2n9tCjY5fbWSef3n8b3+yxpg="
)


def xlsx_bytes():
    workbook = Workbook()
    workbook.active.append(["Student", "Department"])
    workbook.active.append(["A Student", "Engineering"])
    content = io.BytesIO()
    workbook.save(content)
    return content.getvalue()


def xls_bytes():
    return zlib.decompress(base64.b64decode(_XLS_FIXTURE))


class UploadManagerTests(unittest.TestCase):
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
                full_name="Uploader",
            )
            db.add(user)
            db.commit()
            self.owner_id = user.id
        self.temp_dir = tempfile.TemporaryDirectory()
        self.storage = Path(self.temp_dir.name)
        self.manager = UploadManager(self.storage, max_upload_size_mb=1)

    def tearDown(self):
        self.temp_dir.cleanup()
        self.engine.dispose()

    def save(self, data, filename):
        with Session(self.engine) as db:
            return self.manager.save_upload(
                io.BytesIO(data),
                filename,
                self.owner_id,
                db,
            )

    def test_csv_is_preserved_with_private_unique_storage_key_and_job(self):
        data = b"Student,Department\r\nA Student,Engineering\r\n"

        uploaded = self.save(data, r"..\outside\students.csv")

        self.assertEqual(uploaded.original_filename, "students.csv")
        self.assertEqual(uploaded.status, "queued")
        self.assertEqual(uploaded.sha256, hashlib.sha256(data).hexdigest())
        self.assertEqual(uploaded.size_bytes, len(data))
        self.assertNotIn("students.csv", uploaded.storage_key)
        stored_path = self.storage / uploaded.storage_key
        self.assertEqual(stored_path.read_bytes(), data)
        self.assertEqual(stat.S_IMODE(stored_path.stat().st_mode) & 0o077, 0)
        with Session(self.engine) as db:
            job = db.scalar(
                select(ProcessingJob).where(
                    ProcessingJob.uploaded_file_id == uploaded.id
                )
            )
            workflow = db.scalar(
                select(WorkflowExecution).where(
                    WorkflowExecution.uploaded_file_id == uploaded.id
                )
            )
            self.assertIsNotNone(job)
            self.assertEqual(job.status, "queued")
            self.assertEqual(job.payload["storage_key"], uploaded.storage_key)
            self.assertIsNotNone(workflow)
            self.assertEqual(workflow.status, "queued")
            self.assertEqual(workflow.triggered_by_user_id, self.owner_id)
            audit = db.scalar(
                select(AuditLog).where(
                    AuditLog.entity_id == uploaded.id,
                    AuditLog.action == "upload.created",
                )
            )
            self.assertEqual(audit.actor_user_id, self.owner_id)
            self.assertEqual(audit.details, {"status": "queued"})

    def test_xlsx_is_validated_and_queued(self):
        uploaded = self.save(xlsx_bytes(), "placement-data.xlsx")

        self.assertEqual(uploaded.status, "queued")
        self.assertEqual(uploaded.content_type, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

    def test_xls_is_validated_and_queued(self):
        uploaded = self.save(xls_bytes(), "placement-data.xls")

        self.assertEqual(uploaded.status, "queued")
        self.assertEqual(uploaded.content_type, "application/vnd.ms-excel")

    def test_unsupported_type_is_rejected_without_persisting(self):
        with self.assertRaises(UnsupportedFileTypeError):
            self.save(b"not a spreadsheet", "payload.exe")

        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(UploadedFile.id)), None)

    def test_oversized_file_is_rejected_without_persisting(self):
        with self.assertRaises(UploadTooLargeError):
            self.save(b"a" * (1024 * 1024 + 1), "large.csv")

        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(UploadedFile.id)), None)
        self.assertEqual(list((self.storage / ".staging").iterdir()), [])

    def test_corrupted_xlsx_is_retained_as_failed_with_validation_issue(self):
        with self.assertRaises(InvalidUploadedFileError) as raised:
            self.save(b"not a valid workbook", "broken.xlsx")

        with Session(self.engine) as db:
            uploaded = db.get(UploadedFile, raised.exception.upload_id)
            issue = db.scalar(
                select(DataValidationIssue).where(
                    DataValidationIssue.uploaded_file_id == raised.exception.upload_id
                )
            )
            self.assertIsNotNone(uploaded)
            self.assertEqual(uploaded.status, "failed")
            self.assertEqual(uploaded.error_message, issue.message)
            self.assertEqual(issue.issue_code, "invalid_file_structure")
            self.assertEqual((self.storage / uploaded.storage_key).read_bytes(), b"not a valid workbook")
            audit = db.scalar(
                select(AuditLog).where(
                    AuditLog.entity_id == uploaded.id,
                    AuditLog.action == "upload.created",
                )
            )
            self.assertEqual(audit.details, {"status": "failed"})
            self.assertIsNone(
                db.scalar(
                    select(ProcessingJob).where(
                        ProcessingJob.uploaded_file_id == uploaded.id
                    )
                )
            )

    def test_duplicate_upload_returns_existing_id_and_does_not_queue_twice(self):
        first = self.save(b"Student,Department\nA,Engineering\n", "first.csv")

        with self.assertRaises(DuplicateUploadError) as raised:
            self.save(b"Student,Department\nA,Engineering\n", "renamed.csv")

        self.assertEqual(raised.exception.upload_id, first.id)
        with Session(self.engine) as db:
            self.assertEqual(
                len(db.scalars(select(UploadedFile)).all()),
                1,
            )
            self.assertEqual(
                len(db.scalars(select(ProcessingJob)).all()),
                1,
            )


if __name__ == "__main__":
    unittest.main()
