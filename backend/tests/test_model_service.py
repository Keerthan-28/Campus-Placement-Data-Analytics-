import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.model_service import (
    MIN_CLASSIFICATION_ROWS,
    MIN_REGRESSION_ROWS,
    ModelArtifactError,
    PlacementModelService,
)
from app.models import (
    Base,
    ImportedPlacementRecord,
    ModelVersion,
    UploadedFile,
    WorkflowExecution,
)


class PlacementModelServiceTests(unittest.TestCase):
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
        self.temp_dir = tempfile.TemporaryDirectory()
        self.service = PlacementModelService(
            self.engine, Path(self.temp_dir.name)
        )
        self.upload_ids = []

    def tearDown(self):
        self.engine.dispose()
        self.temp_dir.cleanup()

    def _add_upload(self, session, offset=0):
        upload = UploadedFile(
            original_filename=f"training-{offset}.csv",
            storage_key=f"test/{uuid.uuid4()}",
            sha256=uuid.uuid4().hex.ljust(64, "0"),
            size_bytes=1,
            uploaded_at=datetime.now(timezone.utc)
            + timedelta(seconds=offset),
        )
        session.add(upload)
        session.flush()
        self.upload_ids.append(upload.id)
        return upload

    @staticmethod
    def _record(index, *, placement_status=None):
        placed = placement_status or ("Placed" if index % 2 == 0 else "Not Placed")
        return {
            "cgpa": 6.0 + (index % 40) / 10,
            "grading_scale": "10-point",
            "internship_count": index % 4,
            "skills": ["python", "sql"] if index % 2 == 0 else ["java"],
            "branch": "CSE" if index % 3 else "ECE",
            "placement_status": placed,
            "annual_salary": (
                300000 + index * 1000 if placed == "Placed" else None
            ),
            "annual_salary_unit": (
                "INR/year" if placed == "Placed" else None
            ),
        }

    def _insert_records(self, count):
        with Session(self.engine) as session:
            upload = self._add_upload(session)
            for index in range(count):
                session.add(
                    ImportedPlacementRecord(
                        uploaded_file_id=upload.id,
                        student_number=f"TEST-{index:04}",
                        source_sheet="CSV",
                        source_row_number=index + 1,
                        classification="valid",
                        raw_data={},
                        normalized_data=self._record(index),
                    )
                )
            session.commit()

    def test_trains_and_persists_leakage_free_classifier_and_regressor(self):
        count = max(MIN_CLASSIFICATION_ROWS, MIN_REGRESSION_ROWS * 2)
        self._insert_records(count)

        result = self.service.train_models()

        self.assertEqual(result["status"], "completed")
        classifier = result["classifier_models"][0]
        regressor = result["salary_models"][0]
        self.assertEqual(classifier["status"], "completed")
        self.assertEqual(regressor["status"], "completed")
        classifier_metrics = classifier["model"]["metrics"]
        salary_metrics = regressor["model"]["metrics"]
        self.assertEqual(
            classifier_metrics["training_data_count"]
            + classifier_metrics["held_out_test_count"],
            count,
        )
        self.assertEqual(
            salary_metrics["training_data_count"]
            + salary_metrics["held_out_test_count"],
            count // 2,
        )
        self.assertEqual(
            len(classifier_metrics["grouped_permutation_importance"]),
            4,
        )
        self.assertEqual(
            len(salary_metrics["grouped_permutation_importance"]),
            4,
        )
        self.assertEqual(
            classifier_metrics["confusion_matrix"]["labels"],
            ["Not Placed", "Placed"],
        )
        self.assertNotIn("student_number", str(result))
        with Session(self.engine) as session:
            self.assertEqual(
                session.scalar(select(func.count()).select_from(ModelVersion)),
                2,
            )
            classifier_model = session.scalar(
                select(ModelVersion).where(
                    ModelVersion.model_name
                    == "placement_classifier__10_point"
                )
            )
            classifier_artifact_uri = classifier_model.artifact_uri
            for model in session.scalars(select(ModelVersion)).all():
                artifact = Path(self.temp_dir.name) / model.artifact_uri
                self.assertTrue(artifact.is_file())
                self.assertTrue(model.metrics["artifact_sha256"])

        placement = self.service.predict_placement(
            {
                "cgpa": 8.0,
                "internship_count": 2,
                "skills": ["Python"],
                "branch": "CSE",
            },
            "10-point",
        )
        salary = self.service.predict_salary(
            {
                "cgpa": 8.0,
                "internship_count": 2,
                "skills": ["Python"],
                "branch": "CSE",
            },
            "10-point",
            "INR/year",
        )
        self.assertAlmostEqual(
            sum(placement["probabilities"].values()), 1.0, places=5
        )
        self.assertGreaterEqual(placement["placement_probability"], 0)
        self.assertLessEqual(placement["placement_probability"], 1)
        self.assertGreater(salary["estimated_annual_salary"], 0)

        with patch(
            "app.model_service.build_feature_pipeline",
            side_effect=AssertionError("Unchanged training data must not retrain"),
        ):
            repeated = self.service.train_models()
        self.assertEqual(repeated["status"], "completed")
        with Session(self.engine) as session:
            self.assertEqual(
                session.scalar(select(func.count()).select_from(ModelVersion)),
                2,
            )
        (Path(self.temp_dir.name) / classifier_artifact_uri).write_bytes(
            b"tampered"
        )
        with self.assertRaises(ModelArtifactError):
            self.service.predict_placement(
                {
                    "cgpa": 8.0,
                    "internship_count": 2,
                    "skills": ["Python"],
                    "branch": "CSE",
                },
                "10-point",
            )

    def test_duplicate_students_across_uploads_are_counted_once(self):
        with Session(self.engine) as session:
            first = self._add_upload(session, 0)
            second = self._add_upload(session, 1)
            for upload, row_number, placement_status in (
                (first, 1, "Not Placed"),
                (second, 1, "Placed"),
            ):
                session.add(
                    ImportedPlacementRecord(
                        uploaded_file_id=upload.id,
                        student_number="REPEATED-1",
                        source_sheet="CSV",
                        source_row_number=row_number,
                        classification="valid",
                        raw_data={},
                        normalized_data=self._record(
                            row_number, placement_status=placement_status
                        ),
                    )
                )
            session.commit()

        records = self.service._load_training_records()

        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["placement_status"], "Placed")

    def test_insufficient_labeled_data_creates_no_model_or_artifact(self):
        self._insert_records(MIN_CLASSIFICATION_ROWS - 1)

        result = self.service.train_models()

        self.assertEqual(result["status"], "insufficient_training_data")
        self.assertTrue(
            all(
                model["status"] == "insufficient_training_data"
                for model in result["classifier_models"]
            )
        )
        with Session(self.engine) as session:
            self.assertEqual(
                session.scalar(select(func.count()).select_from(ModelVersion)),
                0,
            )

    def test_missing_features_are_recorded_without_inventing_values(self):
        with Session(self.engine) as session:
            upload = self._add_upload(session)
            for index in range(24):
                data = self._record(index)
                data["branch"] = None
                data["skills"] = None
                session.add(
                    ImportedPlacementRecord(
                        uploaded_file_id=upload.id,
                        student_number=f"INCOMPLETE-{index:04}",
                        source_sheet="CSV",
                        source_row_number=index + 1,
                        classification="valid",
                        raw_data={},
                        normalized_data=data,
                    )
                )
            session.commit()

        result = self.service.train_models()

        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["missing_attributes"], ["branch", "skills"])
        metrics = result["classifier_models"][0]["model"]["metrics"]
        self.assertEqual(
            metrics["missing_feature_attributes"], ["branch", "skills"]
        )

    def test_unknown_grading_scale_does_not_create_a_model(self):
        with Session(self.engine) as session:
            upload = self._add_upload(session)
            for index in range(MIN_CLASSIFICATION_ROWS):
                data = self._record(index)
                data["grading_scale"] = None
                session.add(
                    ImportedPlacementRecord(
                        uploaded_file_id=upload.id,
                        student_number=f"UNSCALED-{index:04}",
                        source_sheet="CSV",
                        source_row_number=index + 1,
                        classification="valid",
                        raw_data={},
                        normalized_data=data,
                    )
                )
            session.commit()

        result = self.service.train_models()

        self.assertEqual(result["status"], "insufficient_training_data")
        self.assertEqual(result["missing_attributes"], ["grading_scale"])
        self.assertEqual(result["classifier_models"], [])
        with Session(self.engine) as session:
            self.assertEqual(
                session.scalar(select(func.count()).select_from(ModelVersion)),
                0,
            )

    def test_configurable_preplacement_features_cv_baselines_and_independent_test_set(
        self,
    ):
        with Session(self.engine) as session:
            upload = self._add_upload(session)
            for index in range(44):
                placed = "Placed" if index % 2 == 0 else "Not Placed"
                ssc_p = 80.0 + (index % 10) if placed == "Placed" else 52.0 + (index % 10)
                raw_data = {
                    "columns": [
                        {"column_index": 0, "column_name": "ssc_p", "value": str(ssc_p)},
                        {"column_index": 1, "column_name": "hsc_p", "value": str(ssc_p - 2)},
                        {"column_index": 2, "column_name": "degree_p", "value": str(ssc_p - 4)},
                        {"column_index": 3, "column_name": "mba_p", "value": "64.0"},
                        {"column_index": 4, "column_name": "etest_p", "value": "70.0"},
                        {"column_index": 5, "column_name": "workex", "value": "Yes" if placed == "Placed" else "No"},
                        {"column_index": 6, "column_name": "degree_t", "value": "Sci&Tech"},
                        {"column_index": 7, "column_name": "specialisation", "value": "Mkt&Fin"},
                    ]
                }
                session.add(
                    ImportedPlacementRecord(
                        uploaded_file_id=upload.id,
                        student_number=f"EXT-{index:04}",
                        source_sheet="CSV",
                        source_row_number=index + 1,
                        classification="valid",
                        raw_data=raw_data,
                        normalized_data={
                            "cgpa": 64.0,
                            "grading_scale": "percentage",
                            "internship_count": None,
                            "skills": None,
                            "branch": "Sci&Tech",
                            "placement_status": placed,
                            "annual_salary": 350000 + index * 2000 if placed == "Placed" else None,
                            "annual_salary_unit": "INR/year" if placed == "Placed" else None,
                        },
                    )
                )
            session.commit()

        configured = PlacementModelService(
            self.engine,
            Path(self.temp_dir.name),
            extra_features=("ssc_p", "hsc_p", "workex"),
        )
        result = configured.train_models()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(
            result["active_features"],
            ["cgpa", "internship_count", "skills", "branch", "ssc_p", "hsc_p", "workex"],
        )
        cls_metrics = result["classifier_models"][0]["model"]["metrics"]
        reg_metrics = result["salary_models"][0]["model"]["metrics"]
        self.assertEqual(cls_metrics["cross_validation"]["method"], "StratifiedKFold")
        self.assertIn("logistic_regression", cls_metrics["cross_validation"])
        self.assertIn("dummy_most_frequent", cls_metrics["baseline_comparison"]["held_out_test"])
        self.assertTrue(cls_metrics["baseline_comparison"]["held_out_test_independent"])
        self.assertEqual(reg_metrics["cross_validation"]["method"], "KFold")
        self.assertIn("ridge", reg_metrics["cross_validation"])
        self.assertIn("dummy_median", reg_metrics["baseline_comparison"]["held_out_test"])
        self.assertGreaterEqual(cls_metrics["accuracy"], 0.9)

    def test_distinguishes_missing_vs_zero_internships_and_no_skills_in_ml(self):
        with Session(self.engine) as session:
            upload = self._add_upload(session)
            for index in range(24):
                data = self._record(index)
                data["internship_count"] = 0
                data["skills"] = []
                session.add(
                    ImportedPlacementRecord(
                        uploaded_file_id=upload.id,
                        student_number=f"ZERO-{index:04}",
                        source_sheet="CSV",
                        source_row_number=index + 1,
                        classification="valid",
                        raw_data={},
                        normalized_data=data,
                    )
                )
            session.commit()

        result = self.service.train_models()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["missing_attributes"], [])

    def test_prevents_duplicate_canonical_and_extra_features_from_same_source_column(self):
        with Session(self.engine) as session:
            upload = self._add_upload(session)
            wf = WorkflowExecution(
                uploaded_file_id=upload.id,
                workflow_name="test",
                status="completed",
                column_mappings={
                    "ssc_p": 0,
                    "etest_p": 1,
                    "cgpa": 2,
                    "branch": 3,
                    "specialisation": 4,
                    "placement_status": 5,
                    "annual_salary": 6,
                },
            )
            session.add(wf)
            for index in range(36):
                placed = "Placed" if index % 2 == 0 else "Not Placed"
                branch = ["Sci&Tech", "Comm&Mgmt", "Others"][index % 3]
                mba_p = round(58.0 + (index % 15), 2)
                ssc_p = round(82.0 + (index % 8), 2) if placed == "Placed" else round(50.0 + (index % 8), 2)
                raw_data = {
                    "columns": [
                        {"column_index": 0, "column_name": "ssc_p", "value": str(ssc_p)},
                        {"column_index": 1, "column_name": "etest_p", "value": str(65.0 + (index % 10))},
                        {"column_index": 2, "column_name": "mba_p", "value": str(mba_p)},
                        {"column_index": 3, "column_name": "degree_t", "value": branch},
                        {"column_index": 4, "column_name": "specialisation", "value": "Mkt&Fin" if index % 2 == 0 else "Mkt&HR"},
                    ]
                }
                session.add(
                    ImportedPlacementRecord(
                        uploaded_file_id=upload.id,
                        student_number=f"DEDUP-{index:04}",
                        source_sheet="CSV",
                        source_row_number=index + 1,
                        classification="valid",
                        raw_data=raw_data,
                        normalized_data={
                            "cgpa": mba_p,
                            "grading_scale": "percentage",
                            "internship_count": None,
                            "skills": None,
                            "branch": branch,
                            "placement_status": placed,
                            "annual_salary": 320000 + index * 2500 if placed == "Placed" else None,
                            "annual_salary_unit": "INR/year" if placed == "Placed" else None,
                        },
                    )
                )
            session.commit()

        configured = PlacementModelService(
            self.engine,
            Path(self.temp_dir.name),
            extra_features=(
                "ssc_p",
                "hsc_p",
                "degree_p",
                "mba_p",
                "etest_p",
                "workex",
                "degree_t",
                "specialisation",
            ),
        )
        result = configured.train_models()
        self.assertEqual(result["status"], "completed")
        self.assertNotIn("mba_p", result["active_features"])
        self.assertNotIn("degree_t", result["active_features"])
        self.assertEqual(
            result["active_features"],
            ["cgpa", "internship_count", "skills", "branch", "ssc_p", "etest_p", "specialisation"],
        )


if __name__ == "__main__":
    unittest.main()
