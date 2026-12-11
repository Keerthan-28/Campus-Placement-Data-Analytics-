import logging
import re
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, TypedDict
from uuid import NAMESPACE_URL, UUID, uuid5

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from sqlalchemy import func, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from .data_ingestion import (
    CANONICAL_FIELDS,
    DataIngestionError,
    DatasetInspection,
    IngestionResult,
    normalize_column_label,
)
from .analytics import PlacementAnalyticsService
from .database import get_engine
from .insights import insight_facts, render_insight
from .llm_service import (
    ApprovedWorkflowTool,
    LLMServiceError,
    OllamaLLMService,
    WorkflowExecutionPlan,
    get_llm_service,
)
from .model_service import PlacementModelService
from .models import (
    AuditLog,
    AnalyticsResult,
    DashboardSnapshot,
    DataValidationIssue,
    ImportedPlacementRecord,
    UploadedFile,
    WorkflowExecution,
)
from .placement_data_manager import PlacementDataManager
from .requirement_manager import RequirementManager


_LOGGER = logging.getLogger(__name__)
_STUDENT_IDENTIFIER_HEADER = re.compile(
    r"\b(student|roll|registration|enrolment|enrollment|candidate)\b", re.I
)
_REVIEWER_IDENTIFIER_HEADER = re.compile(
    r"\b(student|roll|registration|enrolment|enrollment|candidate|serial|sl|sr|record)\b",
    re.I,
)
_IDENTIFIER_QUALIFIER = re.compile(
    r"\b(id|number|no|code|identifier|key)\b", re.I
)
_SENSITIVE_HEADER = re.compile(
    r"\b(name|email|phone|mobile|address|birth|dob)\b", re.I
)
_PROGRESS = {
    "queued": 0,
    "dataset_inspection": 5,
    "dataset_understanding": 15,
    "execution_planning": 25,
    "column_mapping": 35,
    "data_preprocessing": 45,
    "data_validation": 55,
    "database_storage": 65,
    "sql_analytics": 72,
    "approved_requirements": 76,
    "machine_learning": 80,
    "model_evaluation": 86,
    "ai_insight_generation": 92,
    "dashboard_publication": 97,
    "completed": 100,
}


class AgentWorkflowError(RuntimeError):
    pass


class AgentState(TypedDict, total=False):
    workflow_id: str
    upload_id: str
    actor_user_id: str | None
    options: dict[str, Any]
    current_stage: str
    execution_status: str
    inspection: dict[str, Any]
    understanding: dict[str, Any]
    execution_plan: dict[str, Any]
    analytics_results: dict[str, Any]
    approved_requirement_results: list[dict[str, Any]]
    model_results: dict[str, Any]
    model_evaluation_results: dict[str, Any]
    ai_insights: dict[str, Any]
    dashboard_snapshot_id: str
    column_mappings: dict[str, int]
    available_attributes: list[str]
    missing_attributes: list[str]
    needs_clarification: bool
    clarification_type: str
    clarification_details: dict[str, Any]
    clarification_response: dict[str, Any]
    provenance: dict[str, Any]
    preprocessing_results: dict[str, Any]
    validation_results: dict[str, Any]
    accepted_record_count: int
    rejected_record_count: int
    retry_count: int
    error_details: dict[str, Any]
    stage_statuses: dict[str, str]
    stage_reasons: dict[str, str]
    upload_status: str


class AgentOrchestrator:
    def __init__(
        self,
        checkpointer,
        *,
        engine: Engine | None = None,
        storage_dir: str | Path | None = None,
        llm_service: OllamaLLMService | None = None,
        data_manager: PlacementDataManager | None = None,
        analytics_service: PlacementAnalyticsService | None = None,
        model_service: PlacementModelService | None = None,
        requirement_manager: RequirementManager | None = None,
    ):
        self.engine = engine or get_engine()
        self.session_factory = sessionmaker(
            bind=self.engine, expire_on_commit=False
        )
        self.data_manager = data_manager or PlacementDataManager(
            self.engine, storage_dir=storage_dir
        )
        self.llm_service = llm_service or get_llm_service()
        self.analytics_service = analytics_service or PlacementAnalyticsService(
            self.engine
        )
        self.model_service = model_service or PlacementModelService(self.engine)
        self.requirement_manager = requirement_manager or RequirementManager(
            self.engine,
            analytics_service=self.analytics_service,
        )
        self.graph = self._build_graph(checkpointer)

    @staticmethod
    def config(workflow_id: UUID | str) -> dict[str, Any]:
        return {"configurable": {"thread_id": str(workflow_id)}}

    def initial_state(
        self,
        workflow: WorkflowExecution,
        upload: UploadedFile,
    ) -> AgentState:
        return {
            "workflow_id": str(workflow.id),
            "upload_id": str(upload.id),
            "actor_user_id": (
                str(workflow.triggered_by_user_id)
                if workflow.triggered_by_user_id
                else None
            ),
            "options": dict(workflow.input_data or {}),
            "current_stage": "queued",
            "execution_status": "running",
            "column_mappings": {},
            "available_attributes": [],
            "missing_attributes": list(CANONICAL_FIELDS),
            "needs_clarification": False,
            "clarification_details": {},
            "preprocessing_results": {},
            "validation_results": {},
            "analytics_results": {},
            "approved_requirement_results": [],
            "accepted_record_count": 0,
            "rejected_record_count": 0,
            "retry_count": workflow.retry_count,
            "error_details": {},
            "stage_statuses": {},
            "stage_reasons": {},
        }

    def _build_graph(self, checkpointer):
        graph = StateGraph(AgentState)
        graph.add_node("inspect_dataset", self._inspect_dataset)
        graph.add_node("understand_dataset", self._understand_dataset)
        graph.add_node("plan_execution", self._plan_execution)
        graph.add_node("map_columns", self._map_columns)
        graph.add_node("human_clarification", self._human_clarification)
        graph.add_node("preprocess_data", self._preprocess_data)
        graph.add_node("validate_data", self._validate_data)
        graph.add_node("store_records", self._store_records)
        graph.add_node("sql_analytics", self._sql_analytics)
        graph.add_node("approved_requirements", self._approved_requirements)
        graph.add_node("machine_learning", self._machine_learning)
        graph.add_node("model_evaluation", self._model_evaluation)
        graph.add_node("generate_insights", self._generate_insights)
        graph.add_node("publish_dashboard", self._publish_dashboard)
        graph.add_node("mark_failed", self._mark_failed)

        graph.add_edge(START, "inspect_dataset")
        graph.add_conditional_edges(
            "inspect_dataset",
            self._route_after_inspection,
            {"continue": "understand_dataset", "failed": "mark_failed"},
        )
        graph.add_edge("understand_dataset", "plan_execution")
        graph.add_edge("plan_execution", "map_columns")
        graph.add_conditional_edges(
            "map_columns",
            self._route_after_mapping,
            {"clarify": "human_clarification", "continue": "preprocess_data"},
        )
        graph.add_conditional_edges(
            "human_clarification",
            self._route_after_clarification,
            {
                "inspect": "inspect_dataset",
                "map": "map_columns",
                "preprocess": "preprocess_data",
                "analytics": "sql_analytics",
                "clarify": "human_clarification",
            },
        )
        graph.add_edge("preprocess_data", "validate_data")
        graph.add_edge("validate_data", "store_records")
        graph.add_conditional_edges(
            "store_records",
            self._route_after_storage,
            {"clarify": "human_clarification", "continue": "sql_analytics"},
        )
        graph.add_edge("sql_analytics", "approved_requirements")
        graph.add_edge("approved_requirements", "machine_learning")
        graph.add_edge("machine_learning", "model_evaluation")
        graph.add_edge("model_evaluation", "generate_insights")
        graph.add_edge("generate_insights", "publish_dashboard")
        graph.add_conditional_edges(
            "publish_dashboard",
            lambda state: "clarify" if state.get("needs_clarification") else "finish",
            {"clarify": "human_clarification", "finish": END},
        )
        graph.add_edge("mark_failed", END)
        return graph.compile(checkpointer=checkpointer)

    def _inspect_dataset(self, state: AgentState) -> dict[str, Any]:
        try:
            ingestion = self._ingest(state)
        except DataIngestionError as error:
            details = {
                "code": "dataset_inspection_failed",
                "message": str(error)[:500],
            }
            update = {
                "current_stage": "dataset_inspection",
                "execution_status": "failed",
                "error_details": details,
                "stage_statuses": {
                    **state.get("stage_statuses", {}),
                    "dataset_inspection": "failed",
                },
            }
            self._persist({**state, **update}, finished=True)
            return update

        mappings = {
            field_name: mapping.source_column_index
            for field_name, mapping in ingestion.column_mappings.items()
            if mapping.source_column_index is not None
        }
        options = dict(state.get("options", {}))
        issue_codes = {issue.issue_code for issue in ingestion.issues}
        if options.get("header_row") is None and issue_codes & {
            "ambiguous_header_row",
            "header_row_not_detected",
        }:
            matched_profile = self._find_approved_structure_profile(
                ingestion.inspection,
                current_workflow_id=UUID(state["workflow_id"]),
            )
            if matched_profile and matched_profile.get("header_row") in {
                c.source_row_number
                for c in ingestion.inspection.header_row_candidates
            }:
                options["header_row"] = matched_profile["header_row"]
                options["dataset_type_confirmed"] = True
                ingestion = self._ingest({**state, "options": options})
                mappings = {
                    field_name: mapping.source_column_index
                    for field_name, mapping in ingestion.column_mappings.items()
                    if mapping.source_column_index is not None
                }
        available = sorted(mappings)
        missing = [field for field in CANONICAL_FIELDS if field not in mappings]
        inspection = self._inspection_summary(ingestion)
        update = {
            "current_stage": "dataset_inspection",
            "execution_status": "running",
            "options": options,
            "inspection": inspection,
            "column_mappings": mappings,
            "available_attributes": available,
            "missing_attributes": missing,
            "stage_statuses": {
                **state.get("stage_statuses", {}),
                "dataset_inspection": "completed",
            },
        }
        self._persist({**state, **update})
        self._log_stage(state, "dataset_inspection", "completed")
        return update

    @staticmethod
    def _route_after_inspection(state: AgentState) -> str:
        return "failed" if state.get("execution_status") == "failed" else "continue"

    def _understand_dataset(self, state: AgentState) -> dict[str, Any]:
        ingestion = self._ingest(state)
        try:
            understanding = self.llm_service.understand_dataset(ingestion.inspection).model_dump(mode="json")
        except LLMServiceError:
            understanding = {"dataset_type": "uncertain"}
        update = {
            "current_stage": "dataset_understanding",
            "understanding": understanding,
            "stage_statuses": {
                **state.get("stage_statuses", {}),
                "dataset_understanding": "completed",
            },
        }
        self._persist({**state, **update})
        self._log_stage(state, "dataset_understanding", "completed")
        return update

    def _plan_execution(self, state: AgentState) -> dict[str, Any]:
        ingestion = self._ingest(state)
        try:
            plan = self.llm_service.create_execution_plan(
                ingestion.inspection,
                available_attributes=state.get("available_attributes", []),
            )
        except LLMServiceError:
            missing = state.get("missing_attributes", [])
            plan = WorkflowExecutionPlan(
                tools=list(ApprovedWorkflowTool),
                missing_attributes=missing,
                requires_clarification=bool({"student_id", "placement_status"}.intersection(missing)),
                rationale="Use the approved import stages with the available column evidence.",
            )
        plan_tools = [tool.value for tool in plan.tools]
        update = {
            "current_stage": "execution_planning",
            "execution_plan": plan.model_dump(mode="json"),
            "stage_statuses": {
                **state.get("stage_statuses", {}),
                "execution_planning": "completed",
            },
        }
        self._persist({**state, **update})
        self._log_stage(
            state,
            "execution_planning",
            "completed",
            approved_tool_count=len(plan_tools),
        )
        return update

    def _map_columns(self, state: AgentState) -> dict[str, Any]:
        ingestion = self._ingest(state)
        options = dict(state.get("options", {}))
        understanding = state.get("understanding", {})
        selected_header = understanding.get("header_row_number")
        if (
            selected_header is not None
            and options.get("header_row") is None
            and any(issue.issue_code == "header_row_not_detected" for issue in ingestion.issues)
        ):
            options["header_row"] = selected_header
            ingestion = self._ingest({**state, "options": options})
        resolved = {
            field_name: mapping.source_column_index
            for field_name, mapping in ingestion.column_mappings.items()
            if mapping.source_column_index is not None
        }
        base_ambiguous = {
            field_name
            for field_name, mapping in ingestion.column_mappings.items()
            if mapping.status == "ambiguous"
        }
        plan = state.get("execution_plan", {})
        plan_tools = set(plan.get("tools", []))
        suggestion_details: dict[str, Any] = {}
        required_fields = {"student_id", "placement_status"}
        replay_known_mapping = (
            state.get("clarification_response", {}).get("action") == "reprocess"
            and required_fields.issubset(resolved)
            and self._safe_student_id_header(ingestion.inspection.columns[resolved["student_id"]].name)
        )
        if (
            ApprovedWorkflowTool.SUGGEST_COLUMN_MAPPING.value in plan_tools
            and (state.get("missing_attributes") or base_ambiguous)
            and not replay_known_mapping
        ):
            try:
                suggestion = self.llm_service.suggest_column_mapping(
                    ingestion.inspection
                )
            except LLMServiceError as error:
                _LOGGER.warning(
                    "column_mapping_suggestion_fallback",
                    extra={
                        "workflow_id": state.get("workflow_id"),
                        "error_type": type(error).__name__,
                    },
                )
                suggestion = None
                suggestion_details = {
                    "fallback": True,
                    "rationale": "Automated column mapping was unavailable.",
                }
            if suggestion is not None:
                suggestion_details = {
                    "confidence": suggestion.confidence,
                    "rationale": suggestion.rationale,
                    "mappings": dict(suggestion.mappings),
                    "ambiguous_fields": list(suggestion.ambiguous_fields),
                    "unmapped_fields": list(suggestion.unmapped_fields),
                }
                used_indices = set(resolved.values())
                for field_name, source_index in suggestion.mappings.items():
                    if field_name in resolved and field_name not in base_ambiguous:
                        continue
                    if suggestion.confidence < 0.8 or source_index in used_indices:
                        continue
                    if not self._mapping_matches_values(ingestion, field_name, source_index):
                        continue
                    candidates = set(
                        ingestion.column_mappings[field_name].candidate_source_indices
                    )
                    if field_name in base_ambiguous and source_index not in candidates:
                        continue
                    resolved[field_name] = source_index
                    used_indices.add(source_index)


        student_id_index = resolved.get("student_id")
        if student_id_index is not None and not self._safe_student_id_header(
            ingestion.inspection.columns[student_id_index].name
        ):
            resolved.pop("student_id", None)

        approved_profile = self._find_approved_structure_profile(
            ingestion.inspection,
            current_workflow_id=UUID(state["workflow_id"]),
        )
        if approved_profile is not None:
            for field_name, source_index in approved_profile["column_mappings"].items():
                if field_name == "skills" and not self._mapping_matches_values(ingestion, field_name, source_index):
                    continue
                for mapped_field, mapped_index in tuple(resolved.items()):
                    if mapped_index == source_index and mapped_field != field_name:
                        resolved.pop(mapped_field)
                resolved[field_name] = source_index
            options["column_mapping"] = dict(resolved)
            if approved_profile.get("confirmed_grading_scale") and not options.get("confirmed_grading_scale"):
                options["confirmed_grading_scale"] = approved_profile[
                    "confirmed_grading_scale"
                ]
            if approved_profile.get("confirmed_salary_unit") and not options.get("confirmed_salary_unit"):
                options["confirmed_salary_unit"] = approved_profile[
                    "confirmed_salary_unit"
                ]
            options["reused_approved_profile"] = {
                "source_workflow_id": approved_profile["source_workflow_id"],
                "source_upload_id": approved_profile["source_upload_id"],
            }
            if (
                approved_profile.get("header_row")
                == ingestion.inspection.header_row_number
            ):
                options["dataset_type_confirmed"] = True

        remaining = required_fields.difference(resolved)
        if remaining and ApprovedWorkflowTool.SUGGEST_COLUMN_MAPPING.value in plan_tools:
            try:
                correction = self.llm_service.suggest_column_mapping(
                    ingestion.inspection,
                    correction=(
                        f"Required fields still unresolved: {', '.join(sorted(remaining))}. "
                        "Use explicit identifier semantics and placement outcome value patterns. "
                        "Leave unsupported mappings unresolved."
                    ),
                )
            except LLMServiceError:
                correction = None
            if correction is not None and correction.confidence >= 0.8:
                for field in sorted(remaining):
                    index = correction.mappings.get(field)
                    if index is not None and index not in resolved.values() and self._mapping_matches_values(
                        ingestion, field, index
                    ):
                        resolved[field] = index
        header_row_mismatch = (
            selected_header is not None
            and selected_header != ingestion.inspection.header_row_number
            and options.get("header_row") is None
        )
        issue_codes = {issue.issue_code for issue in ingestion.issues}
        structure_ambiguous = (
            (
                "ambiguous_worksheet_selection" in issue_codes
                and options.get("sheet_name") is None
            )
            or (
                "ambiguous_header_row" in issue_codes
                and options.get("header_row") is None
            )
            or (header_row_mismatch and not required_fields.issubset(resolved))
            or (
                understanding.get("dataset_type") != "placement_records"
                and not {"student_id", "placement_status"}.issubset(resolved)
                and not options.get("dataset_type_confirmed", False)
            )
        )
        unresolved_fields = required_fields.difference(resolved)
        clarification_required = structure_ambiguous or bool(unresolved_fields)
        missing = [
            field_name for field_name in CANONICAL_FIELDS if field_name not in resolved
        ]
        clarification_type = (
            "dataset_structure" if structure_ambiguous else "column_mapping"
        )
        details = self._clarification_summary(
            ingestion,
            unresolved_fields,
            structure_ambiguous=structure_ambiguous,
            proposed_header_row=selected_header,
            dataset_type_confirmation_required=(
                understanding.get("dataset_type") != "placement_records"
                and not required_fields.issubset(resolved)
                and not options.get(
                    "dataset_type_confirmed", False
                )
            ),
            suggestion=suggestion_details,
        )
        update = {
            "current_stage": "column_mapping",
            "options": options,
            "column_mappings": resolved,
            "available_attributes": sorted(resolved),
            "missing_attributes": missing,
            "needs_clarification": clarification_required,
            "clarification_type": clarification_type if clarification_required else "",
            "clarification_details": details if clarification_required else {},
            "stage_statuses": {
                **state.get("stage_statuses", {}),
                "column_mapping": (
                    "requires_clarification"
                    if clarification_required
                    else "completed"
                ),
            },
        }
        self._persist({**state, **update})
        self._log_stage(
            state,
            "column_mapping",
            "requires_clarification" if clarification_required else "completed",
            mapped_attribute_count=len(resolved),
            missing_attribute_count=len(missing),
        )
        return update

    def _mapping_matches_values(self, ingestion: IngestionResult, field: str, index: int) -> bool:
        column = ingestion.inspection.columns[index]
        if field == "student_id":
            return self._safe_student_id_header(column.name)
        if field == "skills":
            header = normalize_column_label(column.name)
            return (
                bool(re.search(r"\b(?:skills?|skillset|competencies)\b", header))
                and any(
                    isinstance(self.data_manager.preprocessor._normalize_skills(value), list)
                    for value in column.sample_values
                )
            )
        if field in {"cgpa", "grading_scale", "internship_count", "annual_salary"}:
            if field == "internship_count":
                return column.inferred_type == "integer"
            if field == "grading_scale":
                normalize = self.data_manager.preprocessor._normalize_grading_scale
                return bool(column.sample_values) and all(
                    normalize(value) in {"4-point", "10-point", "percentage"}
                    for value in column.sample_values
                ) and bool(re.search(r"\b(?:scale|maximum|out of)\b", normalize_column_label(column.name)))
            if field in {"cgpa", "annual_salary"}:
                return any(self.data_manager.preprocessor._parse_number(value) is not None
                           for value in column.sample_values)
        if field == "placement_status":
            normalize = self.data_manager.preprocessor._normalize_placement_status
            outcomes = [normalize(value) for value in column.sample_values]
            return bool(outcomes) and sum(
                str(value) in {"Placed", "Not Placed"} for value in outcomes
            ) / len(outcomes) >= 0.8
        return bool(column.sample_values)

    @staticmethod
    def _route_after_mapping(state: AgentState) -> str:
        return "clarify" if state.get("needs_clarification") else "continue"

    def _human_clarification(self, state: AgentState) -> dict[str, Any]:
        payload = {
            "workflow_id": state["workflow_id"],
            "upload_id": state["upload_id"],
            "clarification_type": state.get("clarification_type", "validation"),
            "details": state.get("clarification_details", {}),
            "missing_attributes": state.get("missing_attributes", []),
        }
        self._persist(
            {
                **state,
                "current_stage": "human_clarification",
                "execution_status": "awaiting_clarification",
                "stage_statuses": {
                    **state.get("stage_statuses", {}),
                    "human_clarification": "awaiting_clarification",
                },
            }
        )
        response = interrupt(payload)
        if not isinstance(response, dict):
            raise AgentWorkflowError("A clarification response must be an object")

        action = response.get("action")
        if action == "reprocess":
            update = {
                "options": state.get("options", {}),
                "needs_clarification": False,
                "clarification_response": {"action": action},
                "execution_status": "running",
            }
            self._persist({**state, **update})
            return update

        if action == "dataset_units_resolved":
            options = dict(state.get("options", {}))
            approved = dict(options.get("approved_dataset_units", {}))
            questions = state.get("clarification_details", {}).get("dataset_questions", {})
            allowed = {
                "grading_scale": {"4-point", "10-point", "percentage"},
                "salary_unit": {"INR/year", "USD/year", "EUR/year"},
            }
            for field, choices in allowed.items():
                value = response.get(field)
                if value is not None:
                    if field not in questions or value not in choices:
                        raise AgentWorkflowError("The confirmed dataset unit is invalid")
                    approved[f"confirmed_{field}"] = value
            if approved == options.get("approved_dataset_units", {}):
                raise AgentWorkflowError("Provide a confirmation for a pending dataset unit")
            update = {
                "options": {**options, **approved, "approved_dataset_units": approved},
                "needs_clarification": False,
                "clarification_response": {"action": action},
                "execution_status": "running",
                "stage_statuses": {**state.get("stage_statuses", {}), "human_clarification": "resolved"},
            }
            self._persist({**state, **update})
            return update
        if action == "mapping_resolved":
            new_mapping = response.get("column_mappings", {})
            valid_indices = {
                column["source_column_index"]
                for column in state.get("inspection", {}).get("columns", [])
            }
            if (
                not isinstance(new_mapping, dict)
                or set(new_mapping).difference(CANONICAL_FIELDS)
                or any(
                    isinstance(index, bool)
                    or not isinstance(index, int)
                    or index not in valid_indices
                    for index in new_mapping.values()
                )
                or len(set(new_mapping.values())) != len(new_mapping)
            ):
                raise AgentWorkflowError("The reviewer returned an invalid column mapping")
            mappings = {**state.get("column_mappings", {}), **new_mapping}
            if len(set(mappings.values())) != len(mappings):
                raise AgentWorkflowError(
                    "A source column cannot map to multiple canonical attributes"
                )
            student_index = mappings.get("student_id")
            student_header = next(
                (
                    column["name"]
                    for column in state.get("inspection", {}).get("columns", [])
                    if column.get("source_column_index") == student_index
                ),
                "",
            )
            if student_index is not None and not self._safe_reviewer_student_id_header(
                student_header
            ):
                raise AgentWorkflowError(
                    "Student identity must use a student, roll, or registration identifier"
                )
            missing = [field for field in CANONICAL_FIELDS if field not in mappings]
            unresolved_required = {
                field for field in ("student_id", "placement_status") if field in missing
            }
            if unresolved_required:
                details = {
                    **state.get("clarification_details", {}),
                    "pending_fields": sorted(unresolved_required),
                    "message": "Map the required student identifier and placement status columns.",
                }
                update = {
                    "clarification_details": details,
                    "clarification_response": {"action": "mapping_incomplete"},
                    "execution_status": "awaiting_clarification",
                    "missing_attributes": missing,
                }
                self._persist({**state, **update})
                return update
            options = {
                **state.get("options", {}),
                "column_mapping": mappings,
            }
            update = {
                "options": options,
                "column_mappings": mappings,
                "available_attributes": sorted(mappings),
                "missing_attributes": missing,
                "needs_clarification": False,
                "clarification_response": {"action": action},
                "execution_status": "running",
                "stage_statuses": {
                    **state.get("stage_statuses", {}),
                    "column_mapping": "completed",
                    "human_clarification": "resolved",
                },
            }
            self._persist({**state, **update})
            return update

        if action == "dataset_options_resolved":
            options = self._validate_dataset_options(state, response)
            update = {
                "options": options,
                "column_mappings": {},
                "available_attributes": [],
                "missing_attributes": list(CANONICAL_FIELDS),
                "needs_clarification": False,
                "clarification_response": {"action": action},
                "execution_status": "running",
                "stage_statuses": {
                    **state.get("stage_statuses", {}),
                    "human_clarification": "resolved",
                },
            }
            self._persist({**state, **update})
            return update

        if action == "validation_resolved":
            upload_id = UUID(state["upload_id"])
            with self.session_factory() as session:
                upload = session.get(UploadedFile, upload_id)
                unresolved = session.scalar(
                    select(ImportedPlacementRecord.id)
                    .where(
                        ImportedPlacementRecord.uploaded_file_id == upload_id,
                        ImportedPlacementRecord.classification == "requires_clarification",
                    )
                    .limit(1)
                )
                record_counts = session.execute(
                    select(
                        ImportedPlacementRecord.classification,
                        func.count(),
                    )
                    .where(ImportedPlacementRecord.uploaded_file_id == upload_id)
                    .group_by(ImportedPlacementRecord.classification)
                ).all()
                global_issue = session.scalar(
                    select(DataValidationIssue.id)
                    .where(
                        DataValidationIssue.uploaded_file_id == upload_id,
                        DataValidationIssue.record_id.is_(None),
                        DataValidationIssue.resolved_at.is_(None),
                        DataValidationIssue.severity.in_(("error", "clarification")),
                    )
                    .limit(1)
                )
            if (
                upload is None
                or unresolved is not None
                or global_issue is not None
            ):
                raise AgentWorkflowError(
                    "Validation issues remain unresolved; the workflow stays paused"
                )
            update = {
                "needs_clarification": False,
                "clarification_response": {"action": action},
                "execution_status": "running",
                "accepted_record_count": sum(
                    count
                    for classification, count in record_counts
                    if classification == "valid"
                ),
                "rejected_record_count": sum(
                    count
                    for classification, count in record_counts
                    if classification == "invalid"
                ),
                "validation_results": {
                    **state.get("validation_results", {}),
                    **dict.fromkeys(("valid", "invalid", "requires_clarification"), 0),
                    **dict(record_counts),
                },
                "stage_statuses": {
                    **state.get("stage_statuses", {}),
                    "human_clarification": "resolved",
                },
            }
            self._persist({**state, **update})
            return update

        raise AgentWorkflowError("The clarification action is not supported")

    @staticmethod
    def _validate_dataset_options(
        state: AgentState, response: dict[str, Any]
    ) -> dict[str, Any]:
        options = dict(state.get("options", {}))
        sheet_name = response.get("sheet_name")
        header_row = response.get("header_row")
        inspection = state.get("inspection", {})
        sheets = inspection.get("worksheet_names", [])
        if sheet_name is not None and (
            isinstance(sheet_name, bool)
            or not isinstance(sheet_name, (str, int))
            or (isinstance(sheet_name, str) and sheet_name not in sheets)
            or (isinstance(sheet_name, int) and not 0 <= sheet_name < len(sheets))
        ):
            raise AgentWorkflowError("The selected worksheet is invalid")
        if header_row is not None and (
            isinstance(header_row, bool)
            or not isinstance(header_row, int)
            or header_row not in inspection.get("candidate_header_rows", [])
        ):
            raise AgentWorkflowError("The selected header row was not inspected")
        confirmed = response.get("confirm_placement_dataset", False)
        if not isinstance(confirmed, bool):
            raise AgentWorkflowError("The dataset confirmation must be boolean")
        options["sheet_name"] = sheet_name
        options["header_row"] = header_row
        if confirmed:
            options["dataset_type_confirmed"] = True
        options.pop("column_mapping", None)
        return options

    @staticmethod
    def _route_after_clarification(state: AgentState) -> str:
        action = state.get("clarification_response", {}).get("action")
        if action == "reprocess" and state.get("execution_plan"):
            return "map"
        if action in {"dataset_options_resolved", "reprocess"}:
            return "inspect"
        if action in {"mapping_resolved", "dataset_units_resolved"}:
            return "preprocess"
        if action == "mapping_incomplete":
            return "clarify"
        if action == "validation_resolved":
            return "analytics"
        return "clarify"

    def _preprocess_data(self, state: AgentState) -> dict[str, Any]:
        self._require_tool(state, ApprovedWorkflowTool.PREPROCESS_DATASET)
        ingestion = self._ingest(state, use_resolved_mapping=True)
        options = state.get("options", {})
        result = self.data_manager.preprocessor.process(
            ingestion,
            confirmed_grading_scale=options.get("confirmed_grading_scale"),
            confirmed_salary_unit=options.get("confirmed_salary_unit"),
        )
        issue_codes: dict[str, int] = {}
        for issue in result.issues:
            issue_codes[issue.issue_code] = issue_codes.get(issue.issue_code, 0) + 1
        summary = {
            "source_row_count": len(result.source_row_numbers),
            "processed_row_count": len(result.processed_frame),
            "duplicates_removed": result.duplicates_removed,
            "empty_rows_removed": result.empty_rows_removed,
            "issue_counts": issue_codes,
        }
        update = {
            "current_stage": "data_preprocessing",
            "preprocessing_results": summary,
            "stage_statuses": {
                **state.get("stage_statuses", {}),
                "data_preprocessing": "completed",
            },
        }
        self._persist({**state, **update})
        self._log_stage(state, "data_preprocessing", "completed")
        return update

    def _validate_data(self, state: AgentState) -> dict[str, Any]:
        self._require_tool(state, ApprovedWorkflowTool.VALIDATE_DATASET)
        ingestion = self._ingest(state, use_resolved_mapping=True)
        options = state.get("options", {})
        preprocessed = self.data_manager.preprocessor.process(
            ingestion,
            confirmed_grading_scale=options.get("confirmed_grading_scale"),
            confirmed_salary_unit=options.get("confirmed_salary_unit"),
        )
        batch = self.data_manager.validator.validate(preprocessed)
        counts = {"valid": 0, "invalid": 0, "requires_clarification": 0}
        issue_counts: dict[str, int] = {}
        for record in batch.records:
            counts[record.classification.value] += 1
            for issue in record.issues:
                issue_counts[issue.issue_code] = issue_counts.get(issue.issue_code, 0) + 1
        for issue in batch.global_issues:
            issue_counts[issue.issue_code] = issue_counts.get(issue.issue_code, 0) + 1
        summary = {
            **counts,
            "global_issue_counts": issue_counts,
            "requires_review": (
                counts["invalid"] > 0
                or counts["requires_clarification"] > 0
                or any(issue.severity in {"error", "clarification"} for issue in batch.global_issues)
            ),
        }
        update = {
            "current_stage": "data_validation",
            "validation_results": summary,
            "accepted_record_count": counts["valid"],
            "rejected_record_count": counts["invalid"],
            "stage_statuses": {
                **state.get("stage_statuses", {}),
                "data_validation": (
                    "requires_clarification"
                    if summary["requires_review"]
                    else "completed"
                ),
            },
        }
        self._persist({**state, **update})
        self._log_stage(
            state,
            "data_validation",
            update["stage_statuses"]["data_validation"],
            accepted_record_count=counts["valid"],
            rejected_record_count=counts["invalid"],
        )
        return update

    def _store_records(self, state: AgentState) -> dict[str, Any]:
        self._require_tool(state, ApprovedWorkflowTool.STORE_ACCEPTED_RECORDS)
        options = state.get("options", {})
        result = self.data_manager.process_upload(
            UUID(state["upload_id"]),
            actor_user_id=(
                UUID(state["actor_user_id"])
                if state.get("actor_user_id")
                else None
            ),
            sheet_name=options.get("sheet_name"),
            header_row=options.get("header_row"),
            column_mapping=state.get("column_mappings", {}),
            confirmed_grading_scale=options.get("confirmed_grading_scale"),
            confirmed_salary_unit=options.get("confirmed_salary_unit"),
            managed_by_workflow=True,
        )
        counts = result["record_counts"]
        accepted = counts.get("valid", 0)
        rejected = counts.get("invalid", 0)
        questions = result.get("dataset_questions", {})
        needs_clarification = bool(questions or counts.get("requires_clarification"))
        needs_review = result["status"] == "requires_review"
        validation_results = {
            **state.get("validation_results", {}),
            **counts,
            "requires_review": needs_review,
        }
        update = {
            "current_stage": "database_storage",
            "upload_status": result["status"],
            "accepted_record_count": accepted,
            "rejected_record_count": rejected,
            "validation_results": validation_results,
            "needs_clarification": needs_clarification,
            "clarification_type": "dataset_units" if questions else (
                "validation_records" if needs_clarification else ""
            ),
            "clarification_details": (
                {
                    "type": "dataset_units" if questions else "validation_records",
                    "message": (
                        "Confirm the units once for all affected records. Accepted records are available."
                        if questions else "Review records with unresolved placement information."
                    ),
                    "dataset_questions": questions,
                    "validation_issue_counts": validation_results.get(
                        "global_issue_counts", {}
                    ),
                }
                if needs_clarification
                else {}
            ),
            "stage_statuses": {
                **state.get("stage_statuses", {}),
                "database_storage": (
                    "requires_review" if needs_review else "completed"
                ),
            },
        }
        self._persist({**state, **update})
        self._log_stage(
            state,
            "database_storage",
            "requires_review" if needs_review else "completed",
            accepted_record_count=accepted,
            rejected_record_count=rejected,
        )
        return update

    @staticmethod
    def _route_after_storage(state: AgentState) -> str:
        return (
            "clarify" if state.get("needs_clarification") and not state.get("accepted_record_count")
            else "continue"
        )

    def _sql_analytics(self, state: AgentState) -> dict[str, Any]:
        upload_id = UUID(state["upload_id"])
        results = self.analytics_service.summarize(upload_id)
        analytics_id = uuid5(
            NAMESPACE_URL,
            f"campus-placement:upload-analytics:placement-summary:{upload_id}",
        )
        with self.session_factory.begin() as session:
            snapshot = session.get(AnalyticsResult, analytics_id)
            if snapshot is None:
                snapshot = AnalyticsResult(
                    id=analytics_id,
                    uploaded_file_id=upload_id,
                    created_by_user_id=(
                        UUID(state["actor_user_id"])
                        if state.get("actor_user_id")
                        else None
                    ),
                    analysis_type="placement_summary",
                    parameters={"scope": "accepted_records_in_upload"},
                    results=results,
                )
                session.add(snapshot)
            else:
                snapshot.results = results
                snapshot.generated_at = datetime.now(timezone.utc)
        update = {
            "current_stage": "sql_analytics",
            "analytics_results": results,
            "stage_statuses": {
                **state.get("stage_statuses", {}),
                "sql_analytics": "completed",
            },
            "stage_reasons": {
                **state.get("stage_reasons", {}),
                "sql_analytics": "",
            },
        }
        self._persist({**state, **update})
        self._log_stage(
            state,
            "sql_analytics",
            "completed",
            accepted_record_count=results["accepted_record_count"],
        )
        return update

    def _approved_requirements(self, state: AgentState) -> dict[str, Any]:
        upload_id = UUID(state["upload_id"])
        actor_user_id = (
            UUID(state["actor_user_id"])
            if state.get("actor_user_id")
            else None
        )
        results = self.requirement_manager.execute_approved_requirements(
            uploaded_file_id=upload_id,
            actor_user_id=actor_user_id,
        )
        failed_count = sum(
            1 for item in results if item.get("status") == "failed"
        )
        stage_status = "completed_with_errors" if failed_count else "completed"
        if not results:
            reason = "No approved analytical requirements were configured."
        elif failed_count:
            reason = (
                f"Executed {len(results) - failed_count} of {len(results)} "
                "approved analytical requirements; one or more configurations failed."
            )
        else:
            reason = f"Executed {len(results)} approved analytical requirements."
        update = {
            "current_stage": "approved_requirements",
            "approved_requirement_results": results,
            "stage_statuses": {
                **state.get("stage_statuses", {}),
                "approved_requirements": stage_status,
            },
            "stage_reasons": {
                **state.get("stage_reasons", {}),
                "approved_requirements": reason,
            },
        }
        self._persist({**state, **update})
        self._log_stage(
            state,
            "approved_requirements",
            stage_status,
            approved_requirement_count=len(results),
            failed_requirement_count=failed_count,
        )
        return update

    def _machine_learning(self, state: AgentState) -> dict[str, Any]:
        results = self.model_service.train_models()
        stage_status = results["status"]
        missing = results.get("missing_attributes", [])
        reason = (
            "Model training used the available accepted records; some attributes "
            f"were unavailable: {', '.join(missing)}."
            if stage_status == "completed" and missing
            else results.get(
                "reason",
                "No eligible labeled records were available for model training."
                if stage_status != "completed"
                else "",
            )
        )
        update = {
            "current_stage": "machine_learning",
            "model_results": results,
            "stage_statuses": {
                **state.get("stage_statuses", {}),
                "machine_learning": stage_status,
            },
            "stage_reasons": {
                **state.get("stage_reasons", {}),
                "machine_learning": reason,
            },
        }
        self._persist({**state, **update})
        self._log_stage(
            state,
            "machine_learning",
            stage_status,
            training_record_count=results.get("training_record_count", 0),
        )
        return update

    def _model_evaluation(self, state: AgentState) -> dict[str, Any]:
        training_results = state.get("model_results", {})
        models = []
        insufficient = []
        for task_key in ("classifier_models", "salary_models"):
            for result in training_results.get(task_key, []):
                if result.get("status") == "completed" and result.get("model"):
                    models.append(result["model"])
                else:
                    insufficient.append(
                        {
                            "task": result.get("task", task_key),
                            "grading_scale": result.get("grading_scale"),
                            "salary_unit": result.get("salary_unit"),
                            "reason": result.get("reason"),
                        }
                    )
        evaluation = {
            "status": "completed" if models else "insufficient_training_data",
            "models": models,
            "insufficient_tasks": insufficient,
            "missing_attributes": training_results.get(
                "missing_attributes", []
            ),
        }
        stage_status = evaluation["status"]
        reason = (
            ""
            if models
            else "No trained model was available for held-out evaluation."
        )
        update = {
            "current_stage": "model_evaluation",
            "model_evaluation_results": evaluation,
            "stage_statuses": {
                **state.get("stage_statuses", {}),
                "model_evaluation": stage_status,
            },
            "stage_reasons": {
                **state.get("stage_reasons", {}),
                "model_evaluation": reason,
            },
        }
        self._persist({**state, **update})
        self._log_stage(
            state,
            "model_evaluation",
            stage_status,
            evaluated_model_count=len(models),
        )
        return update

    def _generate_insights(self, state: AgentState) -> dict[str, Any]:
        facts = insight_facts(
            state.get("analytics_results", {}),
            state.get("model_evaluation_results", {}),
        )
        fallback_used = False
        try:
            insights = render_insight(facts, self.llm_service.select_insight_facts(facts))
            reason = ""
        except (LLMServiceError, ValueError) as error:
            fallback_used = True
            insights = render_insight(facts)
            reason = (
                "The local model could not generate an explanation; "
                "a deterministic summary of verified results was used."
            )
            _LOGGER.warning(
                "workflow_insight_fallback",
                extra={
                    "workflow_id": state.get("workflow_id"),
                    "error_type": type(error).__name__,
                },
            )
        stage_status = (
            "completed_with_fallback" if fallback_used else "completed"
        )
        update = {
            "current_stage": "ai_insight_generation",
            "ai_insights": insights,
            "stage_statuses": {
                **state.get("stage_statuses", {}),
                "ai_insight_generation": stage_status,
            },
            "stage_reasons": {
                **state.get("stage_reasons", {}),
                "ai_insight_generation": reason,
            },
        }
        self._persist({**state, **update})
        self._log_stage(state, "ai_insight_generation", stage_status)
        return update

    def _publish_dashboard(self, state: AgentState) -> dict[str, Any]:
        upload_id = UUID(state["upload_id"])
        snapshot_id = uuid5(
            NAMESPACE_URL,
            f"campus-placement:dashboard-snapshot:{upload_id}",
        )
        provenance = self._validate_provenance(state, upload_id)
        snapshot_data = {
            "analytics_results": state.get("analytics_results", {}),
            "approved_requirement_results": state.get(
                "approved_requirement_results", []
            ),
            "model_results": state.get("model_results", {}),
            "model_evaluation_results": state.get(
                "model_evaluation_results", {}
            ),
            "ai_insights": state.get("ai_insights", {}),
            "provenance": provenance,
            "stage_statuses": state.get("stage_statuses", {}),
        }
        with self.session_factory.begin() as session:
            snapshot = session.get(DashboardSnapshot, snapshot_id)
            if snapshot is None:
                session.add(
                    DashboardSnapshot(
                        id=snapshot_id,
                        name=f"Placement workflow {upload_id}",
                        owner_user_id=(
                            UUID(state["actor_user_id"])
                            if state.get("actor_user_id")
                            else None
                        ),
                        filters={"uploaded_file_id": str(upload_id)},
                        snapshot_data=snapshot_data,
                    )
                )
            else:
                snapshot.snapshot_data = snapshot_data
        update = {
            "current_stage": "dashboard_publication",
            "dashboard_snapshot_id": str(snapshot_id),
            "provenance": provenance,
            "stage_statuses": {
                **state.get("stage_statuses", {}),
                "dashboard_publication": "completed",
            },
            "stage_reasons": {
                **state.get("stage_reasons", {}),
                "dashboard_publication": "",
            },
        }
        self._persist({**state, **update})
        self._log_stage(state, "dashboard_publication", "completed")
        return update

    def _unavailable_stage(
        self,
        state: AgentState,
        stage: str,
        reason: str,
        *,
        status: str = "unavailable",
    ) -> dict[str, Any]:
        update = {
            "current_stage": stage,
            "stage_statuses": {
                **state.get("stage_statuses", {}),
                stage: status,
            },
            "stage_reasons": {
                **state.get("stage_reasons", {}),
                stage: reason,
            },
        }
        next_state = {**state, **update}
        self._persist(next_state)
        self._log_stage(state, stage, status)
        return update

    def _mark_failed(self, state: AgentState) -> dict[str, Any]:
        self._persist(state, finished=True)
        return {}

    def _ingest(
        self, state: AgentState, *, use_resolved_mapping: bool = False
    ) -> IngestionResult:
        upload_id = UUID(state["upload_id"])
        with self.session_factory() as session:
            upload = session.get(UploadedFile, upload_id)
            if upload is None:
                raise DataIngestionError("The uploaded dataset no longer exists")
            path = self._stored_upload_path(upload)
            original_filename = upload.original_filename

        options = state.get("options", {})
        mapping = state.get("column_mappings", {}) if use_resolved_mapping else options.get("column_mapping")
        if not isinstance(mapping, dict):
            mapping = None
        return self.data_manager.ingestion.ingest(
            path,
            original_filename,
            sheet_name=options.get("sheet_name"),
            header_row=options.get("header_row"),
            column_mapping=mapping,
        )

    def _stored_upload_path(self, upload: UploadedFile) -> Path:
        key = PurePosixPath(upload.storage_key)
        if key.is_absolute() or any(part in {"", ".", ".."} for part in key.parts):
            raise DataIngestionError("The stored dataset location is invalid")
        root = self.data_manager.storage_dir.resolve()
        path = (root / Path(*key.parts)).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise DataIngestionError("The stored dataset is unavailable")
        return path

    @staticmethod
    def _inspection_summary(ingestion: IngestionResult) -> dict[str, Any]:
        return {
            "file_format": ingestion.inspection.file_format,
            "worksheet_names": list(ingestion.inspection.worksheet_names),
            "selected_worksheet": ingestion.inspection.selected_worksheet,
            "header_row_number": ingestion.inspection.header_row_number,
            "candidate_header_rows": [
                candidate.source_row_number
                for candidate in ingestion.inspection.header_row_candidates
            ],
            "columns": [
                {
                    "source_column_index": column.source_column_index,
                    "name": column.name[:160],
                    "inferred_type": column.inferred_type[:40],
                    "candidate_attributes": list(column.candidate_attributes),
                }
                for column in ingestion.inspection.columns
            ],
            "issue_codes": [issue.issue_code for issue in ingestion.issues],
        }

    @staticmethod
    def _clarification_summary(
        ingestion: IngestionResult,
        unresolved_fields: set[str],
        *,
        structure_ambiguous: bool,
        proposed_header_row: int | None,
        dataset_type_confirmation_required: bool,
        suggestion: dict[str, Any],
    ) -> dict[str, Any]:
        return {
            "type": "dataset_structure" if structure_ambiguous else "column_mapping",
            "message": (
                "Confirm the worksheet, header row, or dataset type before processing."
                if structure_ambiguous
                else "Resolve the ambiguous or required column mappings."
            ),
            "pending_fields": sorted(unresolved_fields),
            "worksheets": list(ingestion.inspection.worksheet_names),
            "candidate_header_rows": [
                candidate.source_row_number
                for candidate in ingestion.inspection.header_row_candidates
            ],
            "proposed_header_row": proposed_header_row,
            "dataset_type_confirmation_required": dataset_type_confirmation_required,
            "columns": [
                {
                    "source_column_index": column.source_column_index,
                    "name": column.name[:160],
                    "candidate_attributes": list(column.candidate_attributes),
                }
                for column in ingestion.inspection.columns
            ],
            "suggestion": suggestion,
            "issue_codes": [issue.issue_code for issue in ingestion.issues],
        }

    @staticmethod
    def _safe_student_id_header(name: str) -> bool:
        name = normalize_column_label(name)
        return bool(
            _STUDENT_IDENTIFIER_HEADER.search(name)
            and _IDENTIFIER_QUALIFIER.search(name)
            and not _SENSITIVE_HEADER.search(name)
        )

    @staticmethod
    def _safe_reviewer_student_id_header(name: str) -> bool:
        normalized = normalize_column_label(name)
        return bool(
            _REVIEWER_IDENTIFIER_HEADER.search(normalized)
            and _IDENTIFIER_QUALIFIER.search(normalized)
            and not _SENSITIVE_HEADER.search(normalized)
        )

    def _find_approved_structure_profile(
        self,
        inspection: DatasetInspection,
        *,
        current_workflow_id: UUID | None = None,
    ) -> dict[str, Any] | None:
        signature = tuple(
            (column.source_column_index, normalize_column_label(column.name))
            for column in inspection.columns
        )
        if not signature:
            return None
        with self.session_factory() as session:
            approved_action = (
                select(AuditLog.id)
                .where(
                    AuditLog.entity_type == "workflow_execution",
                    AuditLog.entity_id == WorkflowExecution.id,
                    AuditLog.action == "workflow.clarification_resolved",
                    AuditLog.details["action"].as_string() != "reprocess",
                )
                .exists()
            )
            reviewed_record = (
                select(ImportedPlacementRecord.id)
                .where(
                    ImportedPlacementRecord.uploaded_file_id == WorkflowExecution.uploaded_file_id,
                    ImportedPlacementRecord.classification == "valid",
                    ImportedPlacementRecord.reviewed_by_user_id.is_not(None),
                )
                .exists()
            )
            candidates = session.scalars(
                select(WorkflowExecution)
                .where(
                    WorkflowExecution.status.in_(
                        ("completed", "completed_with_unavailable_stages", "awaiting_clarification")
                    ),
                    approved_action | reviewed_record,
                )
                .order_by(
                    WorkflowExecution.finished_at.desc(),
                    WorkflowExecution.created_at.desc(),
                )
                .execution_options(yield_per=50)
            )
            for wf in candidates:
                if current_workflow_id is not None and wf.id == current_workflow_id:
                    continue
                if wf.uploaded_file_id is None:
                    continue
                wf_inspection = (wf.output_data or {}).get("inspection", {})
                wf_cols = wf_inspection.get("columns", [])
                if not isinstance(wf_cols, list):
                    continue
                wf_sig = tuple(
                    (
                        col.get("source_column_index"),
                        normalize_column_label(col.get("name", "")),
                    )
                    for col in wf_cols
                    if isinstance(col, dict)
                )
                if wf_sig != signature:
                    continue
                mappings = wf.column_mappings or {}
                if (
                    not isinstance(mappings, dict)
                    or "student_id" not in mappings
                    or "placement_status" not in mappings
                    or set(mappings).difference(CANONICAL_FIELDS)
                ):
                    continue
                valid_indices = {idx for idx, _ in signature}
                if any(
                    isinstance(idx, bool)
                    or not isinstance(idx, int)
                    or idx not in valid_indices
                    for idx in mappings.values()
                ) or len(set(mappings.values())) != len(mappings):
                    continue
                student_name = next(
                    (
                        col.name
                        for col in inspection.columns
                        if col.source_column_index == mappings["student_id"]
                    ),
                    "",
                )
                if not self._safe_reviewer_student_id_header(student_name):
                    continue

                reviewed_rows = session.scalars(
                    select(ImportedPlacementRecord.normalized_data).where(
                        ImportedPlacementRecord.uploaded_file_id
                        == wf.uploaded_file_id,
                        ImportedPlacementRecord.classification == "valid",
                        ImportedPlacementRecord.reviewed_by_user_id.is_not(
                            None
                        ),
                    )
                ).all()
                confirmed_units = (wf.output_data or {}).get("approved_dataset_units", {})

                scales = {
                    row.get("grading_scale")
                    for row in reviewed_rows
                    if isinstance(row, dict)
                    and row.get("cgpa") is not None
                    and row.get("grading_scale")
                }
                confirmed_scale = (
                    next(iter(scales))
                    if len(scales) == 1
                    and next(iter(scales))
                    in {"4-point", "10-point", "percentage"}
                    else None
                )
                units = {
                    row.get("annual_salary_unit")
                    for row in reviewed_rows
                    if isinstance(row, dict)
                    and row.get("annual_salary") is not None
                    and row.get("annual_salary_unit")
                }
                confirmed_unit = (
                    next(iter(units))
                    if len(units) == 1
                    and next(iter(units))
                    in {"INR/year", "USD/year", "EUR/year"}
                    else None
                )
                return {
                    "source_workflow_id": str(wf.id),
                    "source_upload_id": str(wf.uploaded_file_id),
                    "header_row": wf_inspection.get("header_row_number"),
                    "column_mappings": dict(mappings),
                    "confirmed_grading_scale": confirmed_units.get("confirmed_grading_scale", confirmed_scale),
                    "confirmed_salary_unit": confirmed_units.get("confirmed_salary_unit", confirmed_unit),
                }
        return None

    def _validate_provenance(
        self, state: AgentState, upload_id: UUID
    ) -> dict[str, Any]:
        options = state.get("options", {})
        reused = options.get("reused_approved_profile")
        declared = options.get("provenance")
        if not isinstance(declared, dict):
            declared = {}

        with self.session_factory() as session:
            rows = session.execute(
                select(
                    ImportedPlacementRecord.normalized_data,
                    ImportedPlacementRecord.reviewed_by_user_id,
                ).where(
                    ImportedPlacementRecord.uploaded_file_id == upload_id,
                    ImportedPlacementRecord.classification == "valid",
                )
            ).all()

        units = {
            norm.get("annual_salary_unit")
            for norm, _ in rows
            if isinstance(norm, dict) and norm.get("annual_salary_unit")
        }
        scales = {
            norm.get("grading_scale")
            for norm, _ in rows
            if isinstance(norm, dict) and norm.get("grading_scale")
        }
        has_reviewed = any(reviewer_id is not None for _, reviewer_id in rows)
        approved = options.get("approved_dataset_units", {})

        if not units:
            currency_status = "unverified"
        elif approved.get("confirmed_salary_unit"):
            currency_status = "reviewer_confirmed"
        elif reused and options.get("confirmed_salary_unit"):
            currency_status = "reused_from_approved_workflow"
        elif has_reviewed:
            currency_status = "reviewer_confirmed"
        else:
            currency_status = "explicit_in_source"

        if not scales:
            scale_status = "unverified"
        elif approved.get("confirmed_grading_scale"):
            scale_status = "reviewer_confirmed"
        elif reused and options.get("confirmed_grading_scale"):
            scale_status = "reused_from_approved_workflow"
        elif has_reviewed:
            scale_status = "reviewer_confirmed"
        else:
            scale_status = "explicit_in_source"

        license_value = (
            declared.get("license").strip()
            if isinstance(declared.get("license"), str)
            and declared.get("license").strip()
            else None
        )
        source_value = (
            declared.get("source").strip()
            if isinstance(declared.get("source"), str)
            and declared.get("source").strip()
            else None
        )
        return {
            "source": source_value,
            "source_status": "verified" if source_value else "unverified",
            "license": license_value,
            "license_status": "verified" if license_value else "unverified",
            "salary_units": sorted(units) if currency_status != "unverified" else [],
            "currency_status": currency_status,
            "grading_scales": sorted(scales) if scale_status != "unverified" else [],
            "grading_scale_status": scale_status,
            "reused_approved_profile": reused if isinstance(reused, dict) else None,
        }

    @staticmethod
    def _require_tool(
        state: AgentState, tool: ApprovedWorkflowTool
    ) -> None:
        tools = set(state.get("execution_plan", {}).get("tools", []))
        if tool.value not in tools:
            raise AgentWorkflowError(
                f"The validated execution plan did not authorize {tool.value}"
            )

    def _persist(self, state: AgentState, *, finished: bool = False) -> None:
        workflow_id = UUID(state["workflow_id"])
        now = datetime.now(timezone.utc)
        with self.session_factory.begin() as session:
            workflow = session.scalar(
                select(WorkflowExecution)
                .where(WorkflowExecution.id == workflow_id)
                .with_for_update()
            )
            if workflow is None:
                raise AgentWorkflowError("The workflow record no longer exists")
            workflow.current_stage = state.get("current_stage")
            workflow.status = state.get("execution_status", workflow.status)
            workflow.column_mappings = state.get("column_mappings", {})
            workflow.available_attributes = state.get("available_attributes", [])
            workflow.missing_attributes = state.get("missing_attributes", [])
            workflow.validation_results = state.get("validation_results", {})
            workflow.accepted_record_count = state.get("accepted_record_count", 0)
            workflow.rejected_record_count = state.get("rejected_record_count", 0)
            workflow.retry_count = state.get("retry_count", workflow.retry_count)
            workflow.error_details = state.get("error_details", {})
            workflow.error_message = (
                workflow.error_details.get("message")
                if workflow.error_details
                else None
            )
            previous_progress = (workflow.output_data or {}).get(
                "progress_percent", 0
            )
            workflow.output_data = {
                **(workflow.output_data or {}),
                "progress_percent": _PROGRESS.get(
                    state.get("current_stage", ""), previous_progress
                ),
                "stage_statuses": state.get("stage_statuses", {}),
                "stage_reasons": state.get("stage_reasons", {}),
                "inspection": state.get("inspection", {}),
                "understanding": state.get("understanding", {}),
                "execution_plan": state.get("execution_plan", {}),
                "clarification_details": state.get(
                    "clarification_details", {}
                ),
                "preprocessing_results": state.get(
                    "preprocessing_results", {}
                ),
                "analytics_results": state.get("analytics_results", {}),
                "approved_requirement_results": state.get(
                    "approved_requirement_results", []
                ),
                "model_results": state.get("model_results", {}),
                "model_evaluation_results": state.get(
                    "model_evaluation_results", {}
                ),
                "ai_insights": state.get("ai_insights", {}),
                "provenance": state.get("provenance", {}),
                "approved_dataset_units": state.get("options", {}).get("approved_dataset_units", {}),
                "dashboard_snapshot_id": state.get(
                    "dashboard_snapshot_id", ""
                ),
            }
            if workflow.started_at is None and state.get("execution_status") == "running":
                workflow.started_at = now
            if finished:
                workflow.finished_at = now

    @staticmethod
    def _log_stage(
        state: AgentState,
        stage: str,
        status: str,
        **fields: Any,
    ) -> None:
        _LOGGER.info(
            "workflow_stage",
            extra={
                "workflow_id": state.get("workflow_id"),
                "upload_id": state.get("upload_id"),
                "stage": stage,
                "stage_status": status,
                **fields,
            },
        )

    def finalize(self, state: AgentState) -> None:
        if state.get("execution_status") in {
            "awaiting_clarification",
            "failed",
        }:
            return
        stages = state.get("stage_statuses", {})
        status = (
            "completed_with_unavailable_stages"
            if any(value in {"unavailable", "insufficient_training_data"} for value in stages.values())
            else "completed"
        )
        completed = {
            **state,
            "current_stage": "completed",
            "execution_status": status,
            "stage_statuses": {**stages, "workflow": "completed"},
        }
        self._persist(completed, finished=True)
        workflow_id = UUID(state["workflow_id"])
        upload_id = UUID(state["upload_id"])
        with self.session_factory.begin() as session:
            session.add(
                AuditLog(
                    actor_user_id=(
                        UUID(state["actor_user_id"])
                        if state.get("actor_user_id")
                        else None
                    ),
                    action="workflow.completed",
                    entity_type="workflow_execution",
                    entity_id=workflow_id,
                    details={
                        "uploaded_file_id": str(upload_id),
                        "status": status,
                        "accepted_record_count": state.get(
                            "accepted_record_count", 0
                        ),
                        "rejected_record_count": state.get(
                            "rejected_record_count", 0
                        ),
                    },
                )
            )
