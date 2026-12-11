import unittest
import uuid

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.analytics import PlacementAnalyticsService
from app.auth_dependencies import (
    AuthenticatedSession,
    get_current_session,
    require_csrf,
)
from app.database import get_db_session
from app.llm_service import (
    RequirementFilter,
    RequirementUnderstanding,
    get_llm_service,
)
from app.main import app
from app.models import (
    AnalyticsResult,
    ApprovedAnalyticalRequirement,
    AuditLog,
    Base,
    ImportedPlacementRecord,
    UploadedFile,
    User,
)
from app.requirements_api import get_placement_analytics_service


class FakeRequirementLLM:
    def understand_requirement(self, _request_text):
        return RequirementUnderstanding(
            supported=True,
            analysis_type="placement_rate",
            group_by=["branch"],
            filters=[
                RequirementFilter(
                    field="cohort",
                    operator="equals",
                    value="2025",
                )
            ],
            needs_clarification=False,
            clarification_questions=[],
            interpretation="Show placement rate by branch for cohort 2025.",
        )


class RequirementApiTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite+pysqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        with Session(self.engine) as db:
            staff = User(
                email=f"staff-{uuid.uuid4()}@example.edu",
                password_hash="test",
                full_name="Placement Officer",
            )
            reviewer = User(
                email=f"reviewer-{uuid.uuid4()}@example.edu",
                password_hash="test",
                full_name="Authorized Reviewer",
            )
            db.add_all([staff, reviewer])
            db.commit()
            self.staff_id = staff.id
            self.reviewer_id = reviewer.id
            upload = UploadedFile(
                owner_user_id=self.staff_id,
                original_filename="records.csv",
                storage_key=f"test/{uuid.uuid4()}",
                sha256=uuid.uuid4().hex.ljust(64, "0"),
                size_bytes=1,
            )
            db.add(upload)
            db.flush()
            db.add(
                ImportedPlacementRecord(
                    uploaded_file_id=upload.id,
                    student_number="STUDENT-1",
                    source_sheet="CSV",
                    source_row_number=2,
                    classification="valid",
                    raw_data={},
                    normalized_data={
                        "cohort": "2025",
                        "branch": "CSE",
                        "placement_status": "Placed",
                        "grading_scale": "10-point",
                        "annual_salary": 100000,
                        "annual_salary_unit": "INR/year",
                        "cgpa": 8.5,
                        "internship_count": 1,
                        "skills": ["Python"],
                    },
                )
            )
            db.commit()

        self.identity = self._identity(self.staff_id, "placement_staff")

        def identity_override():
            return self.identity

        def db_override():
            with Session(self.engine) as db:
                yield db

        app.dependency_overrides[get_current_session] = identity_override
        app.dependency_overrides[require_csrf] = identity_override
        app.dependency_overrides[get_db_session] = db_override
        app.dependency_overrides[get_llm_service] = lambda: FakeRequirementLLM()
        app.dependency_overrides[get_placement_analytics_service] = (
            lambda: PlacementAnalyticsService(self.engine)
        )
        self.client = TestClient(app, base_url="https://testserver")

    def tearDown(self):
        self.client.close()
        app.dependency_overrides.clear()
        self.engine.dispose()

    @staticmethod
    def _identity(user_id, role):
        return AuthenticatedSession(
            user=User(
                id=user_id,
                email=f"{role}@example.edu",
                password_hash="test",
                full_name=role,
            ),
            session=None,
            raw_token="test-token",
            role_names=frozenset({role}),
        )

    def test_staff_proposal_reviewer_approval_and_persisted_execution(self):
        proposed = self.client.post(
            "/api/requirements",
            headers={"X-CSRF-Token": "test"},
            json={
                "title": "Cohort placement analysis",
                "request_text": "Show placement rate by branch for cohort 2025",
            },
        )
        self.assertEqual(proposed.status_code, 201)
        proposal = proposed.json()
        self.assertEqual(proposal["status"], "pending")
        self.assertEqual(proposal["version"], 1)
        self.assertEqual(proposal["specification"]["filters"][0]["value"], "2025")

        self.identity = self._identity(
            self.reviewer_id, "authorized_reviewer"
        )
        approved = self.client.post(
            f"/api/requirements/{proposal['id']}/decision",
            headers={"X-CSRF-Token": "test"},
            json={"decision": "approve"},
        )
        self.assertEqual(approved.status_code, 200)
        self.assertEqual(approved.json()["status"], "approved")

        self.identity = self._identity(self.staff_id, "placement_staff")
        executed = self.client.post(
            f"/api/requirements/{proposal['id']}/execute",
            headers={"X-CSRF-Token": "test"},
        )
        self.assertEqual(executed.status_code, 200)
        result = executed.json()["result"]
        self.assertEqual(result["accepted_record_count"], 1)
        self.assertEqual(
            result["results"]["grouped_placement"][0]["branch"], "CSE"
        )
        with Session(self.engine) as db:
            self.assertEqual(
                db.scalar(
                    select(func.count()).select_from(
                        ApprovedAnalyticalRequirement
                    )
                ),
                1,
            )
            actions = set(
                db.scalars(select(AuditLog.action)).all()
            )
            persisted = db.scalars(select(AnalyticsResult)).all()
        self.assertEqual(len(persisted), 1)
        self.assertEqual(
            persisted[0].analysis_type,
            "approved_requirement:placement_rate",
        )
        self.assertEqual(persisted[0].results["accepted_record_count"], 1)
        self.assertIn("analytical_requirement.submitted", actions)
        self.assertIn("analytical_requirement.approved", actions)
        self.assertIn("analytical_requirement.executed", actions)

    def test_only_reviewers_can_approve_and_unclear_configs_cannot_be_approved(self):
        submitted = self.client.post(
            "/api/requirements",
            headers={"X-CSRF-Token": "test"},
            json={
                "title": "Needs review",
                "request_text": "Show placement rate for cohort 2025",
            },
        )
        requirement_id = submitted.json()["id"]
        forbidden = self.client.post(
            f"/api/requirements/{requirement_id}/decision",
            headers={"X-CSRF-Token": "test"},
            json={"decision": "approve"},
        )
        self.assertEqual(forbidden.status_code, 403)

        self.identity = self._identity(
            self.reviewer_id, "authorized_reviewer"
        )
        with Session(self.engine) as db:
            requirement = db.get(
                ApprovedAnalyticalRequirement, uuid.UUID(requirement_id)
            )
            requirement.specification = {
                **requirement.specification,
                "needs_clarification": True,
            }
            db.commit()
        conflict = self.client.post(
            f"/api/requirements/{requirement_id}/decision",
            headers={"X-CSRF-Token": "test"},
            json={"decision": "approve"},
        )
        self.assertEqual(conflict.status_code, 409)

    def test_new_submission_increments_configuration_version(self):
        first = self.client.post(
            "/api/requirements",
            headers={"X-CSRF-Token": "test"},
            json={"title": "Repeated", "request_text": "Compare branches"},
        )
        second = self.client.post(
            "/api/requirements",
            headers={"X-CSRF-Token": "test"},
            json={"title": "Repeated", "request_text": "Compare branches"},
        )
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 201)
        self.assertEqual(second.json()["version"], 2)

    def test_requirements_are_not_visible_to_users_without_requirement_roles(self):
        self.identity = self._identity(self.staff_id, "administrator")

        response = self.client.get("/api/requirements")

        self.assertEqual(response.status_code, 403)


if __name__ == "__main__":
    unittest.main()
