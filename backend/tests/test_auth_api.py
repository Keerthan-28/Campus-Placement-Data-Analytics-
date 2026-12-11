import unittest
import uuid
from datetime import datetime, timedelta, timezone
from io import BytesIO
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.database import get_db_session
from app.main import app
from app.models import (
    AuditLog, AuthSession, Base, ImportedPlacementRecord, PlacementRecord,
    ProcessingJob, Role, Student, UploadedFile, User, WorkflowExecution,
)
from app.permissions import ADMINISTRATOR, AUTHORIZED_REVIEWER, PLACEMENT_STAFF
from app.placement_data_manager import PlacementDataManager
from app.security import hash_password
from app.llm_service import RequirementUnderstanding, get_llm_service
from app.upload_manager import UploadManager


_PASSWORD = "Valid-placement-password-2026"


class AuthenticationApiTests(unittest.TestCase):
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
        self.users = {}
        with Session(self.engine) as db:
            roles = {
                name: Role(name=name, description=name.replace("_", " "))
                for name in (ADMINISTRATOR, PLACEMENT_STAFF, AUTHORIZED_REVIEWER)
            }
            db.add_all(roles.values())
            for name, role in roles.items():
                user = User(
                    id=uuid.uuid4(),
                    email=f"{name}@example.edu",
                    username=name.replace("_", "."),
                    full_name=name,
                    password_hash=hash_password(_PASSWORD),
                    roles=[role],
                )
                db.add(user)
                self.users[name] = user.id
            db.add(
                Student(
                    student_number="TEST-001",
                    email="student@example.edu",
                    full_name="Restricted Student",
                )
            )
            db.commit()

        def override_get_db_session():
            with Session(self.engine) as db:
                yield db

        self.db_override = override_get_db_session
        app.dependency_overrides[get_db_session] = self.db_override
        self.client = TestClient(app, base_url="https://testserver")

    def tearDown(self):
        self.client.close()
        app.dependency_overrides.pop(get_db_session, None)
        self.engine.dispose()

    def login(self, identifier, client=None, password=_PASSWORD):
        active_client = client or self.client
        return active_client.post(
            "/api/auth/login",
            json={"identifier": identifier, "password": password},
        )

    def test_official_can_login_by_username_or_email(self):
        username_login = self.login("PLACEMENT.STAFF")
        self.assertEqual(username_login.status_code, 200)
        self.assertEqual(username_login.json()["user"]["username"], "placement.staff")
        self.assertIn("HttpOnly", username_login.headers["set-cookie"])
        self.assertIn("Secure", username_login.headers["set-cookie"])

        email_client = TestClient(app, base_url="https://testserver")
        try:
            email_login = self.login("administrator@example.edu", email_client)
            self.assertEqual(email_login.status_code, 200)
        finally:
            email_client.close()

        with Session(self.engine) as db:
            self.assertEqual(
                db.scalar(
                    select(AuditLog.action)
                    .where(AuditLog.action == "auth.login")
                    .limit(1)
                ),
                "auth.login",
            )

    def test_failed_attempts_are_logged_without_passwords(self):
        response = self.login("missing@example.edu", password="incorrect-password")
        self.assertEqual(response.status_code, 401)
        known_account = self.login(
            "placement.staff", password="incorrect-password"
        )
        self.assertEqual(known_account.status_code, 401)

        with Session(self.engine) as db:
            failures = db.scalars(
                select(AuditLog).where(AuditLog.action == "auth.login_failed")
            ).all()
            self.assertEqual(len(failures), 2)
            self.assertEqual(
                {(entry.entity_type, entry.entity_id) for entry in failures},
                {
                    ("authentication", None),
                    ("user", self.users[PLACEMENT_STAFF]),
                },
            )
            for entry in failures:
                self.assertEqual(entry.details, {"reason": "invalid_credentials"})
                self.assertNotIn("password", str(entry.details))

    def test_unauthenticated_and_wrong_role_api_requests_are_denied(self):
        student_id = self._student_id()
        self.assertEqual(self.client.get("/api/students/" + str(student_id)).status_code, 401)
        self.assertEqual(self.client.get("/api/uploads/limits").status_code, 401)
        self.assertEqual(self.client.get("/api/workflows").status_code, 401)
        self.assertEqual(self.client.get("/api/validation/review-queue").status_code, 401)
        self.assertEqual(
            self.client.post(
                "/api/llm/requirements/understanding",
                json={"request_text": "Compare placement by branch"},
            ).status_code,
            401,
        )
        self.assertEqual(self.client.post("/api/auth/register").status_code, 404)

        officer_login = self.login("placement.staff")
        self.assertEqual(officer_login.status_code, 200)
        self.assertEqual(self.client.get("/api/uploads/limits").status_code, 200)
        self.assertEqual(self.client.get("/api/workflows").status_code, 200)
        self.assertEqual(self.client.get("/api/validation/review-queue").status_code, 403)
        officer_csrf = self.client.get("/api/auth/me").json()["csrf_token"]
        self.assertEqual(
            self.client.post(
                f"/api/workflows/{uuid.uuid4()}/resume",
                headers={"X-CSRF-Token": officer_csrf},
                json={},
            ).status_code,
            403,
        )
        class FakeLLMService:
            @staticmethod
            def understand_requirement(_request_text):
                return RequirementUnderstanding(
                    supported=True,
                    analysis_type="placement_rate",
                    group_by=["branch"],
                    filters=[],
                    needs_clarification=False,
                    clarification_questions=[],
                    interpretation="Compare placement rates by branch.",
                )

        app.dependency_overrides[get_llm_service] = lambda: FakeLLMService()
        try:
            response = self.client.post(
                "/api/llm/requirements/understanding",
                headers={"X-CSRF-Token": officer_csrf},
                json={"request_text": "Compare placement by branch"},
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["analysis_type"], "placement_rate")
        finally:
            app.dependency_overrides.pop(get_llm_service, None)
        self.assertEqual(
            self.client.patch(
                f"/api/validation/records/{uuid.uuid4()}",
                headers={"X-CSRF-Token": officer_csrf},
                json={"corrections": {"placement_status": "Placed"}},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                f"/api/validation/uploads/{uuid.uuid4()}/process",
                headers={"X-CSRF-Token": officer_csrf},
                json={},
            ).status_code,
            404,
        )
        self.assertEqual(self.client.get("/api/admin/users").status_code, 403)
        self.assertEqual(
            self.client.get("/api/students/" + str(student_id)).status_code, 200
        )

        reviewer = TestClient(app, base_url="https://testserver")
        try:
            self.assertEqual(self.login("authorized.reviewer", reviewer).status_code, 200)
            self.assertEqual(reviewer.get("/api/uploads/limits").status_code, 403)
            self.assertEqual(reviewer.get("/api/validation/review-queue").status_code, 200)
            self.assertEqual(reviewer.get("/api/workflows").status_code, 200)
            reviewer_csrf = reviewer.get("/api/auth/me").json()["csrf_token"]
            self.assertEqual(
                reviewer.post(
                    f"/api/workflows/{uuid.uuid4()}/resume",
                    headers={"X-CSRF-Token": reviewer_csrf},
                    json={},
                ).status_code,
                404,
            )
            self.assertEqual(
                reviewer.post(
                    "/api/llm/requirements/understanding",
                    json={"request_text": "Compare placement by branch"},
                ).status_code,
                403,
            )
            self.assertEqual(
                reviewer.get("/api/students/" + str(student_id)).status_code, 200
            )
        finally:
            reviewer.close()

        administrator = TestClient(app, base_url="https://testserver")
        try:
            self.assertEqual(self.login("administrator", administrator).status_code, 200)
            admin_csrf = administrator.get("/api/auth/me").json()["csrf_token"]
            self.assertEqual(
                administrator.post(
                    f"/api/validation/uploads/{uuid.uuid4()}/process",
                    headers={"X-CSRF-Token": admin_csrf},
                    json={},
                ).status_code,
                403,
            )
            self.assertEqual(administrator.get("/api/admin/users").status_code, 200)
            self.assertEqual(administrator.get("/api/workflows").status_code, 403)
            admin_csrf = administrator.get("/api/auth/me").json()["csrf_token"]
            self.assertEqual(
                administrator.post(
                    f"/api/workflows/{uuid.uuid4()}/resume",
                    headers={"X-CSRF-Token": admin_csrf},
                    json={},
                ).status_code,
                403,
            )
            self.assertEqual(
                administrator.get("/api/students/" + str(student_id)).status_code, 403
            )
        finally:
            administrator.close()

        with Session(self.engine) as db:
            self.assertEqual(
                len(
                    db.scalars(
                        select(AuditLog).where(
                            AuditLog.action == "student.record_viewed"
                        )
                    ).all()
                ),
                2,
            )

    def test_only_administrators_can_delete_a_finished_upload(self):
        with TemporaryDirectory() as directory:
            manager = UploadManager(directory)
            with Session(self.engine) as db:
                upload = manager.save_upload(
                    BytesIO(b"Student ID,Placement Status\nTEST-001,Placed\n"),
                    "delete-test.csv", self.users[PLACEMENT_STAFF], db,
                )
                upload_id = upload.id
                source = manager.storage_dir / upload.storage_key
            path = f"/api/uploads/{upload_id}"
            self.assertEqual(self.client.delete(path).status_code, 401)
            self.login("placement.staff")
            csrf = self.client.get("/api/auth/me").json()["csrf_token"]
            self.assertEqual(self.client.delete(path, headers={"X-CSRF-Token": csrf}).status_code, 403)
            self.login("administrator")
            self.assertEqual(self.client.get(path).status_code, 200)
            self.assertEqual(self.client.delete(path).status_code, 403)
            csrf = self.client.get("/api/auth/me").json()["csrf_token"]
            headers = {"X-CSRF-Token": csrf}
            with patch("app.uploads._UPLOAD_MANAGER", manager):
                self.assertEqual(self.client.delete(path, headers=headers).status_code, 409)
                self.assertTrue(source.exists())
                PlacementDataManager(engine=self.engine, storage_dir=directory).process_upload(upload_id)
                with Session(self.engine) as db:
                    self.assertIsNotNone(db.scalar(select(ImportedPlacementRecord)))
                    self.assertIsNotNone(db.scalar(select(PlacementRecord)))
                    db.scalar(select(ProcessingJob)).status = "waiting_review"
                    db.scalar(select(WorkflowExecution)).status = "awaiting_clarification"
                    db.commit()
                self.assertEqual(self.client.delete(path, headers=headers).status_code, 204)
                self.assertEqual(self.client.delete(path, headers=headers).status_code, 404)
            self.assertFalse(source.exists())
            with Session(self.engine) as db:
                self.assertIsNone(db.get(UploadedFile, upload_id))
                self.assertIsNone(db.scalar(select(ProcessingJob)))
                self.assertIsNone(db.scalar(select(WorkflowExecution)))
                self.assertIsNone(db.scalar(select(ImportedPlacementRecord)))
                self.assertIsNone(db.scalar(select(PlacementRecord)))
                self.assertIsNotNone(db.get(Student, self._student_id()))
                audit = db.scalar(select(AuditLog).where(AuditLog.action == "upload.deleted"))
                self.assertEqual(audit.entity_id, upload_id)

    def test_student_lookup_accepts_imported_number_and_uuid(self):
        path = "/api/students"
        params = {"identifier": " test-001 "}
        self.assertEqual(self.client.get(path, params=params).status_code, 401)
        self.login("administrator")
        self.assertEqual(self.client.get(path, params=params).status_code, 403)
        self.login("placement.staff")
        student_id = self._student_id()
        for identifier in (params["identifier"], str(student_id)):
            response = self.client.get(path, params={"identifier": identifier})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["id"], str(student_id))
        response = self.client.get(path, params={"identifier": "missing"})
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["detail"], "Student not found")
        with Session(self.engine) as db:
            views = db.scalars(select(AuditLog).where(AuditLog.action == "student.record_viewed")).all()
            self.assertEqual([entry.entity_id for entry in views], [student_id, student_id])

    def test_only_administrators_can_create_official_accounts(self):
        self.assertEqual(self.client.post("/api/admin/users", json={}).status_code, 401)
        self.login("placement.staff")
        self.assertEqual(self.client.post("/api/admin/users", json={}).status_code, 403)

        administrator = TestClient(app, base_url="https://testserver")
        try:
            self.login("administrator", administrator)
            csrf_token = administrator.get("/api/auth/me").json()["csrf_token"]
            response = administrator.post(
                "/api/admin/users",
                headers={"X-CSRF-Token": csrf_token},
                json={
                    "email": "new.official@example.edu",
                    "username": "New.Official",
                    "full_name": "New Official",
                    "password": _PASSWORD,
                    "roles": [PLACEMENT_STAFF],
                },
            )
            self.assertEqual(response.status_code, 201)
            self.assertEqual(response.json()["username"], "new.official")
            duplicate = administrator.post(
                "/api/admin/users",
                headers={"X-CSRF-Token": csrf_token},
                json={
                    "email": "duplicate.official@example.edu",
                    "username": "NEW.OFFICIAL",
                    "full_name": "Duplicate Official",
                    "password": _PASSWORD,
                    "roles": [PLACEMENT_STAFF],
                },
            )
            self.assertEqual(duplicate.status_code, 409)
            with Session(self.engine) as db:
                user = db.scalar(
                    select(User).where(User.email == "new.official@example.edu")
                )
                self.assertNotEqual(user.password_hash, _PASSWORD)
                self.assertTrue(
                    db.scalar(
                        select(AuditLog.id).where(
                            AuditLog.action == "admin.user_created",
                            AuditLog.entity_id == user.id,
                        )
                    )
                )
        finally:
            administrator.close()

    def test_deactivation_revokes_sessions_and_blocks_future_login(self):
        officer = self.login("placement.staff")
        self.assertEqual(officer.status_code, 200)
        administrator = TestClient(app, base_url="https://testserver")
        try:
            self.login("administrator", administrator)
            csrf_token = administrator.get("/api/auth/me").json()["csrf_token"]
            response = administrator.patch(
                f"/api/admin/users/{self.users[PLACEMENT_STAFF]}",
                headers={"X-CSRF-Token": csrf_token},
                json={"is_active": False},
            )
            self.assertEqual(response.status_code, 200)
            with Session(self.engine) as db:
                self.assertFalse(
                    db.get(User, self.users[PLACEMENT_STAFF]).is_active
                )
            self.assertEqual(self.client.get("/api/auth/me").status_code, 401)
            self.assertEqual(self.login("placement.staff").status_code, 401)

            response = administrator.patch(
                f"/api/admin/users/{self.users[PLACEMENT_STAFF]}",
                headers={"X-CSRF-Token": csrf_token},
                json={"is_active": True},
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(self.login("placement.staff").status_code, 200)
        finally:
            administrator.close()

        with Session(self.engine) as db:
            session = db.scalar(
                select(AuthSession).where(
                    AuthSession.user_id == self.users[PLACEMENT_STAFF]
                )
            )
            self.assertIsNotNone(session.revoked_at)
            self.assertTrue(
                db.scalar(
                    select(AuditLog.id).where(
                        AuditLog.action == "admin.user_deactivated",
                        AuditLog.entity_id == self.users[PLACEMENT_STAFF],
                    )
                )
            )

    def test_expired_session_is_rejected(self):
        response = self.login("placement.staff")
        self.assertEqual(response.status_code, 200)
        with Session(self.engine) as db:
            session = db.scalar(
                select(AuthSession).where(
                    AuthSession.user_id == self.users[PLACEMENT_STAFF]
                )
            )
            session.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
            db.commit()

        self.assertEqual(self.client.get("/api/auth/me").status_code, 401)

    def _student_id(self):
        with Session(self.engine) as db:
            student = db.scalar(select(Student))
            return student.id


if __name__ == "__main__":
    unittest.main()
