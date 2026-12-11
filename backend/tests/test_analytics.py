import unittest
import uuid
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.analytics import PlacementAnalyticsService
from app.analytics_api import get_analytics_service
from app.auth_dependencies import AuthenticatedSession, get_current_session, require_csrf
from app.database import get_db_session
from app.llm_service import (
    ApprovedToolName,
    RequirementUnderstanding,
    get_llm_service,
)
from app.main import app
from app.models import (
    Base,
    DashboardSnapshot,
    ImportedPlacementRecord,
    UploadedFile,
    User,
)


class FakeAnalyticsLLM:
    def understand_requirement(self, _request_text):
        return RequirementUnderstanding(
            supported=True, analysis_type="placement_rate", needs_clarification=False,
            group_by=["branch"],
            filters=[{"field": "branch", "operator": "equals", "value": "CSE"}],
            interpretation="The request asks for placement rates.",
        )


class AnalyticsTests(unittest.TestCase):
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
            db.flush()
            self.owner_id = user.id
            now = datetime.now(timezone.utc)
            self.old_upload_id = self._add_upload(
                db, "old.csv", now - timedelta(days=1)
            )
            self.new_upload_id = self._add_upload(db, "new.csv", now)
            self._add_record(
                db,
                self.old_upload_id,
                " s-001 ",
                1,
                {
                    "cohort": "2025",
                    "branch": "CSE",
                    "cgpa": 3.5,
                    "grading_scale": "4-point",
                    "internship_count": 2,
                    "skills": ["Python", "SQL"],
                    "placement_status": "Placed",
                    "annual_salary": 100000,
                    "annual_salary_unit": "INR/year",
                },
            )
            self._add_record(
                db,
                self.old_upload_id,
                "S-002",
                2,
                {
                    "cohort": "2025",
                    "branch": "ECE",
                    "cgpa": 8,
                    "grading_scale": "10-point",
                    "internship_count": 0,
                    "skills": ["Python"],
                    "placement_status": "Not Placed",
                    "annual_salary": 60000,
                    "annual_salary_unit": "INR/year",
                },
            )
            self._add_record(
                db,
                self.new_upload_id,
                "S-001",
                1,
                {
                    "cohort": "2025",
                    "branch": "CSE",
                    "cgpa": 3.8,
                    "grading_scale": "4-point",
                    "internship_count": 3,
                    "skills": ["Python", "AI"],
                    "placement_status": "Not Placed",
                    "annual_salary": 120000,
                    "annual_salary_unit": "INR/year",
                },
            )
            self._add_record(
                db,
                self.new_upload_id,
                "S-003",
                2,
                {"placement_status": "Placed"},
                classification="invalid",
            )
            db.commit()
        self.service = PlacementAnalyticsService(self.engine)
        self._api_client_setup()

    def tearDown(self):
        self.client.close()
        app.dependency_overrides.clear()
        self.engine.dispose()

    def _add_upload(self, db, filename, uploaded_at):
        upload = UploadedFile(
            owner_user_id=self.owner_id,
            original_filename=filename,
            storage_key=f"test/{uuid.uuid4()}",
            sha256=uuid.uuid4().hex.ljust(64, "0"),
            size_bytes=1,
            uploaded_at=uploaded_at,
        )
        db.add(upload)
        db.flush()
        return upload.id

    def _add_record(
        self,
        db,
        upload_id,
        student_number,
        row_number,
        normalized_data,
        classification="valid",
    ):
        db.add(
            ImportedPlacementRecord(
                uploaded_file_id=upload_id,
                student_number=student_number,
                source_sheet="CSV",
                source_row_number=row_number,
                classification=classification,
                raw_data={},
                normalized_data=normalized_data,
                validation_reasons=[],
            )
        )

    def _api_client_setup(self):
        self.identity_role = "placement_staff"
        self.identity = AuthenticatedSession(
            user=User(
                id=self.owner_id,
                email="placement@example.edu",
                password_hash="test-hash",
                full_name="Placement Officer",
            ),
            session=None,
            raw_token="test-token",
            role_names=frozenset({self.identity_role}),
        )

        def identity_override():
            return self.identity

        def db_override():
            with Session(self.engine) as db:
                yield db

        app.dependency_overrides[get_current_session] = identity_override
        app.dependency_overrides[require_csrf] = identity_override
        app.dependency_overrides[get_db_session] = db_override
        app.dependency_overrides[get_analytics_service] = lambda: self.service
        app.dependency_overrides[get_llm_service] = lambda: FakeAnalyticsLLM()
        self.client = TestClient(app, base_url="https://testserver")

    def test_summary_deduplicates_students_and_separates_units_and_scales(self):
        statements = []

        def record_statement(_connection, _cursor, statement, _params, _context, _many):
            statements.append(statement.lstrip().split(" ", 1)[0].upper())

        event.listen(self.engine, "before_cursor_execute", record_statement)
        result = self.service.summarize()
        event.remove(self.engine, "before_cursor_execute", record_statement)

        self.assertEqual(result["accepted_record_count"], 2)
        self.assertEqual(result["unique_student_count"], 2)
        self.assertEqual(result["placement_counts"], {"Placed": 0, "Not Placed": 2})
        self.assertEqual(result["placement_percentage"], 0.0)
        self.assertEqual(result["salary_statistics"]["INR/year"]["count"], 2)
        self.assertEqual(result["salary_statistics"]["INR/year"]["mean"], 90000.0)
        self.assertEqual(result["cgpa_statistics_by_grading_scale"]["4-point"]["mean"], 3.8)
        self.assertEqual(result["internship_statistics"]["mean"], 1.5)
        self.assertEqual(result["skill_frequency"][0], {"skill": "Python", "student_count": 2})
        self.assertTrue(statements)
        self.assertEqual(set(statements), {"SELECT"})

    def test_upload_scope_and_empty_dataset(self):
        scoped = self.service.summarize(self.old_upload_id)
        empty = self.service.summarize(uuid.uuid4())

        self.assertEqual(scoped["accepted_record_count"], 2)
        self.assertEqual(scoped["placement_percentage"], 50.0)
        self.assertEqual(empty["accepted_record_count"], 0)
        self.assertIsNone(empty["placement_percentage"])
        self.assertEqual(empty["salary_statistics"], {})
        self.assertEqual(empty["internship_statistics"]["count"], 0)

    def test_internship_indicators_are_available_without_numeric_counts(self):
        with Session(self.engine) as db:
            rows = db.scalars(select(ImportedPlacementRecord).where(
                ImportedPlacementRecord.uploaded_file_id == self.old_upload_id
            ).order_by(ImportedPlacementRecord.source_row_number)).all()
            for row, value in zip(rows, (" Yes ", "No")):
                row.normalized_data = {**row.normalized_data, "internship_count": None}
                row.raw_data = {"columns": [{"column_name": "Internship", "value": value}]}
            db.commit()

        stats = self.service.summarize(self.old_upload_id)["internship_statistics"]
        self.assertTrue(stats["available"])
        self.assertEqual(stats["count"], 0)
        self.assertIsNone(stats["mean"])
        self.assertEqual(stats["participation"], {
            "with_internship": 1, "without_internship": 1, "unknown": 0,
        })
        filtered = self.service.summarize(self.old_upload_id, filters={"branch": "CSE"})
        self.assertEqual(filtered["internship_statistics"]["participation"]["without_internship"], 0)

    def test_numeric_legacy_skills_are_unavailable(self):
        with Session(self.engine) as db:
            rows = db.scalars(select(ImportedPlacementRecord).where(
                ImportedPlacementRecord.uploaded_file_id == self.old_upload_id
            )).all()
            for row in rows:
                row.normalized_data = {**row.normalized_data, "skills": ["2", "0"]}
            db.commit()
        summary = self.service.summarize(self.old_upload_id)
        self.assertFalse(summary["skills_available"])
        self.assertEqual(summary["skill_frequency"], [])

    def test_summary_filters_apply_to_all_outputs_but_keep_full_filter_options(self):
        filtered = self.service.summarize(
            filters={"branch": "CSE", "cohort": "2025"}
        )

        self.assertEqual(filtered["accepted_record_count"], 1)
        self.assertEqual(filtered["placement_counts"], {"Placed": 0, "Not Placed": 1})
        self.assertEqual(filtered["salary_statistics"]["INR/year"]["count"], 1)
        self.assertEqual(filtered["filter_options"]["branch"], ["CSE", "ECE"])
        self.assertEqual(filtered["filter_options"]["cohort"], ["2025"])

    def test_approved_analysis_filters_are_bounded_and_applied(self):
        result = self.service.execute_tool(
            ApprovedToolName.PLACEMENT_RATE_SUMMARY,
            group_by=("branch",),
            filters=[
                {
                    "field": "cohort",
                    "operator": "in",
                    "value": ["2025"],
                }
            ],
        )

        self.assertEqual(result["accepted_record_count"], 2)
        self.assertEqual(len(result["results"]["grouped_placement"]), 2)
        with self.assertRaises(ValueError):
            self.service.execute_tool(
                ApprovedToolName.PLACEMENT_RATE_SUMMARY,
                filters=[
                    {
                        "field": "student_number",
                        "operator": "equals",
                        "value": "S-001",
                    }
                ],
            )

    def test_approved_tool_executes_only_aggregate_results(self):
        result = self.service.execute_tool(
            ApprovedToolName.PLACEMENT_RATE_SUMMARY,
            group_by=("branch",),
        )

        self.assertEqual(
            result["tool_name"],
            ApprovedToolName.PLACEMENT_RATE_SUMMARY.value,
        )
        self.assertEqual(result["accepted_record_count"], 2)
        self.assertEqual(len(result["results"]["grouped_placement"]), 2)
        self.assertNotIn("student_number", str(result))

    def test_authenticated_summary_and_llm_selected_tool(self):
        summary = self.client.get("/api/analytics/summary")
        query = self.client.post(
            "/api/analytics/query",
            headers={"X-CSRF-Token": "test"},
            json={"request_text": "Show placement rate by branch"},
        )

        self.assertEqual(summary.status_code, 200)
        self.assertEqual(summary.json()["unique_student_count"], 2)
        self.assertEqual(query.status_code, 200)
        self.assertEqual(query.json()["result"]["accepted_record_count"], 1)
        self.assertEqual(
            query.json()["selection"]["tool_name"],
            "placement_rate_summary",
        )

    def test_latest_ai_insight_endpoint_returns_dashboard_snapshot_output(self):
        with Session(self.engine) as session:
            session.add(
                DashboardSnapshot(
                    name="test snapshot",
                    owner_user_id=self.owner_id,
                    filters={},
                    snapshot_data={
                        "ai_insights": {
                            "explanation": "Verified placement result.",
                            "caveats": ["Limited accepted records."],
                            "source": "deterministic_fallback",
                            "verification": "fact_selection_v1",
                        }
                    },
                )
            )
            session.commit()

        response = self.client.get("/api/analytics/insights")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["insights"]["explanation"],
            "Verified placement result.",
        )
        self.assertEqual(
            response.json()["insights"]["source"],
            "deterministic_fallback",
        )

    def test_scoped_summary_requires_upload_ownership(self):
        own_summary = self.client.get(
            "/api/analytics/summary",
            params={"uploaded_file_id": str(self.old_upload_id)},
        )
        self.identity = AuthenticatedSession(
            user=User(
                id=uuid.uuid4(),
                email="other@example.edu",
                password_hash="test-hash",
                full_name="Other Officer",
            ),
            session=None,
            raw_token="test-token",
            role_names=frozenset({"placement_staff"}),
        )
        other_summary = self.client.get(
            "/api/analytics/summary",
            params={"uploaded_file_id": str(self.old_upload_id)},
        )

        self.assertEqual(own_summary.status_code, 200)
        self.assertEqual(other_summary.status_code, 404)

    def test_unauthenticated_summary_and_blank_natural_language_are_rejected(self):
        app.dependency_overrides.pop(get_current_session)
        unauthenticated = self.client.get("/api/analytics/summary")
        app.dependency_overrides[get_current_session] = lambda: self.identity
        blank_query = self.client.post(
            "/api/analytics/query",
            headers={"X-CSRF-Token": "test"},
            json={"request_text": "   "},
        )

        self.assertEqual(unauthenticated.status_code, 401)
        self.assertEqual(blank_query.status_code, 422)

    def test_empty_dataset_marks_internships_and_skills_unavailable(self):
        empty = self.service.summarize(uuid.uuid4())
        self.assertFalse(empty["internship_statistics"]["available"])
        self.assertFalse(empty["skills_available"])
        self.assertEqual(
            empty["unavailable_attributes"],
            ["internship_count", "skills"],
        )
        tool_result = self.service.execute_tool(
            ApprovedToolName.SKILL_FREQUENCY_SUMMARY
        )
        self.assertTrue(tool_result["results"]["skills_available"])

    def test_non_dashboard_role_is_rejected(self):
        self.identity_role = "administrator"
        self.identity = AuthenticatedSession(
            user=self.identity.user,
            session=None,
            raw_token="test-token",
            role_names=frozenset({"administrator"}),
        )

        response = self.client.get("/api/analytics/summary")

        self.assertEqual(response.status_code, 403)


if __name__ == "__main__":
    unittest.main()
