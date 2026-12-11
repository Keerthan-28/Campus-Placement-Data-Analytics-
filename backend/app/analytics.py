from typing import Any, Mapping, Sequence
from uuid import UUID

from sqlalchemy import (
    JSON,
    String,
    case,
    cast,
    func,
    literal,
    select,
    true,
)
from sqlalchemy.engine import Engine
from sqlalchemy.orm import sessionmaker

from .database import get_engine
from .data_ingestion import normalize_column_label
from .llm_service import ApprovedToolName
from .models import ImportedPlacementRecord, UploadedFile


_GROUP_DIMENSIONS = frozenset(
    {"branch", "cohort", "placement_status", "grading_scale"}
)
_PLACEMENT_STATUSES = ("Placed", "Not Placed")
_MAX_SKILL_ROWS = 50
_INTERNSHIP_INDICATOR_HEADERS = {"internship", "internships", "internship experience", "has internship"}


class PlacementAnalyticsService:
    def __init__(self, engine: Engine | None = None):
        self.engine = engine or get_engine()
        self.session_factory = sessionmaker(
            bind=self.engine, expire_on_commit=False
        )

    def summarize(
        self,
        uploaded_file_id: UUID | None = None,
        *,
        filters: Mapping[str, str | None] | Sequence[Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        with self.session_factory() as session:
            all_records = self._accepted_records(uploaded_file_id)
            records = self._apply_filters(all_records, filters)
            placement = self._placement_summary(session, records)
            internship_stats = self._numeric_statistics(
                session, records, "internship_count"
            )
            participation = self._internship_participation(
                session, records, placement["accepted_record_count"], internship_stats["count"]
            )
            skill_frequency = self._skill_frequency(session, records)
            skills_available = bool(skill_frequency) or self._explicit_no_skills(session, records)
            unavailable = [
                attr
                for attr, avail in (
                    ("internship_count", internship_stats["count"] > 0),
                    ("skills", skills_available),
                )
                if not avail
            ]
            return {
                **placement,
                "unique_student_count": placement["accepted_record_count"],
                "filter_options": {
                    dimension: self._filter_options(
                        session, all_records, dimension
                    )
                    for dimension in (
                        "branch",
                        "cohort",
                        "placement_status",
                        "grading_scale",
                    )
                },
                "by_branch": self._grouped_placement(
                    session, records, ("branch",)
                ),
                "by_cohort": self._grouped_placement(
                    session, records, ("cohort",)
                ),
                "salary_statistics": self._salary_statistics(session, records),
                "average_salary_by_branch": self._grouped_salary(
                    session, records, ("branch",)
                ),
                "average_salary_by_cohort": self._grouped_salary(
                    session, records, ("cohort",)
                ),
                "cgpa_statistics_by_grading_scale": self._numeric_statistics_by(
                    session, records, "cgpa", "grading_scale"
                ),
                "internship_statistics": {
                    **internship_stats,
                    "available": participation["with_internship"] + participation["without_internship"] > 0,
                    "participation": participation,
                },
                "skill_frequency": skill_frequency,
                "skills_available": skills_available,
                "unavailable_attributes": unavailable,
            }

    def execute_tool(
        self,
        tool: ApprovedToolName,
        *,
        group_by: Sequence[str] = (),
        uploaded_file_id: UUID | None = None,
        filters: Sequence[Mapping[str, Any]] = (),
    ) -> dict[str, Any]:
        dimensions = tuple(group_by)
        self._validate_dimensions(dimensions)
        summary = self.summarize(uploaded_file_id, filters=filters)

        if tool is ApprovedToolName.PLACEMENT_RATE_SUMMARY:
            results = {
                "accepted_record_count": summary["accepted_record_count"],
                "placement_counts": summary["placement_counts"],
                "placement_percentage": summary["placement_percentage"],
            }
            if dimensions:
                results["grouped_placement"] = self.grouped_placement(
                    dimensions,
                    uploaded_file_id=uploaded_file_id,
                    filters=filters,
                )
        elif tool is ApprovedToolName.SALARY_DISTRIBUTION_SUMMARY:
            results = {"salary_statistics": summary["salary_statistics"]}
        elif tool is ApprovedToolName.AVERAGE_SALARY_COMPARISON:
            results = {
                "average_salary_comparison": self.grouped_salary(
                    dimensions or ("branch",),
                    uploaded_file_id=uploaded_file_id,
                    filters=filters,
                )
            }
        elif tool is ApprovedToolName.SKILL_FREQUENCY_SUMMARY:
            results = {
                "skill_frequency": summary["skill_frequency"],
                "skills_available": summary["skills_available"],
            }
        elif tool is ApprovedToolName.COHORT_COMPARISON:
            results = {
                "cohort_comparison": self.grouped_placement(
                    dimensions or ("cohort",),
                    uploaded_file_id=uploaded_file_id,
                    filters=filters,
                )
            }
        elif tool is ApprovedToolName.BRANCH_COMPARISON:
            results = {
                "branch_comparison": self.grouped_placement(
                    dimensions or ("branch",),
                    uploaded_file_id=uploaded_file_id,
                    filters=filters,
                )
            }
        else:
            raise ValueError("The requested analytics tool is not supported")

        return {
            "tool_name": tool.value,
            "group_by": list(dimensions),
            "accepted_record_count": summary["accepted_record_count"],
            "results": results,
        }

    def grouped_placement(
        self,
        dimensions: Sequence[str],
        *,
        uploaded_file_id: UUID | None = None,
        filters: Mapping[str, str | None] | Sequence[Mapping[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        with self.session_factory() as session:
            records = self._accepted_records(uploaded_file_id)
            records = self._apply_filters(records, filters)
            return self._grouped_placement(session, records, dimensions)

    def grouped_salary(
        self,
        dimensions: Sequence[str],
        *,
        uploaded_file_id: UUID | None = None,
        filters: Mapping[str, str | None] | Sequence[Mapping[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        with self.session_factory() as session:
            records = self._accepted_records(uploaded_file_id)
            records = self._apply_filters(records, filters)
            return self._grouped_salary(session, records, dimensions)

    @staticmethod
    def _apply_filters(records, filters):
        if not filters:
            return records
        if isinstance(filters, Mapping):
            entries = [
                {"field": field, "operator": "equals", "value": value}
                for field, value in filters.items()
                if value is not None
            ]
        elif isinstance(filters, Sequence) and not isinstance(filters, (str, bytes)):
            entries = list(filters)
        else:
            raise ValueError("Analytics filters must be a mapping or a list")

        conditions = []
        for item in entries:
            if not isinstance(item, Mapping):
                raise ValueError("Each analytics filter must be an object")
            field = item.get("field")
            operator = item.get("operator")
            value = item.get("value")
            if field not in _GROUP_DIMENSIONS or operator not in {
                "equals",
                "not_equals",
                "in",
            }:
                raise ValueError("An analytics filter is unsupported")
            expression = func.lower(
                func.trim(
                    func.coalesce(
                        func.nullif(getattr(records.c, field), ""),
                        "Unspecified",
                    )
                )
            )
            if operator == "in":
                values = value if isinstance(value, list) else None
                if not values or len(values) > 50:
                    raise ValueError("An 'in' filter requires 1 to 50 values")
                normalized = [
                    PlacementAnalyticsService._filter_value(entry)
                    for entry in values
                ]
                conditions.append(expression.in_(normalized))
            else:
                normalized = PlacementAnalyticsService._filter_value(value)
                conditions.append(
                    expression == normalized
                    if operator == "equals"
                    else expression != normalized
                )
        return select(records).where(*conditions).subquery()

    @staticmethod
    def _filter_value(value: Any) -> str:
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            raise ValueError("Analytics filter values must be text or numbers")
        normalized = str(value).strip().casefold()
        if not normalized or len(normalized) > 120:
            raise ValueError("Analytics filter values must contain 1 to 120 characters")
        return normalized

    @staticmethod
    def _filter_options(session, records, dimension: str) -> list[str]:
        expression = PlacementAnalyticsService._dimension_expression(
            records, dimension
        )
        return [
            row[dimension]
            for row in session.execute(
                select(expression).distinct().order_by(expression)
            ).mappings()
        ]

    def _accepted_records(self, uploaded_file_id: UUID | None):
        record = ImportedPlacementRecord
        data = record.normalized_data
        ranked = (
            select(
                record.student_number.label("student_number"),
                cast(data["branch"].as_string(), String).label("branch"),
                cast(data["cohort"].as_string(), String).label("cohort"),
                cast(data["placement_status"].as_string(), String).label(
                    "placement_status"
                ),
                cast(data["grading_scale"].as_string(), String).label(
                    "grading_scale"
                ),
                data["annual_salary"].as_float().label("annual_salary"),
                cast(data["annual_salary_unit"].as_string(), String).label(
                    "annual_salary_unit"
                ),
                data["cgpa"].as_float().label("cgpa"),
                data["internship_count"].as_float().label("internship_count"),
                record.raw_data.label("raw_data"),
                data["skills"].label("skills"),
                func.row_number()
                .over(
                    partition_by=func.lower(func.trim(record.student_number)),
                    order_by=(
                        UploadedFile.uploaded_at.desc(),
                        record.updated_at.desc(),
                        record.id.desc(),
                    ),
                )
                .label("student_rank"),
            )
            .join(UploadedFile, UploadedFile.id == record.uploaded_file_id)
            .where(record.classification == "valid")
        )
        if uploaded_file_id is not None:
            ranked = ranked.where(record.uploaded_file_id == uploaded_file_id)
        ranked_records = ranked.subquery()
        return (
            select(
                ranked_records.c.student_number,
                ranked_records.c.branch,
                ranked_records.c.cohort,
                ranked_records.c.placement_status,
                ranked_records.c.grading_scale,
                ranked_records.c.annual_salary,
                ranked_records.c.annual_salary_unit,
                ranked_records.c.cgpa,
                ranked_records.c.internship_count,
                ranked_records.c.raw_data,
                ranked_records.c.skills,
            )
            .where(ranked_records.c.student_rank == 1)
            .subquery()
        )

    def _placement_summary(self, session, records) -> dict[str, Any]:
        placed = func.sum(
            case((records.c.placement_status == "Placed", 1), else_=0)
        )
        not_placed = func.sum(
            case((records.c.placement_status == "Not Placed", 1), else_=0)
        )
        count, placed_count, not_placed_count = session.execute(
            select(func.count(), placed, not_placed)
        ).one()
        count = int(count or 0)
        placed_count = int(placed_count or 0)
        not_placed_count = int(not_placed_count or 0)
        return {
            "accepted_record_count": count,
            "placement_counts": {
                "Placed": placed_count,
                "Not Placed": not_placed_count,
            },
            "placement_percentage": (
                round(placed_count * 100.0 / count, 2) if count else None
            ),
        }

    def _grouped_placement(
        self,
        session,
        records,
        dimensions: Sequence[str],
    ) -> list[dict[str, Any]]:
        self._validate_dimensions(dimensions)
        dimension_exprs = [
            self._dimension_expression(records, dimension)
            for dimension in dimensions
        ]
        placed = func.sum(
            case((records.c.placement_status == "Placed", 1), else_=0)
        )
        not_placed = func.sum(
            case((records.c.placement_status == "Not Placed", 1), else_=0)
        )
        statement = select(
            *dimension_exprs,
            func.count().label("accepted_record_count"),
            placed.label("placed_count"),
            not_placed.label("not_placed_count"),
        )
        if dimensions:
            statement = statement.group_by(*dimension_exprs).order_by(
                *dimension_exprs
            )
        rows = session.execute(statement).mappings().all()
        results = []
        for row in rows:
            count = int(row["accepted_record_count"] or 0)
            placed_count = int(row["placed_count"] or 0)
            result = {dimension: row[dimension] for dimension in dimensions}
            result.update(
                {
                    "accepted_record_count": count,
                    "placement_counts": {
                        "Placed": placed_count,
                        "Not Placed": int(row["not_placed_count"] or 0),
                    },
                    "placement_percentage": (
                        round(placed_count * 100.0 / count, 2) if count else None
                    ),
                }
            )
            results.append(result)
        return results

    def _salary_statistics(self, session, records) -> dict[str, Any]:
        unit = self._salary_unit_expression(records)
        statement = (
            select(
                unit.label("unit"),
                func.count(records.c.annual_salary).label("count"),
                func.avg(records.c.annual_salary).label("mean"),
                func.min(records.c.annual_salary).label("min"),
                func.max(records.c.annual_salary).label("max"),
            )
            .where(records.c.annual_salary.is_not(None))
            .group_by(unit)
            .order_by(unit)
        )
        return {
            row["unit"]: self._statistics_from_row(row)
            for row in session.execute(statement).mappings()
        }

    def _grouped_salary(
        self,
        session,
        records,
        dimensions: Sequence[str],
    ) -> list[dict[str, Any]]:
        self._validate_dimensions(dimensions)
        dimension_exprs = [
            self._dimension_expression(records, dimension)
            for dimension in dimensions
        ]
        unit = self._salary_unit_expression(records)
        statement = (
            select(
                *dimension_exprs,
                unit.label("unit"),
                func.count(records.c.annual_salary).label("count"),
                func.avg(records.c.annual_salary).label("mean"),
            )
            .where(records.c.annual_salary.is_not(None))
            .group_by(*dimension_exprs, unit)
            .order_by(*dimension_exprs, unit)
        )
        grouped: dict[tuple[Any, ...], dict[str, Any]] = {}
        for row in session.execute(statement).mappings():
            key = tuple(row[dimension] for dimension in dimensions)
            result = grouped.setdefault(
                key,
                {
                    **dict(zip(dimensions, key)),
                    "average_salary_by_unit": {},
                    "salary_counts_by_unit": {},
                },
            )
            result["average_salary_by_unit"][row["unit"]] = self._as_float(
                row["mean"]
            )
            result["salary_counts_by_unit"][row["unit"]] = int(row["count"])
        return list(grouped.values())

    def _numeric_statistics_by(
        self,
        session,
        records,
        field: str,
        dimension: str,
    ) -> dict[str, Any]:
        values = getattr(records.c, field)
        group = self._dimension_expression(records, dimension)
        statement = (
            select(
                group.label(dimension),
                func.count(values).label("count"),
                func.avg(values).label("mean"),
                func.min(values).label("min"),
                func.max(values).label("max"),
            )
            .where(values.is_not(None))
            .group_by(group)
            .order_by(group)
        )
        return {
            row[dimension]: self._statistics_from_row(row)
            for row in session.execute(statement).mappings()
        }

    def _numeric_statistics(self, session, records, field: str) -> dict[str, Any]:
        values = getattr(records.c, field)
        statement = select(
            func.count(values).label("count"),
            func.avg(values).label("mean"),
            func.min(values).label("min"),
            func.max(values).label("max"),
        ).where(values.is_not(None))
        return self._statistics_from_row(session.execute(statement).mappings().one())

    def _internship_participation(self, session, records, total: int, numeric_count: int) -> dict[str, int]:
        count = records.c.internship_count
        with_internship = session.scalar(
            select(func.count()).select_from(records).where(count > 0)
        )
        without_internship = numeric_count - with_internship
        missing_counts = select(records.c.raw_data).where(count.is_(None))
        for raw in session.scalars(missing_counts.execution_options(yield_per=500)):
            answers = set()
            columns = raw.get("columns", []) if isinstance(raw, dict) else []
            for column in columns or []:
                if not isinstance(column, dict) or normalize_column_label(
                    column.get("column_name", "")
                ) not in _INTERNSHIP_INDICATOR_HEADERS:
                    continue
                value = str(column.get("value")).strip().casefold()
                if value in {"yes", "true"}:
                    answers.add(True)
                elif value in {"no", "false"}:
                    answers.add(False)
            with_internship += answers == {True}
            without_internship += answers == {False}
        return {
            "with_internship": with_internship,
            "without_internship": without_internship,
            "unknown": total - with_internship - without_internship,
        }

    def _skill_frequency(self, session, records) -> list[dict[str, Any]]:
        if self.engine.dialect.name == "sqlite":
            skill_rows = func.json_each(records.c.skills).table_valued(
                "key", "value"
            ).alias("skill_rows")
            skill = cast(skill_rows.c.value, String)
        elif self.engine.dialect.name == "postgresql":
            skills_array = case(
                (
                    func.json_typeof(records.c.skills) == "array",
                    records.c.skills,
                ),
                else_=cast(literal("[]"), JSON),
            )
            skill_rows = func.json_array_elements_text(
                skills_array
            ).table_valued("value").alias("skill_rows")
            skill = skill_rows.c.value
        else:
            raise RuntimeError(
                f"Skill analytics are unsupported for {self.engine.dialect.name}"
            )

        normalized = func.lower(func.trim(skill))
        statement = (
            select(
                normalized.label("normalized_skill"),
                func.min(func.trim(skill)).label("skill"),
                func.count(
                    func.distinct(records.c.student_number)
                ).label("student_count"),
            )
            .select_from(records.join(skill_rows, true()))
            .where(
                skill.is_not(None),
                skill.regexp_match(
                    "[[:alpha:]]" if self.engine.dialect.name == "postgresql" else r"[^\W\d_]"
                ),
            )
            .group_by(normalized)
            .order_by(func.count(func.distinct(records.c.student_number)).desc(), normalized)
            .limit(_MAX_SKILL_ROWS)
        )
        return [
            {
                "skill": row["skill"],
                "student_count": int(row["student_count"]),
            }
            for row in session.execute(statement).mappings()
        ]

    def _explicit_no_skills(self, session, records) -> bool:
        if self.engine.dialect.name == "postgresql":
            kind = func.json_typeof(records.c.skills)
            values = case((kind == "array", records.c.skills), else_=cast(literal("[]"), JSON))
            length = func.json_array_length(values)
        elif self.engine.dialect.name == "sqlite":
            kind = func.json_type(records.c.skills)
            length = func.json_array_length(records.c.skills)
        else:
            return False
        count = session.scalar(
            select(func.count())
            .select_from(records)
            .where(kind == "array", length == 0)
        )
        return int(count or 0) > 0

    @staticmethod
    def _dimension_expression(records, dimension: str):
        PlacementAnalyticsService._validate_dimensions((dimension,))
        value = getattr(records.c, dimension)
        return func.coalesce(func.nullif(value, ""), "Unspecified").label(
            dimension
        )

    @staticmethod
    def _salary_unit_expression(records):
        return func.coalesce(
            func.nullif(records.c.annual_salary_unit, ""),
            "Unspecified",
        )

    @staticmethod
    def _statistics_from_row(row) -> dict[str, Any]:
        return {
            "count": int(row["count"] or 0),
            "mean": PlacementAnalyticsService._as_float(row["mean"]),
            "min": PlacementAnalyticsService._as_float(row["min"]),
            "max": PlacementAnalyticsService._as_float(row["max"]),
        }

    @staticmethod
    def _as_float(value: Any) -> float | None:
        return round(float(value), 2) if value is not None else None

    @staticmethod
    def _validate_dimensions(dimensions: Sequence[str]) -> None:
        if len(set(dimensions)) != len(dimensions) or not set(dimensions).issubset(
            _GROUP_DIMENSIONS
        ):
            raise ValueError("One or more analytics dimensions are unsupported")
