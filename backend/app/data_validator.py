import math
import unicodedata
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from numbers import Real
from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd
import pandera.pandas as pa
from pandera.errors import SchemaErrors

from .data_ingestion import CANONICAL_FIELDS, DataIssue
from .data_preprocessor import DataPreprocessingResult


class RecordClassification(str, Enum):
    VALID = "valid"
    INVALID = "invalid"
    REQUIRES_CLARIFICATION = "requires_clarification"


@dataclass(frozen=True)
class ValidatedPlacementRecord:
    source_row_number: int
    classification: RecordClassification
    raw_data: dict[str, Any]
    normalized_data: dict[str, Any]
    issues: tuple[DataIssue, ...]


@dataclass(frozen=True)
class DataValidationBatch:
    records: tuple[ValidatedPlacementRecord, ...]
    global_issues: tuple[DataIssue, ...]


_CANONICAL_DATA_FIELDS = (*CANONICAL_FIELDS, "annual_salary_unit")
_SUPPORTED_PLACEMENT_STATUSES = {"Placed", "Not Placed"}
_SUPPORTED_SALARY_UNITS = {"INR/year", "USD/year", "EUR/year"}
_SCALE_MAXIMUMS = {
    "4-point": 4.0,
    "10-point": 10.0,
    "percentage": 100.0,
}
_MAPPING_CLARIFICATION_CODES = {
    "ambiguous_column_mapping",
    "ambiguous_header_row",
    "ambiguous_worksheet_selection",
    "header_row_not_detected",
    "no_canonical_columns_matched",
}


def _is_missing(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip().casefold() in {"", "-", "na", "n/a", "nan", "none", "null"}
    try:
        missing = pd.isna(value)
    except (TypeError, ValueError):
        return False
    return bool(missing) if isinstance(missing, (bool, np.bool_)) else False


def _valid_nonempty_string(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _valid_nonnegative_number(value: Any) -> bool:
    if _is_missing(value):
        return True
    if isinstance(value, bool) or not isinstance(value, (Real, Decimal, np.number)):
        return False
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return False
    return math.isfinite(number) and number >= 0


def _valid_nonnegative_integer(value: Any) -> bool:
    if _is_missing(value):
        return True
    if isinstance(value, bool) or not isinstance(value, (Real, Decimal, np.number)):
        return False
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return False
    return math.isfinite(number) and number >= 0 and number.is_integer()


PLACEMENT_RECORD_SCHEMA = pa.DataFrameSchema(
    {
        "student_id": pa.Column(
            object,
            nullable=True,
            checks=pa.Check(_valid_nonempty_string, element_wise=True),
        ),
        "cohort": pa.Column(object, nullable=True),
        "branch": pa.Column(object, nullable=True),
        "cgpa": pa.Column(
            object,
            nullable=True,
            checks=pa.Check(_valid_nonnegative_number, element_wise=True),
        ),
        "grading_scale": pa.Column(object, nullable=True),
        "internship_count": pa.Column(
            object,
            nullable=True,
            checks=pa.Check(_valid_nonnegative_integer, element_wise=True),
        ),
        "skills": pa.Column(object, nullable=True),
        "placement_status": pa.Column(
            object,
            nullable=True,
            checks=pa.Check(
                lambda value: value in _SUPPORTED_PLACEMENT_STATUSES,
                element_wise=True,
            ),
        ),
        "annual_salary": pa.Column(
            object,
            nullable=True,
            checks=pa.Check(_valid_nonnegative_number, element_wise=True),
        ),
        "annual_salary_unit": pa.Column(object, nullable=True),
    },
    strict=False,
)


class DataValidator:
    def validate(
        self, preprocessing: DataPreprocessingResult
    ) -> DataValidationBatch:
        global_issues = tuple(
            issue for issue in preprocessing.issues if issue.source_row_number is None
            and not (
                issue.issue_code == "ambiguous_column_mapping"
                and issue.details.get("canonical_attribute") not in {"student_id", "placement_status"}
                and issue.details.get("canonical_attribute") is not None
            )
        )
        issues_by_row: dict[int, list[DataIssue]] = {}
        for issue in preprocessing.issues:
            if issue.source_row_number is not None:
                issues_by_row.setdefault(issue.source_row_number, []).append(issue)

        rows: list[ValidatedPlacementRecord] = []
        seen_ids: dict[str, list[int]] = {}
        grouped: dict[str, int] = {}
        processed = preprocessing.processed_frame
        for _, row in processed.iterrows():
            source_row_number = int(row["source_row_number"])
            normalized = {
                field_name: self._json_value(row.get(field_name))
                for field_name in _CANONICAL_DATA_FIELDS
            }
            raw_data = self._raw_row(preprocessing, source_row_number)
            row_issues = list(issues_by_row.get(source_row_number, ()))
            for issue in tuple(row_issues):
                if issue.issue_code == "unknown_grading_scale":
                    if not _valid_nonnegative_number(normalized["cgpa"]):
                        continue
                    normalized["cgpa"] = normalized["grading_scale"] = None
                elif issue.issue_code == "unknown_salary_unit" and issue.details.get("unit_incomplete"):
                    normalized["annual_salary"] = normalized["annual_salary_unit"] = None
                else:
                    continue
                row_issues.remove(issue)
                grouped[issue.issue_code] = grouped.get(issue.issue_code, 0) + 1
            row_issues.extend(
                self._for_source_row(issue, source_row_number)
                for issue in global_issues
                if issue.issue_code in _MAPPING_CLARIFICATION_CODES
            )
            result = self.validate_record(
                normalized,
                source_row_number=source_row_number,
                raw_data=raw_data,
                prior_issues=row_issues,
            )
            rows.append(result)
            student_id = self._identity_key(normalized.get("student_id"))
            if student_id:
                seen_ids.setdefault(student_id, []).append(len(rows) - 1)

        for student_id, row_indexes in seen_ids.items():
            if len(row_indexes) < 2:
                continue
            for row_index in row_indexes:
                record = rows[row_index]
                duplicate_issue = DataIssue(
                    issue_code="duplicate_student_identifier",
                    message="Multiple distinct source rows use the same student identifier.",
                    severity="clarification",
                    column_name="Student ID",
                    source_row_number=record.source_row_number,
                    details={"student_id": record.normalized_data["student_id"]},
                )
                rows[row_index] = self._with_issue(record, duplicate_issue)

        for source_row_number in preprocessing.duplicate_source_rows:
            raw_data = self._raw_row(preprocessing, source_row_number)
            normalized = self._duplicate_row_normalized_data(
                preprocessing, source_row_number
            )
            duplicate_issue = DataIssue(
                issue_code="duplicate_source_row",
                message="This row duplicates an earlier source row and was not accepted.",
                severity="error",
                source_row_number=source_row_number,
            )
            rows.append(
                self.validate_record(
                    normalized,
                    source_row_number=source_row_number,
                    raw_data=raw_data,
                    prior_issues=(duplicate_issue,),
                )
            )

        rows.sort(key=lambda record: record.source_row_number)
        questions = {
            "unknown_grading_scale": ("grading_scale", "Confirm the dataset's CGPA grading scale."),
            "unknown_salary_unit": ("salary_unit", "Confirm the dataset's annual salary currency and unit."),
        }
        dataset_issues = tuple(
            DataIssue(code, questions[code][1], "clarification",
                      details={"field": questions[code][0], "affected_record_count": count})
            for code, count in grouped.items()
        )
        return DataValidationBatch(tuple(rows), (*global_issues, *dataset_issues))

    def validate_record(
        self,
        normalized_data: Mapping[str, Any],
        *,
        source_row_number: int,
        raw_data: dict[str, Any] | None = None,
        prior_issues: Sequence[DataIssue] = (),
    ) -> ValidatedPlacementRecord:
        normalized = {
            field_name: self._json_value(normalized_data.get(field_name))
            for field_name in _CANONICAL_DATA_FIELDS
        }
        issues = [self._normalize_prior_issue(issue) for issue in prior_issues]
        mapping_pending = any(
            issue.issue_code in _MAPPING_CLARIFICATION_CODES
            for issue in issues
        )

        schema_frame = pd.DataFrame(
            [
                {
                    field_name: normalized[field_name]
                    for field_name in _CANONICAL_DATA_FIELDS
                }
            ],
            dtype=object,
        )
        try:
            PLACEMENT_RECORD_SCHEMA.validate(schema_frame, lazy=True)
        except SchemaErrors as error:
            for failure in error.failure_cases.to_dict(orient="records"):
                field_name = failure.get("column")
                issue = self._schema_issue(field_name, source_row_number)
                if issue is not None:
                    issues.append(issue)

        student_id = normalized["student_id"]
        if _is_missing(student_id):
            issues.append(
                DataIssue(
                    issue_code=(
                        "student_identity_requires_clarification"
                        if mapping_pending
                        else "missing_student_identity"
                    ),
                    message=(
                        "Resolve the student identifier column or enter a reliable student ID."
                        if mapping_pending
                        else "A student ID is required to identify this record."
                    ),
                    severity="clarification" if mapping_pending else "error",
                    column_name="Student ID",
                    source_row_number=source_row_number,
                )
            )
        elif not _valid_nonempty_string(student_id) or len(str(student_id).strip()) > 80:
            issues.append(
                DataIssue(
                    issue_code="invalid_student_identity",
                    message="Student ID must be a non-empty value of at most 80 characters.",
                    severity="error",
                    column_name="Student ID",
                    source_row_number=source_row_number,
                )
            )

        cgpa = normalized["cgpa"]
        grading_scale = normalized["grading_scale"]
        if not _is_missing(cgpa):
            if not _valid_nonnegative_number(cgpa):
                issues.append(
                    DataIssue(
                        issue_code="invalid_cgpa",
                        message="CGPA must be a non-negative number.",
                        severity="error",
                        column_name="CGPA",
                        source_row_number=source_row_number,
                    )
                )
            else:
                maximum = _SCALE_MAXIMUMS.get(grading_scale)
                if maximum is None:
                    issues.append(
                        DataIssue(
                            issue_code="unknown_grading_scale",
                            message="Confirm the grading scale before accepting this CGPA.",
                            severity="clarification",
                            column_name="Grading scale",
                            source_row_number=source_row_number,
                            details={"value": grading_scale},
                        )
                    )
                elif float(cgpa) > maximum:
                    issues.append(
                        DataIssue(
                            issue_code="cgpa_out_of_range",
                            message=f"CGPA must be between 0 and {maximum:g} for this scale.",
                            severity="error",
                            column_name="CGPA",
                            source_row_number=source_row_number,
                            details={"maximum": maximum, "grading_scale": grading_scale},
                        )
                    )

        internship_count = normalized["internship_count"]
        if not _is_missing(internship_count) and not _valid_nonnegative_integer(
            internship_count
        ):
            issues.append(
                DataIssue(
                    issue_code="invalid_internship_count",
                    message="Internship count must be a non-negative whole number.",
                    severity="error",
                    column_name="Internship count",
                    source_row_number=source_row_number,
                )
            )

        placement_status = normalized["placement_status"]
        if _is_missing(placement_status):
            issues.append(
                DataIssue(
                    issue_code="missing_placement_status",
                    message="Confirm whether this student is placed or not placed.",
                    severity="clarification",
                    column_name="Placement status",
                    source_row_number=source_row_number,
                )
            )
        elif placement_status not in _SUPPORTED_PLACEMENT_STATUSES:
            issues.append(
                DataIssue(
                    issue_code="unknown_placement_status",
                    message="Map the placement status to Placed or Not Placed.",
                    severity="clarification",
                    column_name="Placement status",
                    source_row_number=source_row_number,
                    details={"value": self._json_value(placement_status)},
                )
            )

        salary = normalized["annual_salary"]
        salary_unit = normalized["annual_salary_unit"]
        if not _is_missing(salary):
            if not _valid_nonnegative_number(salary):
                issues.append(
                    DataIssue(
                        issue_code="invalid_salary",
                        message="Annual salary must be a non-negative number.",
                        severity="error",
                        column_name="Annual salary",
                        source_row_number=source_row_number,
                    )
                )
            if salary_unit not in _SUPPORTED_SALARY_UNITS:
                issues.append(
                    DataIssue(
                        issue_code="unknown_salary_unit",
                        message="Confirm the annual salary currency and unit.",
                        severity="clarification",
                        column_name="Annual salary",
                        source_row_number=source_row_number,
                        details={"unit": salary_unit},
                    )
                )

        issues = self._unique_issues(issues)
        if any(issue.severity == "error" for issue in issues):
            classification = RecordClassification.INVALID
        elif any(issue.severity == "clarification" for issue in issues):
            classification = RecordClassification.REQUIRES_CLARIFICATION
        else:
            classification = RecordClassification.VALID
        return ValidatedPlacementRecord(
            source_row_number=source_row_number,
            classification=classification,
            raw_data=raw_data or {},
            normalized_data=normalized,
            issues=tuple(issues),
        )

    @staticmethod
    def _schema_issue(
        field_name: Any, source_row_number: int
    ) -> DataIssue | None:
        mapping = {
            "student_id": (
                "invalid_student_identity",
                "Student ID must be a non-empty text value.",
                "error",
                "Student ID",
            ),
            "cgpa": (
                "invalid_cgpa",
                "CGPA must be a non-negative number.",
                "error",
                "CGPA",
            ),
            "internship_count": (
                "invalid_internship_count",
                "Internship count must be a non-negative whole number.",
                "error",
                "Internship count",
            ),
            "placement_status": (
                "unknown_placement_status",
                "Map the placement status to Placed or Not Placed.",
                "clarification",
                "Placement status",
            ),
            "annual_salary": (
                "invalid_salary",
                "Annual salary must be a non-negative number.",
                "error",
                "Annual salary",
            ),
        }
        issue_values = mapping.get(field_name)
        if issue_values is None:
            return None
        issue_code, message, severity, column_name = issue_values
        return DataIssue(
            issue_code=issue_code,
            message=message,
            severity=severity,
            column_name=column_name,
            source_row_number=source_row_number,
        )

    @staticmethod
    def _normalize_prior_issue(issue: DataIssue) -> DataIssue:
        severity = issue.severity
        if issue.issue_code.startswith("invalid_") or issue.issue_code in {
            "duplicate_source_row",
            "cgpa_out_of_range",
            "missing_student_identity",
        }:
            severity = "error"
        elif issue.issue_code in {
            "unknown_grading_scale",
            "unknown_salary_unit",
            "ambiguous_column_mapping",
            "ambiguous_header_row",
            "ambiguous_worksheet_selection",
            "header_row_not_detected",
            "no_canonical_columns_matched",
        }:
            severity = "clarification"
        return DataIssue(
            issue_code=issue.issue_code,
            message=issue.message,
            severity=severity,
            column_name=issue.column_name,
            source_row_number=issue.source_row_number,
            details=issue.details,
        )

    @staticmethod
    def _for_source_row(issue: DataIssue, source_row_number: int) -> DataIssue:
        return DataIssue(
            issue_code=issue.issue_code,
            message=issue.message,
            severity=issue.severity,
            column_name=issue.column_name,
            source_row_number=source_row_number,
            details=issue.details,
        )

    @staticmethod
    def _with_issue(
        record: ValidatedPlacementRecord, issue: DataIssue
    ) -> ValidatedPlacementRecord:
        issues = DataValidator._unique_issues((*record.issues, issue))
        classification = record.classification
        if issue.severity == "error":
            classification = RecordClassification.INVALID
        elif classification is RecordClassification.VALID:
            classification = RecordClassification.REQUIRES_CLARIFICATION
        return ValidatedPlacementRecord(
            source_row_number=record.source_row_number,
            classification=classification,
            raw_data=record.raw_data,
            normalized_data=record.normalized_data,
            issues=issues,
        )

    @staticmethod
    def _unique_issues(issues: Sequence[DataIssue]) -> tuple[DataIssue, ...]:
        unique: dict[tuple[str, str | None, int | None], DataIssue] = {}
        for issue in issues:
            key = (issue.issue_code, issue.column_name, issue.source_row_number)
            unique.setdefault(key, issue)
        return tuple(unique.values())

    @staticmethod
    def _identity_key(value: Any) -> str | None:
        if _is_missing(value):
            return None
        return unicodedata.normalize("NFKC", str(value)).strip().casefold()

    @staticmethod
    def _raw_row(
        preprocessing: DataPreprocessingResult, source_row_number: int
    ) -> dict[str, Any]:
        try:
            row_index = preprocessing.original_frame.index[
                preprocessing.source_row_numbers.index(source_row_number)
            ]
        except ValueError:
            return {}
        row = preprocessing.original_frame.loc[row_index]
        return {
            "columns": [
                {
                    "column_index": column_index,
                    "column_name": str(column_name),
                    "value": DataValidator._json_value(value),
                }
                for column_index, (column_name, value) in enumerate(row.items())
            ]
        }

    @classmethod
    def _duplicate_row_normalized_data(
        cls, preprocessing: DataPreprocessingResult, source_row_number: int
    ) -> dict[str, Any]:
        duplicate_index = preprocessing.source_row_numbers.index(source_row_number)
        duplicate_row = preprocessing.original_frame.iloc[duplicate_index]
        original = preprocessing.original_frame
        earlier_source_rows = preprocessing.source_row_numbers[:duplicate_index]
        earlier_row_number = next(
            (
                source_number
                for index, source_number in enumerate(earlier_source_rows)
                if original.iloc[index].equals(duplicate_row)
            ),
            None,
        )
        if earlier_row_number is not None:
            previous = preprocessing.processed_frame[
                preprocessing.processed_frame["source_row_number"]
                == earlier_row_number
            ]
            if not previous.empty:
                return {
                    field_name: cls._json_value(previous.iloc[0].get(field_name))
                    for field_name in _CANONICAL_DATA_FIELDS
                }

        values: dict[str, Any] = {}
        for field_name in _CANONICAL_DATA_FIELDS:
            mapping = preprocessing.column_mappings.get(field_name)
            if mapping is None or mapping.source_column_index is None:
                values[field_name] = None
            elif field_name == "annual_salary_unit":
                values[field_name] = None
            else:
                values[field_name] = cls._json_value(
                    duplicate_row.iloc[mapping.source_column_index]
                )
        return values

    @staticmethod
    def _json_value(value: Any) -> Any:
        if _is_missing(value):
            return None
        if isinstance(value, (pd.Timestamp,)):
            return value.isoformat()
        if isinstance(value, np.generic):
            return DataValidator._json_value(value.item())
        if isinstance(value, Decimal):
            return float(value)
        if isinstance(value, dict):
            return {
                str(key): DataValidator._json_value(item)
                for key, item in value.items()
            }
        if isinstance(value, (list, tuple, set)):
            return [DataValidator._json_value(item) for item in value]
        if isinstance(value, (str, int, float, bool)):
            return value
        return str(value)
