import logging
from datetime import datetime, timezone
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from .analytics import PlacementAnalyticsService
from .database import get_engine
from .llm_service import ApprovedToolName, RequirementUnderstanding
from .models import AnalyticsResult, ApprovedAnalyticalRequirement


_LOGGER = logging.getLogger(__name__)

ANALYSIS_TO_TOOL: dict[str, ApprovedToolName] = {
    "placement_rate": ApprovedToolName.PLACEMENT_RATE_SUMMARY,
    "salary_distribution": ApprovedToolName.SALARY_DISTRIBUTION_SUMMARY,
    "average_salary": ApprovedToolName.AVERAGE_SALARY_COMPARISON,
    "skill_frequency": ApprovedToolName.SKILL_FREQUENCY_SUMMARY,
    "cohort_comparison": ApprovedToolName.COHORT_COMPARISON,
    "branch_comparison": ApprovedToolName.BRANCH_COMPARISON,
}


class RequirementManager:
    """Loads, validates, executes, and persists approved analytical requirements."""

    def __init__(
        self,
        engine: Engine | None = None,
        *,
        analytics_service: PlacementAnalyticsService | None = None,
    ):
        self.engine = engine or (
            analytics_service.engine if analytics_service is not None else get_engine()
        )
        self.session_factory = sessionmaker(
            bind=self.engine, expire_on_commit=False
        )
        self.analytics_service = analytics_service or PlacementAnalyticsService(
            self.engine
        )

    def load_approved_requirements(
        self, session: Session | None = None
    ) -> list[ApprovedAnalyticalRequirement]:
        statement = (
            select(ApprovedAnalyticalRequirement)
            .where(ApprovedAnalyticalRequirement.status == "approved")
            .order_by(
                ApprovedAnalyticalRequirement.created_at.asc(),
                ApprovedAnalyticalRequirement.version.asc(),
                ApprovedAnalyticalRequirement.id.asc(),
            )
        )
        if session is not None:
            return list(session.scalars(statement).all())
        with self.session_factory() as own_session:
            return list(own_session.scalars(statement).all())

    @staticmethod
    def validate_specification(
        requirement: ApprovedAnalyticalRequirement,
    ) -> tuple[RequirementUnderstanding, ApprovedToolName]:
        specification = RequirementUnderstanding.model_validate(
            requirement.specification
        )
        if not specification.supported or specification.needs_clarification:
            raise ValueError("The approved configuration is not executable")
        tool = ANALYSIS_TO_TOOL.get(specification.analysis_type)
        if tool is None:
            raise ValueError("The selected analysis is not supported")
        return specification, tool

    @staticmethod
    def analytics_result_id(
        requirement_id: UUID,
        *,
        uploaded_file_id: UUID | None = None,
    ) -> UUID:
        scope_key = (
            f"upload-analytics:approved-requirement:{uploaded_file_id}:{requirement_id}"
            if uploaded_file_id is not None
            else f"global-analytics:approved-requirement:{requirement_id}"
        )
        return uuid5(NAMESPACE_URL, f"campus-placement:{scope_key}")

    def execute_requirement(
        self,
        requirement: ApprovedAnalyticalRequirement,
        *,
        uploaded_file_id: UUID | None = None,
        actor_user_id: UUID | None = None,
        persist_result: bool = True,
    ) -> dict[str, Any]:
        specification, tool = self.validate_specification(requirement)
        filters_python = [
            item.model_dump(mode="python") for item in specification.filters
        ]
        filters_json = [
            item.model_dump(mode="json") for item in specification.filters
        ]
        tool_result = self.analytics_service.execute_tool(
            tool,
            group_by=specification.group_by,
            uploaded_file_id=uploaded_file_id,
            filters=filters_python,
        )

        result_id: UUID | None = None
        if persist_result:
            result_id = self.analytics_result_id(
                requirement.id,
                uploaded_file_id=uploaded_file_id,
            )
            parameters = {
                "scope": (
                    "accepted_records_in_upload"
                    if uploaded_file_id is not None
                    else "all_accepted_records"
                ),
                "requirement_id": str(requirement.id),
                "title": requirement.title,
                "version": requirement.version,
                "tool_name": tool.value,
                "group_by": list(specification.group_by),
                "filters": filters_json,
            }
            analysis_type = f"approved_requirement:{specification.analysis_type}"
            now = datetime.now(timezone.utc)
            with self.session_factory.begin() as session:
                snapshot = session.get(AnalyticsResult, result_id)
                if snapshot is None:
                    session.add(
                        AnalyticsResult(
                            id=result_id,
                            uploaded_file_id=uploaded_file_id,
                            created_by_user_id=actor_user_id,
                            analysis_type=analysis_type,
                            parameters=parameters,
                            results=tool_result,
                            generated_at=now,
                        )
                    )
                else:
                    snapshot.uploaded_file_id = uploaded_file_id
                    snapshot.analysis_type = analysis_type
                    snapshot.parameters = parameters
                    snapshot.results = tool_result
                    snapshot.generated_at = now

        return {
            "requirement_id": str(requirement.id),
            "title": requirement.title,
            "version": requirement.version,
            "analysis_type": specification.analysis_type,
            "tool_name": tool.value,
            "group_by": list(specification.group_by),
            "filters": filters_json,
            "analytics_result_id": str(result_id) if result_id is not None else None,
            "status": "completed",
            "accepted_record_count": tool_result["accepted_record_count"],
            "results": tool_result["results"],
            "tool_output": tool_result,
        }

    def execute_approved_requirements(
        self,
        *,
        uploaded_file_id: UUID | None = None,
        actor_user_id: UUID | None = None,
    ) -> list[dict[str, Any]]:
        requirements = self.load_approved_requirements()
        executed: list[dict[str, Any]] = []
        for requirement in requirements:
            try:
                outcome = self.execute_requirement(
                    requirement,
                    uploaded_file_id=uploaded_file_id,
                    actor_user_id=actor_user_id,
                    persist_result=True,
                )
                outcome.pop("tool_output", None)
                executed.append(outcome)
            except (ValidationError, ValueError) as error:
                _LOGGER.warning(
                    "approved_requirement_execution_failed",
                    extra={
                        "requirement_id": str(requirement.id),
                        "uploaded_file_id": (
                            str(uploaded_file_id) if uploaded_file_id else None
                        ),
                        "error_type": type(error).__name__,
                    },
                )
                executed.append(
                    {
                        "requirement_id": str(requirement.id),
                        "title": requirement.title,
                        "version": requirement.version,
                        "status": "failed",
                        "error": str(error)[:300],
                    }
                )
        return executed
