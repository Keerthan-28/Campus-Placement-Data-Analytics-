import io
import tempfile
import unittest
import uuid
from pathlib import Path

from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.agent_orchestrator import AgentOrchestrator
from app.data_ingestion import CANONICAL_FIELDS
from app.llm_service import (
    ApprovedWorkflowTool,
    ColumnMappingSuggestion,
    DatasetUnderstanding,
    ExplanationResponse,
    WorkflowExecutionPlan,
)
from app.models import (
    AnalyticsResult,
    ApprovedAnalyticalRequirement,
    Base,
    DashboardSnapshot,
    ImportedPlacementRecord,
    Student,
    UploadedFile,
    User,
    WorkflowExecution,
)
from app.upload_manager import UploadManager


class FakeWorkflowLLM:
    def understand_dataset(self, _inspection):
        return DatasetUnderstanding(
            dataset_type="placement_records",
            header_row_number=1,
            likely_fields=list(CANONICAL_FIELDS),
            explanation="The columns describe student placement outcomes.",
        )

    def create_execution_plan(self, _inspection, *, available_attributes):
        return WorkflowExecutionPlan(
            tools=[
                ApprovedWorkflowTool.SUGGEST_COLUMN_MAPPING,
                ApprovedWorkflowTool.PREPROCESS_DATASET,
                ApprovedWorkflowTool.VALIDATE_DATASET,
                ApprovedWorkflowTool.STORE_ACCEPTED_RECORDS,
            ],
            missing_attributes=["annual_salary"],
            requires_clarification=True,
            rationale="Map and validate the uploaded placement records.",
        )

    def suggest_column_mapping(self, _inspection, *, correction=None):
        return ColumnMappingSuggestion(
            mappings={"student_id": 0},
            ambiguous_fields=[],
            unmapped_fields=[
                field for field in CANONICAL_FIELDS if field != "student_id"
            ],
            confidence=0.5,
            rationale="Two identifier columns are plausible; reviewer confirmation is needed.",
        )

    def select_insight_facts(self, _facts):
        return [0]

    def generate_explanation(self, _aggregate_results):
        return ExplanationResponse(
            explanation="The accepted placement record is summarized.",
            caveats=["The available data is limited."],
        )


class AgentOrchestratorTests(unittest.TestCase):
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
        self.storage = Path(self.temp_dir.name)
        upload_manager = UploadManager(self.storage, max_upload_size_mb=1)
        with Session(self.engine) as session:
            upload = upload_manager.save_upload(
                io.BytesIO(
                    b"Student ID,Student Number,Cohort,Branch,CGPA,Grading Scale,"
                    b"Internship Count,Skills,Placement Status\n"
                    b"S-1,S-1,2025,CSE,8.5,10-point,1,Python;SQL,Placed\n"
                ),
                "placements.csv",
                self.owner_id,
                session,
            )
            self.upload_id = upload.id
            workflow = session.scalar(
                select(WorkflowExecution).where(
                    WorkflowExecution.uploaded_file_id == upload.id
                )
            )
            self.workflow_id = workflow.id

        self.orchestrator = AgentOrchestrator(
            MemorySaver(),
            engine=self.engine,
            storage_dir=self.storage,
            llm_service=FakeWorkflowLLM(),
        )

    def tearDown(self):
        self.engine.dispose()
        self.temp_dir.cleanup()

    def test_publishes_partial_results_and_revalidates_one_dataset_question(self):
        from openpyxl import Workbook

        workbook = Workbook()
        sheet = workbook.active
        sheet.append(["Student ID", "Placement Status", "CGPA", "Package LPA"])
        sheet["D1"].number_format = '"₹" #,##0.00'
        sheet.append(["S-201", "Placed", 8.4, 9.5])
        sheet.append(["S-202", "Not Placed", 7.2, None])
        sheet.append([None, "Placed", None, None])
        stream = io.BytesIO()
        workbook.save(stream)
        stream.seek(0)
        with Session(self.engine) as session:
            upload = UploadManager(self.storage, max_upload_size_mb=1).save_upload(
                stream, "units.xlsx", self.owner_id, session
            )
            workflow = session.scalar(select(WorkflowExecution).where(
                WorkflowExecution.uploaded_file_id == upload.id
            ))
            upload_id = upload.id
            config = self.orchestrator.config(workflow.id)
            initial = self.orchestrator.initial_state(workflow, upload)

        self.orchestrator.graph.invoke(initial, config)
        paused = self.orchestrator.graph.get_state(config)
        self.assertEqual(paused.next, ("human_clarification",))
        state = paused.values
        self.assertEqual(state["clarification_details"]["dataset_questions"], {"grading_scale": 2})
        self.assertEqual(state["accepted_record_count"], 2)
        self.assertEqual(state["rejected_record_count"], 1)
        self.assertEqual(state["analytics_results"]["placement_percentage"], 50.0)
        self.assertTrue(state["dashboard_snapshot_id"])

        self.orchestrator.graph.invoke(
            Command(resume={"action": "dataset_units_resolved", "grading_scale": "10-point"}),
            config,
        )
        final = self.orchestrator.graph.get_state(config)
        self.assertFalse(final.next)
        self.assertEqual(final.values["dashboard_snapshot_id"], state["dashboard_snapshot_id"])
        with Session(self.engine) as session:
            rows = session.scalars(select(ImportedPlacementRecord).where(
                ImportedPlacementRecord.uploaded_file_id == upload_id
            )).all()
            self.assertEqual(len(rows), 3)
            placed = next(row.normalized_data for row in rows if row.student_number == "S-201")
            self.assertEqual(placed["cgpa"], 8.4)
            self.assertEqual(placed["annual_salary"], 950000.0)
            self.assertEqual(placed["annual_salary_unit"], "INR/year")

    def test_graph_pauses_for_mapping_then_resumes_and_stores_records(self):
        with Session(self.engine) as session:
            workflow = session.get(WorkflowExecution, self.workflow_id)
            upload = session.get(UploadedFile, self.upload_id)
            initial = self.orchestrator.initial_state(workflow, upload)

        config = self.orchestrator.config(self.workflow_id)
        self.orchestrator.graph.invoke(initial, config)

        paused = self.orchestrator.graph.get_state(config)
        self.assertIn("human_clarification", paused.next)
        self.assertEqual(
            paused.values["clarification_details"]["pending_fields"],
            ["student_id"],
        )

        result = self.orchestrator.graph.invoke(
            Command(
                resume={
                    "action": "mapping_resolved",
                    "column_mappings": {"student_id": 0},
                }
            ),
            config,
        )
        final = self.orchestrator.graph.get_state(config)
        state = dict(final.values or result)

        self.assertEqual(state["execution_status"], "running")
        self.assertEqual(state["accepted_record_count"], 1)
        self.assertEqual(state["rejected_record_count"], 0)
        self.assertEqual(state["stage_statuses"]["sql_analytics"], "completed")
        self.assertEqual(
            state["analytics_results"]["accepted_record_count"],
            1,
        )
        self.assertEqual(
            state["stage_statuses"]["dashboard_publication"],
            "completed",
        )
        self.orchestrator._publish_dashboard(state)
        with Session(self.engine) as session:
            self.assertEqual(
                session.scalar(
                    select(func.count()).select_from(DashboardSnapshot)
                ),
                1,
            )
        self.orchestrator.finalize(state)

        with Session(self.engine) as session:
            self.assertEqual(
                session.scalar(select(func.count()).select_from(Student)),
                1,
            )
            self.assertEqual(
                session.scalar(
                    select(func.count()).select_from(ImportedPlacementRecord)
                ),
                1,
            )
            analytics_result = session.scalar(
                select(AnalyticsResult).where(
                    AnalyticsResult.uploaded_file_id == self.upload_id
                )
            )
            self.assertIsNotNone(analytics_result)
            self.assertEqual(
                analytics_result.results["accepted_record_count"],
                1,
            )
            dashboard_snapshot = session.scalar(
                select(DashboardSnapshot)
            )
            self.assertIsNotNone(dashboard_snapshot)
            self.assertEqual(
                dashboard_snapshot.snapshot_data["ai_insights"]["source"],
                "local_llm",
            )
            workflow = session.get(WorkflowExecution, self.workflow_id)
            self.assertEqual(
                workflow.status,
                "completed_with_unavailable_stages",
            )

    def test_approved_requirements_execute_automatically_with_filters_and_idempotency(
        self,
    ):
        upload_manager = UploadManager(self.storage, max_upload_size_mb=1)
        with Session(self.engine) as session:
            approved_req = ApprovedAnalyticalRequirement(
                title="Cohort 2025 placement rate",
                version=1,
                request_text="Show placement rate by branch for cohort 2025",
                specification={
                    "supported": True,
                    "analysis_type": "placement_rate",
                    "group_by": ["branch"],
                    "filters": [
                        {
                            "field": "cohort",
                            "operator": "equals",
                            "value": "2025",
                        }
                    ],
                    "needs_clarification": False,
                    "clarification_questions": [],
                    "interpretation": "Placement rate by branch for cohort 2025.",
                },
                status="approved",
                created_by_user_id=self.owner_id,
                approved_by_user_id=self.owner_id,
            )
            pending_req = ApprovedAnalyticalRequirement(
                title="Pending analysis",
                version=1,
                request_text="Compare cohorts",
                specification={
                    "supported": True,
                    "analysis_type": "cohort_comparison",
                    "group_by": ["cohort"],
                    "filters": [],
                    "needs_clarification": False,
                    "clarification_questions": [],
                    "interpretation": "Compare cohorts.",
                },
                status="pending",
                created_by_user_id=self.owner_id,
            )
            rejected_req = ApprovedAnalyticalRequirement(
                title="Rejected analysis",
                version=1,
                request_text="Compare branches",
                specification={
                    "supported": True,
                    "analysis_type": "branch_comparison",
                    "group_by": ["branch"],
                    "filters": [],
                    "needs_clarification": False,
                    "clarification_questions": [],
                    "interpretation": "Compare branches.",
                },
                status="rejected",
                created_by_user_id=self.owner_id,
            )
            session.add_all([approved_req, pending_req, rejected_req])
            session.commit()
            approved_req_id = str(approved_req.id)
            upload = upload_manager.save_upload(
                io.BytesIO(
                    b"Student ID,Cohort,Branch,CGPA,Grading Scale,"
                    b"Internship Count,Skills,Placement Status\n"
                    b"S-101,2025,CSE,8.5,10-point,1,Python,Placed\n"
                    b"S-102,2024,ECE,7.8,10-point,0,SQL,Not Placed\n"
                ),
                "multi_cohort.csv",
                self.owner_id,
                session,
            )
            workflow = session.scalar(
                select(WorkflowExecution).where(
                    WorkflowExecution.uploaded_file_id == upload.id
                )
            )
            upload_id = upload.id
            initial = self.orchestrator.initial_state(workflow, upload)
            config = self.orchestrator.config(workflow.id)

        result = self.orchestrator.graph.invoke(initial, config)
        final = self.orchestrator.graph.get_state(config)
        state = dict(final.values or result)
        self.orchestrator.finalize(state)

        self.assertEqual(
            state["stage_statuses"]["approved_requirements"],
            "completed",
        )
        req_results = state["approved_requirement_results"]
        self.assertEqual(len(req_results), 1)
        self.assertEqual(req_results[0]["requirement_id"], approved_req_id)
        self.assertEqual(req_results[0]["accepted_record_count"], 1)
        self.assertEqual(
            req_results[0]["results"]["grouped_placement"][0]["branch"],
            "Computer Science and Engineering",
        )

        # Re-run approved requirements & dashboard publish to verify idempotency.
        self.orchestrator._approved_requirements(state)
        self.orchestrator._publish_dashboard(state)

        with Session(self.engine) as session:
            persisted_rows = session.scalars(
                select(AnalyticsResult).where(
                    AnalyticsResult.uploaded_file_id == upload_id
                )
            ).all()
            self.assertEqual(len(persisted_rows), 2)
            req_row = next(
                row
                for row in persisted_rows
                if row.analysis_type == "approved_requirement:placement_rate"
            )
            self.assertEqual(req_row.results["accepted_record_count"], 1)
            self.assertEqual(
                req_row.parameters["filters"][0]["value"],
                "2025",
            )
            snapshots = session.scalars(
                select(DashboardSnapshot).where(
                    DashboardSnapshot.name == f"Placement workflow {upload_id}"
                )
            ).all()
            self.assertEqual(len(snapshots), 1)
            snapshot_reqs = snapshots[0].snapshot_data[
                "approved_requirement_results"
            ]
            self.assertEqual(len(snapshot_reqs), 1)
            self.assertEqual(
                snapshot_reqs[0]["requirement_id"],
                approved_req_id,
            )

    def test_reuses_approved_mappings_scale_unit_and_validates_provenance(self):
        upload_manager = UploadManager(self.storage, max_upload_size_mb=1)
        with Session(self.engine) as session:
            first_upload = upload_manager.save_upload(
                io.BytesIO(
                    b"sl_no,degree_t,mba_p,status,salary\n"
                    b"1,Sci&Tech,66.2,Placed,250000\n"
                ),
                "first_batch.csv",
                self.owner_id,
                session,
            )
            first_wf = session.scalar(
                select(WorkflowExecution).where(
                    WorkflowExecution.uploaded_file_id == first_upload.id
                )
            )
            first_wf.status = "completed"
            first_wf.finished_at = first_upload.uploaded_at
            first_wf.column_mappings = {
                "student_id": 0,
                "branch": 1,
                "cgpa": 2,
                "placement_status": 3,
                "annual_salary": 4,
            }
            first_wf.output_data = {
                "inspection": {
                    "header_row_number": 1,
                    "columns": [
                        {"source_column_index": 0, "name": "sl_no"},
                        {"source_column_index": 1, "name": "degree_t"},
                        {"source_column_index": 2, "name": "mba_p"},
                        {"source_column_index": 3, "name": "status"},
                        {"source_column_index": 4, "name": "salary"},
                    ],
                }
            }
            session.add(
                ImportedPlacementRecord(
                    uploaded_file_id=first_upload.id,
                    student_number="1",
                    source_sheet="CSV",
                    source_row_number=2,
                    classification="valid",
                    raw_data={},
                    normalized_data={
                        "student_id": "1",
                        "branch": "Sci&tech",
                        "cgpa": 66.2,
                        "grading_scale": "percentage",
                        "placement_status": "Placed",
                        "annual_salary": 250000.0,
                        "annual_salary_unit": "INR/year",
                    },
                    reviewed_by_user_id=self.owner_id,
                )
            )
            session.commit()

            second_upload = upload_manager.save_upload(
                io.BytesIO(
                    b"sl_no,degree_t,mba_p,status,salary\n"
                    b"2,Comm&Mgmt,68.4,Placed,320000\n"
                    b"3,Others,59.1,Not Placed,\n"
                ),
                "second_batch.csv",
                self.owner_id,
                session,
            )
            second_wf = session.scalar(
                select(WorkflowExecution).where(
                    WorkflowExecution.uploaded_file_id == second_upload.id
                )
            )
            second_upload_id = second_upload.id
            initial = self.orchestrator.initial_state(second_wf, second_upload)
            config = self.orchestrator.config(second_wf.id)

        result = self.orchestrator.graph.invoke(initial, config)
        final = self.orchestrator.graph.get_state(config)
        state = dict(final.values or result)
        self.orchestrator.finalize(state)

        self.assertEqual(state["execution_status"], "running")
        self.assertEqual(state["accepted_record_count"], 2)
        self.assertEqual(state["rejected_record_count"], 0)
        self.assertEqual(
            state["provenance"]["currency_status"],
            "reused_from_approved_workflow",
        )
        self.assertEqual(
            state["provenance"]["grading_scale_status"],
            "reused_from_approved_workflow",
        )
        self.assertEqual(state["provenance"]["license_status"], "unverified")
        self.assertIsNone(state["provenance"]["license"])
        with Session(self.engine) as session:
            rows = session.scalars(
                select(ImportedPlacementRecord).where(
                    ImportedPlacementRecord.uploaded_file_id == second_upload_id
                )
            ).all()
            self.assertEqual(len(rows), 2)
            placed_row = next(
                r for r in rows if r.normalized_data["placement_status"] == "Placed"
            )
            self.assertEqual(placed_row.normalized_data["grading_scale"], "percentage")
            self.assertEqual(placed_row.normalized_data["annual_salary_unit"], "INR/year")

    def test_executes_multiple_approved_requirements_across_repeated_uploads(self):
        upload_manager = UploadManager(self.storage, max_upload_size_mb=1)
        with Session(self.engine) as session:
            req_rate = ApprovedAnalyticalRequirement(
                title="Placement rate by branch",
                version=1,
                request_text="Show placement rate by branch",
                specification={
                    "supported": True,
                    "analysis_type": "placement_rate",
                    "group_by": ["branch"],
                    "filters": [],
                    "needs_clarification": False,
                    "clarification_questions": [],
                    "interpretation": "Placement rate by branch.",
                },
                status="approved",
                created_by_user_id=self.owner_id,
                approved_by_user_id=self.owner_id,
            )
            req_salary = ApprovedAnalyticalRequirement(
                title="Salary by branch",
                version=1,
                request_text="Analyze salary by branch",
                specification={
                    "supported": True,
                    "analysis_type": "average_salary",
                    "group_by": ["branch"],
                    "filters": [],
                    "needs_clarification": False,
                    "clarification_questions": [],
                    "interpretation": "Average salary comparison by branch.",
                },
                status="approved",
                created_by_user_id=self.owner_id,
                approved_by_user_id=self.owner_id,
            )
            session.add_all([req_rate, req_salary])
            session.commit()
            expected_ids = {str(req_rate.id), str(req_salary.id)}

            upload_ids = []
            for upload_name, payload in (
                (
                    "repeat_batch_1.csv",
                    (
                        b"Student ID,Cohort,Branch,CGPA,Grading Scale,"
                        b"Internship Count,Skills,Placement Status,Annual Salary in INR\n"
                        b"R-101,2025,CSE,8.8,10-point,1,Python,Placed,750000\n"
                        b"R-102,2025,ECE,7.6,10-point,0,SQL,Not Placed,\n"
                    ),
                ),
                (
                    "repeat_batch_2.csv",
                    (
                        b"Student ID,Cohort,Branch,CGPA,Grading Scale,"
                        b"Internship Count,Skills,Placement Status,Annual Salary in INR\n"
                        b"R-201,2026,CSE,9.0,10-point,2,Java,Placed,850000\n"
                        b"R-202,2026,ECE,8.1,10-point,1,Go,Placed,600000\n"
                    ),
                ),
            ):
                upload = upload_manager.save_upload(
                    io.BytesIO(payload),
                    upload_name,
                    self.owner_id,
                    session,
                )
                workflow = session.scalar(
                    select(WorkflowExecution).where(
                        WorkflowExecution.uploaded_file_id == upload.id
                    )
                )
                session.commit()
                initial = self.orchestrator.initial_state(workflow, upload)
                config = self.orchestrator.config(workflow.id)
                upload_ids.append(upload.id)

                result = self.orchestrator.graph.invoke(initial, config)
                final = self.orchestrator.graph.get_state(config)
                state = dict(final.values or result)
                self.orchestrator.finalize(state)

                self.assertEqual(
                    {item["requirement_id"] for item in state["approved_requirement_results"]},
                    expected_ids,
                )

            snapshots = session.scalars(
                select(DashboardSnapshot).order_by(DashboardSnapshot.created_at.desc())
            ).all()
            self.assertGreaterEqual(len(snapshots), 2)
            latest_reqs = snapshots[0].snapshot_data["approved_requirement_results"]
            self.assertEqual(
                {item["requirement_id"] for item in latest_reqs},
                expected_ids,
            )
            req_rows = session.scalars(
                select(AnalyticsResult).where(
                    AnalyticsResult.uploaded_file_id.in_(upload_ids),
                    AnalyticsResult.analysis_type.like("approved_requirement:%"),
                )
            ).all()
            self.assertEqual(len(req_rows), 4)
            self.assertTrue(all(row.results["accepted_record_count"] == 2 for row in req_rows))


if __name__ == "__main__":
    unittest.main()
