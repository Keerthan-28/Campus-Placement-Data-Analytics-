import unittest
import uuid
from types import SimpleNamespace

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.auth_dependencies import get_current_session, require_csrf
from app.database import get_db_session
from app.main import app
from app.models import (
    AuditLog,
    Base,
    ImportedPlacementRecord,
    ModelVersion,
    PlacementPrediction,
    Student,
    UploadedFile,
    User,
)
from app.predictions_api import get_model_service


class FakeModelService:
    def __init__(self, classifier_id, regressor_id):
        self.classifier_id = classifier_id
        self.regressor_id = regressor_id

    def predict_placement(self, _features, grading_scale):
        return {
            "model_version_id": str(self.classifier_id),
            "grading_scale": grading_scale,
            "predicted_placement": True,
            "placement_probability": 0.75,
            "probabilities": {"Placed": 0.75, "Not Placed": 0.25},
        }

    def predict_salary(self, _features, grading_scale, salary_unit):
        return {
            "model_version_id": str(self.regressor_id),
            "grading_scale": grading_scale,
            "salary_unit": salary_unit,
            "estimated_annual_salary": 500000.0,
        }


class PredictionApiTests(unittest.TestCase):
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
        self.user_id = uuid.uuid4()
        self.student_id = uuid.uuid4()
        self.classifier_id = uuid.uuid4()
        self.regressor_id = uuid.uuid4()
        with Session(self.engine) as session:
            session.add(
                User(
                    id=self.user_id,
                    email=f"{uuid.uuid4()}@example.edu",
                    password_hash="test-hash",
                    full_name="Placement Officer",
                )
            )
            session.add_all(
                [
                    ModelVersion(
                        id=self.classifier_id,
                        model_name="placement_classifier__10_point",
                        version="classifier-v1",
                        algorithm="RandomForestClassifier",
                        metrics={},
                    ),
                    ModelVersion(
                        id=self.regressor_id,
                        model_name="salary_regressor__10_point__inr_year",
                        version="regressor-v1",
                        algorithm="RandomForestRegressor",
                        metrics={},
                    ),
                ]
            )
            student = Student(
                id=self.student_id,
                student_number="PRIVATE-TEST-ID",
                full_name="Private Test Student",
            )
            session.add(student)
            session.flush()
            upload = UploadedFile(
                owner_user_id=self.user_id,
                original_filename="records.csv",
                storage_key=f"test/{uuid.uuid4()}",
                sha256=uuid.uuid4().hex.ljust(64, "0"),
                size_bytes=1,
            )
            session.add(upload)
            session.flush()
            session.add(
                ImportedPlacementRecord(
                    uploaded_file_id=upload.id,
                    student_id=student.id,
                    student_number=student.student_number,
                    source_sheet="CSV",
                    source_row_number=2,
                    classification="valid",
                    raw_data={},
                    normalized_data={
                        "cgpa": 8.0,
                        "grading_scale": "10-point",
                        "internship_count": 2,
                        "skills": ["Python"],
                        "branch": "CSE",
                        "placement_status": "Placed",
                        "annual_salary": 400000,
                        "annual_salary_unit": "INR/year",
                    },
                )
            )
            session.commit()

        self.identity = SimpleNamespace(
            user_id=self.user_id,
            role_names=frozenset({"placement_staff"}),
        )
        self.fake_service = FakeModelService(
            self.classifier_id, self.regressor_id
        )

        def db_session():
            with Session(self.engine) as session:
                yield session

        app.dependency_overrides[get_db_session] = db_session
        app.dependency_overrides[get_current_session] = lambda: self.identity
        app.dependency_overrides[require_csrf] = lambda: self.identity
        app.dependency_overrides[get_model_service] = lambda: self.fake_service
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        app.dependency_overrides.clear()
        self.engine.dispose()

    def test_staff_prediction_is_persisted_idempotently_without_student_pii(self):
        response = self.client.post(
            f"/api/predictions/students/{self.student_id}",
            json={"salary_unit": "INR/year"},
        )
        repeated = self.client.post(
            "/api/predictions/students/private-test-id",
            json={"salary_unit": "INR/year"},
        )
        summary = self.client.get("/api/predictions/summary")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(repeated.status_code, 200)
        self.assertEqual(summary.status_code, 200)
        result = response.json()
        self.assertTrue(result["predicted_placement"])
        self.assertEqual(result["placement_probability"], 0.75)
        self.assertEqual(result["estimated_annual_salary"], 500000.0)
        self.assertNotIn("student_number", result)
        self.assertNotIn("full_name", result)
        self.assertEqual(
            result["placement_prediction_id"],
            repeated.json()["placement_prediction_id"],
        )
        self.assertEqual(summary.json()["prediction_count"], 1)
        self.assertEqual(summary.json()["predicted_placed_count"], 1)
        self.assertEqual(summary.json()["predicted_not_placed_count"], 0)
        self.assertEqual(summary.json()["mean_placement_probability"], 0.75)
        with Session(self.engine) as session:
            self.assertEqual(
                session.scalar(
                    select(func.count()).select_from(PlacementPrediction)
                ),
                2,
            )
            self.assertEqual(
                session.scalar(select(func.count()).select_from(AuditLog)),
                2,
            )

    def test_reviewer_is_rejected_by_prediction_permission(self):
        self.identity = SimpleNamespace(
            user_id=self.user_id,
            role_names=frozenset({"authorized_reviewer"}),
        )
        response = self.client.post(
            "/api/predictions/students/private-test-id",
            json={},
        )

        self.assertEqual(response.status_code, 403)
        with Session(self.engine) as session:
            self.assertEqual(
                session.scalar(
                    select(func.count()).select_from(PlacementPrediction)
                ),
                0,
            )


if __name__ == "__main__":
    unittest.main()
