import re
import unicodedata
from dataclasses import dataclass
from math import isfinite
from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd

from .data_ingestion import (
    CANONICAL_FIELDS,
    CANONICAL_LABELS,
    ColumnMapping,
    DataIngestionError,
    DataIssue,
    IngestionResult,
    normalize_column_label,
)


DEFAULT_GRADING_SCALE_ALIASES = {
    "10-point": (
        "10",
        "10.0",
        "10 point",
        "10-point",
        "out of 10",
        "scale of 10",
    ),
    "4-point": (
        "4",
        "4.0",
        "4 point",
        "4-point",
        "out of 4",
        "scale of 4",
    ),
    "percentage": (
        "100",
        "100-point",
        "out of 100",
        "percent",
        "percentage",
        "scale of 100",
    ),
}

DEFAULT_BRANCH_ALIASES = {
    "cse": "Computer Science and Engineering",
    "computer science": "Computer Science and Engineering",
    "computer science engineering": "Computer Science and Engineering",
    "computer science and engineering": "Computer Science and Engineering",
    "ece": "Electronics and Communication Engineering",
    "electronics and communication engineering": "Electronics and Communication Engineering",
    "it": "Information Technology",
    "information technology": "Information Technology",
    "me": "Mechanical Engineering",
    "mechanical": "Mechanical Engineering",
    "mechanical engineering": "Mechanical Engineering",
    "ce": "Civil Engineering",
    "civil": "Civil Engineering",
    "civil engineering": "Civil Engineering",
}

DEFAULT_SALARY_UNIT_CONVERSIONS: dict[str, tuple[str, float]] = {}

_MISSING_MARKERS = {"", "-", "na", "n/a", "nan", "none", "null"}
_NO_SKILLS_MARKERS = {"none", "nil", "no skills", "no skill"}
_CONFIRMED_GRADING_SCALES = frozenset({"4-point", "10-point", "percentage"})
_CONFIRMED_SALARY_UNITS = frozenset({"INR/year", "USD/year", "EUR/year"})
_NUMBER_PATTERN = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)")
_RATIO_PATTERN = re.compile(
    r"^\s*([+-]?(?:\d+(?:[.,]\d+)?|\.\d+))\s*/\s*(\d+(?:[.,]\d+)?)\s*$"
)
_CLARIFICATION_CODES = {
    "ambiguous_column_mapping",
    "ambiguous_header_row",
    "ambiguous_worksheet_selection",
    "header_row_not_detected",
    "no_canonical_columns_matched",
    "unknown_grading_scale",
    "unknown_salary_unit",
}


@dataclass(frozen=True)
class DataPreprocessingResult:
    source_name: str
    original_frame: pd.DataFrame
    processed_frame: pd.DataFrame
    issues: tuple[DataIssue, ...]
    duplicate_source_rows: tuple[int, ...]
    empty_source_rows: tuple[int, ...]
    column_mappings: Mapping[str, ColumnMapping]
    source_row_numbers: tuple[int, ...]
    source_sheet: str | None = None

    @property
    def duplicates_removed(self) -> int:
        return len(self.duplicate_source_rows)

    @property
    def empty_rows_removed(self) -> int:
        return len(self.empty_source_rows)

    @property
    def requires_clarification(self) -> bool:
        return any(issue.issue_code in _CLARIFICATION_CODES for issue in self.issues)


class DataPreprocessor:
    def __init__(
        self,
        *,
        branch_aliases: Mapping[str, str] | None = None,
        grading_scale_aliases: Mapping[str, Sequence[str]] | None = None,
        grading_scale_conversions: Mapping[str, tuple[str, float]] | None = None,
        salary_unit_conversions: Mapping[str, tuple[str, float]] | None = None,
    ):
        self.branch_aliases = {
            normalize_column_label(alias): label
            for alias, label in DEFAULT_BRANCH_ALIASES.items()
        }
        for alias, label in (branch_aliases or {}).items():
            if not isinstance(alias, str) or not alias.strip():
                raise ValueError("Branch aliases must be non-empty strings")
            if not isinstance(label, str) or not label.strip():
                raise ValueError("Canonical branch names must be non-empty strings")
            self.branch_aliases[normalize_column_label(alias)] = self._title(label)

        self.grading_scale_aliases = {
            scale: list(aliases)
            for scale, aliases in DEFAULT_GRADING_SCALE_ALIASES.items()
        }
        for scale, aliases in (grading_scale_aliases or {}).items():
            if isinstance(aliases, str):
                raise ValueError("Grading scale aliases must be sequences of strings")
            self.grading_scale_aliases.setdefault(scale, []).extend(aliases)
        self._scale_lookup: dict[str, str] = {}
        for scale, aliases in self.grading_scale_aliases.items():
            self._scale_lookup[normalize_column_label(scale)] = scale
            for alias in aliases:
                self._scale_lookup[normalize_column_label(alias)] = scale

        self.grading_scale_conversions: dict[str, tuple[str, float]] = {}
        for source_scale, conversion in (grading_scale_conversions or {}).items():
            if source_scale not in self.grading_scale_aliases:
                raise ValueError(f"Unknown grading scale conversion: {source_scale}")
            target_scale, factor = conversion
            if target_scale not in self.grading_scale_aliases:
                raise ValueError(f"Unknown target grading scale: {target_scale}")
            if not isfinite(float(factor)) or float(factor) <= 0:
                raise ValueError("Grading scale conversion factors must be positive")
            self.grading_scale_conversions[source_scale] = (
                target_scale,
                float(factor),
            )

        self.salary_unit_conversions = {
            normalize_column_label(unit): (target, float(factor))
            for unit, (target, factor) in DEFAULT_SALARY_UNIT_CONVERSIONS.items()
        }
        for unit, (target, factor) in (salary_unit_conversions or {}).items():
            if not isinstance(unit, str) or not unit.strip():
                raise ValueError("Salary unit aliases must be non-empty strings")
            if (
                not isinstance(target, str)
                or not target.strip()
                or not isfinite(float(factor))
                or float(factor) <= 0
            ):
                raise ValueError("Salary unit conversions must have a target and positive factor")
            self.salary_unit_conversions[normalize_column_label(unit)] = (
                target,
                float(factor),
            )

    def process(
        self,
        dataset: IngestionResult,
        *,
        confirmed_grading_scale: str | None = None,
        confirmed_salary_unit: str | None = None,
    ) -> DataPreprocessingResult:
        if (
            confirmed_grading_scale is not None
            and confirmed_grading_scale not in _CONFIRMED_GRADING_SCALES
        ):
            raise ValueError("Unsupported confirmed grading scale")
        if (
            confirmed_salary_unit is not None
            and confirmed_salary_unit not in _CONFIRMED_SALARY_UNITS
        ):
            raise ValueError("Unsupported confirmed salary unit")
        original_frame = dataset.raw_frame.copy(deep=True)
        source_rows = dataset.source_row_numbers
        if len(original_frame) != len(source_rows):
            raise DataIngestionError("Source row metadata does not match the dataset")

        issues = list(dataset.issues)
        kept_indices: list[int] = []
        seen_rows: set[tuple[Any, ...]] = set()
        duplicate_source_rows: list[int] = []
        empty_source_rows: list[int] = []

        for row_index, (_, row) in enumerate(original_frame.iterrows()):
            values = row.tolist()
            source_row = source_rows[row_index]
            if all(self._is_missing(value) for value in values):
                empty_source_rows.append(source_row)
                continue
            key = tuple(self._duplicate_key(value) for value in values)
            if key in seen_rows:
                duplicate_source_rows.append(source_row)
                continue
            seen_rows.add(key)
            kept_indices.append(row_index)

        if empty_source_rows:
            issues.append(
                DataIssue(
                    issue_code="empty_rows_removed",
                    message=f"Removed {len(empty_source_rows)} rows with no values.",
                    severity="info",
                    details={"source_rows": tuple(empty_source_rows)},
                )
            )
        if duplicate_source_rows:
            issues.append(
                DataIssue(
                    issue_code="duplicate_rows_removed",
                    message=f"Removed {len(duplicate_source_rows)} duplicate rows.",
                    severity="warning",
                    details={"source_rows": tuple(duplicate_source_rows)},
                )
            )

        base = pd.DataFrame(index=range(len(original_frame)))
        raw_columns: dict[str, list[Any]] = {}
        for field_name in CANONICAL_FIELDS:
            mapping = dataset.column_mappings[field_name]
            if mapping.source_column_index is None:
                raw_columns[field_name] = [pd.NA] * len(original_frame)
            else:
                raw_columns[field_name] = original_frame.iloc[
                    :, mapping.source_column_index
                ].tolist()

        base["source_row_number"] = list(source_rows)
        base["student_id"] = [
            self._normalize_text(value, title_case=False)
            for value in raw_columns["student_id"]
        ]
        base["cohort"] = [
            self._normalize_text(value, title_case=True)
            for value in raw_columns["cohort"]
        ]
        base["branch"] = [
            self._normalize_branch(value) for value in raw_columns["branch"]
        ]
        base["skills"] = [
            self._normalize_skills(value) for value in raw_columns["skills"]
        ]
        base["placement_status"] = [
            self._normalize_placement_status(value)
            for value in raw_columns["placement_status"]
        ]

        scale_values: list[Any] = []
        cgpa_values: list[Any] = []
        cgpa_header = dataset.column_mappings["cgpa"].source_column_name or ""
        scale_match = re.search(r"\b(?:out of (4|10|100)|(4|10) point)\b",
                                normalize_column_label(cgpa_header))
        header_scale = (
            self._normalize_grading_scale(scale_match.group(1) or scale_match.group(2))
            if scale_match else None
        )
        for index, (raw_cgpa, raw_scale) in enumerate(
            zip(raw_columns["cgpa"], raw_columns["grading_scale"])
        ):
            score, embedded_scale = self._parse_cgpa(raw_cgpa)
            normalized_scale = self._normalize_grading_scale(raw_scale)
            if self._is_missing(raw_scale) and embedded_scale is not None:
                normalized_scale = embedded_scale
            if self._is_missing(raw_scale) and normalized_scale is None:
                normalized_scale = header_scale
            if (
                score is not None
                and normalized_scale not in self.grading_scale_aliases
                and confirmed_grading_scale is not None
            ):
                normalized_scale = confirmed_grading_scale
            if score is not None and normalized_scale is None:
                issues.append(
                    DataIssue(
                        issue_code="unknown_grading_scale",
                        message="CGPA has no confirmed grading scale; no conversion was applied.",
                        severity="clarification",
                        column_name=CANONICAL_LABELS["grading_scale"],
                        source_row_number=source_rows[index],
                        details={"raw_scale": self._display_value(raw_scale)},
                    )
                )
            elif (score is not None and normalized_scale is not None
                  and normalized_scale not in self.grading_scale_aliases):
                issues.append(
                    DataIssue(
                        issue_code="unknown_grading_scale",
                        message="The grading scale is not recognized; confirm it before conversion.",
                        severity="clarification",
                        column_name=CANONICAL_LABELS["grading_scale"],
                        source_row_number=source_rows[index],
                        details={"raw_scale": self._display_value(raw_scale)},
                    )
                )
            elif normalized_scale is not None and score is not None:
                conversion = self.grading_scale_conversions.get(normalized_scale)
                if conversion is not None:
                    target_scale, factor = conversion
                    score *= float(factor)
                    normalized_scale = target_scale
                    issues.append(
                        DataIssue(
                            issue_code="grading_scale_converted",
                            message=f"Converted CGPA using the configured {factor:g} factor.",
                            severity="info",
                            column_name=CANONICAL_LABELS["cgpa"],
                            source_row_number=source_rows[index],
                            details={
                                "target_scale": target_scale,
                                "factor": float(factor),
                            },
                        )
                    )
            cgpa_values.append(score if score is not None else pd.NA)
            scale_values.append(normalized_scale if normalized_scale in self.grading_scale_aliases else pd.NA)
        base["cgpa"] = pd.array(cgpa_values, dtype="Float64")
        base["grading_scale"] = scale_values

        internship_values: list[Any] = []
        for index, value in enumerate(raw_columns["internship_count"]):
            numeric = self._parse_number(value)
            if numeric is None:
                internship_values.append(pd.NA)
                if not self._is_missing(value):
                    issues.append(
                        DataIssue(
                            issue_code="invalid_internship_count",
                            message="Internship count is not a valid non-negative whole number.",
                            column_name=CANONICAL_LABELS["internship_count"],
                            source_row_number=source_rows[index],
                        )
                    )
            elif numeric < 0 or not float(numeric).is_integer():
                internship_values.append(pd.NA)
                issues.append(
                    DataIssue(
                        issue_code="invalid_internship_count",
                        message="Internship count is not a valid non-negative whole number.",
                        column_name=CANONICAL_LABELS["internship_count"],
                        source_row_number=source_rows[index],
                    )
                )
            else:
                internship_values.append(int(numeric))
        base["internship_count"] = pd.array(internship_values, dtype="Int64")

        salary_values: list[Any] = []
        salary_units: list[Any] = []
        salary_mapping = dataset.column_mappings["annual_salary"]
        salary_header = salary_mapping.source_column_name or ""
        if salary_mapping.source_column_index is not None:
            currency_hint = dataset.inspection.columns[salary_mapping.source_column_index].currency_hint
            if currency_hint:
                salary_header = f"{salary_header} {currency_hint}"
        for index, value in enumerate(raw_columns["annual_salary"]):
            salary, unit, reason = self._normalize_salary(
                value,
                salary_header,
                confirmed_salary_unit=confirmed_salary_unit,
            )
            salary_values.append(salary if salary is not None else pd.NA)
            salary_units.append(unit if unit is not None else pd.NA)
            if reason is not None:
                issues.append(
                    DataIssue(
                        issue_code="unknown_salary_unit",
                        message=reason,
                        severity="clarification",
                        column_name=CANONICAL_LABELS["annual_salary"],
                        source_row_number=source_rows[index],
                        details={
                            "raw_value": self._display_value(value),
                            "source_header": salary_header,
                            "unit_incomplete": (
                                (amount := self._parse_number(value)) is not None and amount >= 0
                                and "conflicting currency" not in reason
                            ),
                        },
                    )
                )
        base["annual_salary"] = pd.array(salary_values, dtype="Float64")
        base["annual_salary_unit"] = salary_units
        processed = base.iloc[kept_indices].reset_index(drop=True)

        for field_name in CANONICAL_FIELDS:
            if dataset.column_mappings[field_name].source_column_index is None:
                continue
            missing_count = int(processed[field_name].isna().sum())
            if missing_count:
                issues.append(
                    DataIssue(
                        issue_code="missing_values",
                        message=f"{CANONICAL_LABELS[field_name]} contains {missing_count} missing or unparseable values.",
                        severity="info",
                        column_name=CANONICAL_LABELS[field_name],
                        details={"count": missing_count},
                    )
                )

        return DataPreprocessingResult(
            source_name=dataset.inspection.source_name,
            original_frame=original_frame,
            processed_frame=processed,
            issues=tuple(issues),
            duplicate_source_rows=tuple(duplicate_source_rows),
            empty_source_rows=tuple(empty_source_rows),
            column_mappings=dataset.column_mappings,
            source_row_numbers=tuple(source_rows),
            source_sheet=dataset.inspection.selected_worksheet,
        )

    @staticmethod
    def _is_missing(value: Any) -> bool:
        if value is None:
            return True
        if isinstance(value, str):
            return value.strip().casefold() in _MISSING_MARKERS
        try:
            missing = pd.isna(value)
        except (TypeError, ValueError):
            return False
        return bool(missing) if isinstance(missing, (bool, np.bool_)) else False

    @classmethod
    def _display_value(cls, value: Any) -> str | None:
        if cls._is_missing(value):
            return None
        return str(value).strip()

    @classmethod
    def _normalize_text(cls, value: Any, *, title_case: bool) -> Any:
        if cls._is_missing(value):
            return pd.NA
        text = unicodedata.normalize("NFKC", str(value))
        text = " ".join(text.split())
        return cls._title(text) if title_case else text

    @staticmethod
    def _title(value: str) -> str:
        return " ".join(part[:1].upper() + part[1:].lower() for part in value.split())

    def _normalize_branch(self, value: Any) -> Any:
        text = self._normalize_text(value, title_case=False)
        if text is pd.NA:
            return pd.NA
        return self.branch_aliases.get(normalize_column_label(text), self._title(text))

    def _normalize_skills(self, value: Any) -> Any:
        if isinstance(value, (list, tuple, set)) and len(value) == 0:
            return []
        if isinstance(value, str) and value.strip().casefold() in _NO_SKILLS_MARKERS:
            return []
        if self._is_missing(value):
            return pd.NA
        if isinstance(value, (list, tuple, set)):
            parts = list(value)
        else:
            parts = re.split(r"[,;|\n\r]+", str(value))
        acronym_labels = {
            "ai": "AI",
            "api": "API",
            "aws": "AWS",
            "c#": "C#",
            "c++": "C++",
            "css": "CSS",
            "gcp": "GCP",
            "html": "HTML",
            "javascript": "JavaScript",
            "machine learning": "Machine Learning",
            "ml": "ML",
            "power bi": "Power BI",
            "sql": "SQL",
            "typescript": "TypeScript",
        }
        normalized: list[str] = []
        seen: set[str] = set()
        for part in parts:
            text = self._normalize_text(part, title_case=False)
            if text is pd.NA or not any(character.isalpha() for character in text):
                continue
            key = normalize_column_label(text)
            if not key or key in seen:
                continue
            seen.add(key)
            normalized.append(acronym_labels.get(key, self._title(text)))
        return normalized if normalized else pd.NA

    @classmethod
    def _normalize_placement_status(cls, value: Any) -> Any:
        text = cls._normalize_text(value, title_case=False)
        if text is pd.NA:
            return pd.NA
        normalized = normalize_column_label(text)
        if normalized in {
            "placed",
            "yes",
            "true",
            "selected",
            "offered",
            "offer received",
        }:
            return "Placed"
        if normalized in {
            "not placed",
            "unplaced",
            "no",
            "false",
            "not selected",
            "no offer",
        }:
            return "Not Placed"
        return cls._title(text)

    def _normalize_grading_scale(self, value: Any) -> str | None:
        if self._is_missing(value):
            return None
        text = normalize_column_label(value)
        return self._scale_lookup.get(text, self._title(str(value).strip()))

    def _parse_cgpa(self, value: Any) -> tuple[float | None, str | None]:
        if self._is_missing(value):
            return None, None
        if isinstance(value, str):
            ratio = _RATIO_PATTERN.fullmatch(value.strip())
            if ratio:
                score = self._parse_number(ratio.group(1))
                denominator = self._parse_number(ratio.group(2))
                scale = self._normalize_grading_scale(denominator)
                return score, scale
        numeric = self._parse_number(value)
        return numeric, None

    @staticmethod
    def _parse_number(value: Any) -> float | None:
        if DataPreprocessor._is_missing(value):
            return None
        if isinstance(value, (int, float, np.integer, np.floating)):
            number = float(value)
            return number if np.isfinite(number) else None

        text = unicodedata.normalize("NFKC", str(value)).strip()
        if not text:
            return None
        text = text.replace("\u00a0", " ").replace("_", "")
        if "," in text:
            if re.fullmatch(r"\s*\d+,\d{1,2}\s*", text) and "." not in text:
                text = text.replace(",", ".")
            else:
                text = text.replace(",", "")
        text = re.sub(r"(?i)\brs\b\.?", " ", text)
        text = re.sub(
            r"(?i)\b(?:annual salary|salary|cgpa|gpa|score|internships?|"
            r"per annum|per year|per month|annually|yearly|monthly|"
            r"annual|year|month|annum|inr|rupees?|usd|us dollars?|"
            r"eur|euros?|lpa|lakhs?|crores?)\b",
            " ",
            text,
        )
        text = re.sub(r"[₹$€%:=]", " ", text)
        text = re.sub(r"\s+", "", text)
        if not _NUMBER_PATTERN.fullmatch(text):
            return None
        try:
            number = float(text)
        except ValueError:
            return None
        return number if np.isfinite(number) else None

    def _normalize_salary(
        self,
        value: Any,
        header: str,
        *,
        confirmed_salary_unit: str | None = None,
    ) -> tuple[float | None, str | None, str | None]:
        if self._is_missing(value):
            return None, None, None
        numeric = self._parse_number(value)
        if numeric is None:
            return None, None, "Salary is not a readable number; confirm its value and unit."

        context = f"{header} {value if isinstance(value, str) else ''}"
        normalized_context = normalize_column_label(context)
        custom = self._configured_salary_unit(normalized_context)
        if custom is not None:
            target_unit, factor = custom
            return numeric * factor, target_unit, None

        currency = self._salary_currency(context)
        if currency == "conflict":
            return None, None, "Salary contains conflicting currency units."

        if re.search(r"\b(?:lpa|lakh per annum|lakhs per annum)\b", normalized_context):
            return self._normalize_salary_magnitude(
                numeric, currency or self._confirmed_currency(confirmed_salary_unit), 100_000.0
            )
        if re.search(r"\b(?:crore per annum|crores per annum)\b", normalized_context):
            return self._normalize_salary_magnitude(
                numeric, currency or self._confirmed_currency(confirmed_salary_unit), 10_000_000.0
            )

        monthly = bool(
            re.search(r"\b(?:month|monthly|per month|p m)\b", normalized_context)
        )
        annual = bool(
            re.search(
                r"\b(?:annual|annually|year|yearly|per annum|per year)\b",
                normalized_context,
            )
        )
        if monthly:
            factor = 12.0
        elif annual:
            factor = 1.0
        elif confirmed_salary_unit is not None and currency is None:
            return numeric, confirmed_salary_unit, None
        elif (
            confirmed_salary_unit is not None
            and currency is not None
            and confirmed_salary_unit == f"{currency}/year"
        ):
            return numeric, confirmed_salary_unit, None
        else:
            return (
                None,
                None,
                "Salary period or unit is not stated; confirm it before annualizing.",
            )

        if currency is None:
            if (
                confirmed_salary_unit is not None
                and confirmed_salary_unit.endswith("/year")
            ):
                return numeric * factor, confirmed_salary_unit, None
            return (
                numeric * factor,
                "unknown_currency/year",
                "Salary period is known but its currency is not; confirm the salary unit.",
            )
        return numeric * factor, f"{currency}/year", None

    @staticmethod
    def _confirmed_currency(unit: str | None) -> str | None:
        return unit.split("/", 1)[0] if unit else None

    @staticmethod
    def _normalize_salary_magnitude(
        numeric: float, currency: str | None, factor: float
    ) -> tuple[float, str, str | None]:
        if currency is None:
            return (
                numeric * factor,
                "unknown_currency/year",
                "Salary amount and annual period are clear, but currency is not; confirm it.",
            )
        return numeric * factor, f"{currency}/year", None

    def _configured_salary_unit(
        self, normalized_context: str
    ) -> tuple[str, float] | None:
        for alias, conversion in self.salary_unit_conversions.items():
            if re.search(rf"(?:^| ){re.escape(alias)}(?:$| )", normalized_context):
                return conversion
        return None

    @staticmethod
    def _salary_currency(context: str) -> str | None:
        normalized = normalize_column_label(context)
        currencies = set()
        if (
            re.search(r"\binr\b|\brs\b|\brupee\b|\brupees\b", normalized)
            or "₹" in context
        ):
            currencies.add("INR")
        if re.search(r"\busd\b|\bus dollars?\b", normalized):
            currencies.add("USD")
        if re.search(r"\beur\b|\beuros?\b", normalized) or "€" in context:
            currencies.add("EUR")
        if len(currencies) > 1:
            return "conflict"
        return next(iter(currencies), None)

    @classmethod
    def _duplicate_key(cls, value: Any) -> Any:
        if cls._is_missing(value):
            return None
        if isinstance(value, (int, float, np.integer, np.floating)):
            number = float(value)
            return f"number:{number:.12g}" if np.isfinite(number) else str(value)
        if isinstance(value, (pd.Timestamp,)):
            return f"datetime:{value.isoformat()}"
        if isinstance(value, (list, tuple, set)):
            return tuple(cls._duplicate_key(part) for part in value)
        if isinstance(value, str):
            text = unicodedata.normalize("NFKC", value)
            return " ".join(text.split()).casefold()
        return f"{type(value).__name__}:{value!r}"
