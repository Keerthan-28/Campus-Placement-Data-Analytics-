import csv
import re
import unicodedata
import zipfile
from dataclasses import dataclass, field
from io import BytesIO, StringIO
from os import PathLike
from pathlib import Path
from typing import Any, BinaryIO, Mapping, Sequence

import numpy as np
import pandas as pd
from xlrd.biffh import XLRDError


CANONICAL_FIELDS = (
    "student_id",
    "cohort",
    "branch",
    "cgpa",
    "grading_scale",
    "internship_count",
    "skills",
    "placement_status",
    "annual_salary",
)

CANONICAL_LABELS = {
    "student_id": "Student ID",
    "cohort": "Cohort",
    "branch": "Branch",
    "cgpa": "CGPA",
    "grading_scale": "Grading scale",
    "internship_count": "Internship count",
    "skills": "Skills",
    "placement_status": "Placement status",
    "annual_salary": "Annual salary",
}

DEFAULT_COLUMN_ALIASES = {
    "student_id": (
        "student id",
        "student_id",
        "student number",
        "roll no",
        "roll number",
        "registration number",
        "registration no",
        "enrollment number",
        "enrolment number",
        "id",
    ),
    "cohort": (
        "cohort",
        "batch",
        "graduating batch",
        "graduation year",
        "year of passing",
        "passing year",
    ),
    "branch": (
        "branch",
        "department",
        "stream",
        "major",
        "discipline",
        "program",
    ),
    "cgpa": (
        "cgpa",
        "c g p a",
        "gpa",
        "grade point average",
        "cumulative grade point average",
        "cgpa out of 4",
        "cgpa out of 10",
        "cgpa out of 100",
        "cgpa 4 point scale",
        "cgpa 10 point scale",
    ),
    "grading_scale": (
        "grading scale",
        "cgpa scale",
        "gpa scale",
        "scale of cgpa",
        "cgpa out of",
        "maximum cgpa",
    ),
    "internship_count": (
        "internship count",
        "number of internships",
        "internships",
        "internship experience count",
    ),
    "skills": (
        "skills",
        "technical skills",
        "skill set",
        "skillset",
        "competencies",
    ),
    "placement_status": (
        "placement status",
        "placement result",
        "placed",
        "placement",
        "job status",
        "offer status",
    ),
    "annual_salary": (
        "annual salary",
        "annual salary in inr",
        "annual salary lpa",
        "salary",
        "salary inr per month",
        "salary in inr per annum",
        "salary in inr per month",
        "salary lpa",
        "salary package",
        "annual package",
        "annual ctc",
        "monthly salary",
        "monthly salary in inr",
        "package lpa",
        "ctc lpa",
        "salary per annum",
        "salary per month",
        "ctc",
        "package",
        "lpa",
    ),
}

_SUPPORTED_SUFFIXES = {".csv", ".xlsx", ".xls"}
_CLARIFICATION_CODES = {
    "ambiguous_column_mapping",
    "ambiguous_header_row",
    "ambiguous_worksheet_selection",
    "header_row_not_detected",
    "no_canonical_columns_matched",
    "unknown_grading_scale",
    "unknown_salary_unit",
}


class DataIngestionError(ValueError):
    pass


@dataclass(frozen=True)
class DataIssue:
    issue_code: str
    message: str
    severity: str = "warning"
    column_name: str | None = None
    source_row_number: int | None = None
    details: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ColumnMapping:
    canonical_attribute: str
    source_column_index: int | None
    source_column_name: str | None
    candidate_source_indices: tuple[int, ...]
    status: str


@dataclass(frozen=True)
class HeaderRowCandidate:
    source_row_number: int
    score: int
    matched_attributes: tuple[str, ...]
    values: tuple[Any, ...]


@dataclass(frozen=True)
class ColumnInspection:
    source_column_index: int
    name: str
    pandas_dtype: str
    inferred_type: str
    sample_values: tuple[Any, ...]
    candidate_attributes: tuple[str, ...]
    currency_hint: str | None = None


@dataclass(frozen=True)
class DatasetInspection:
    source_name: str
    file_format: str
    worksheet_names: tuple[str, ...]
    selected_worksheet: str | None
    header_row_number: int
    header_preview: tuple[tuple[Any, ...], ...]
    header_row_candidates: tuple[HeaderRowCandidate, ...]
    columns: tuple[ColumnInspection, ...]


@dataclass(frozen=True)
class IngestionResult:
    inspection: DatasetInspection
    raw_frame: pd.DataFrame
    source_row_numbers: tuple[int, ...]
    column_mappings: Mapping[str, ColumnMapping]
    issues: tuple[DataIssue, ...]

    @property
    def requires_clarification(self) -> bool:
        return any(issue.issue_code in _CLARIFICATION_CODES for issue in self.issues)


def normalize_column_label(value: Any) -> str:
    text = unicodedata.normalize("NFKD", str(value))
    text = "".join(character for character in text if not unicodedata.combining(character))
    text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", text)
    text = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", " ", text)
    return " ".join(re.sub(r"[^a-zA-Z0-9]+", " ", text).casefold().split())


def _is_empty(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    try:
        missing = pd.isna(value)
    except (TypeError, ValueError):
        return False
    return bool(missing) if isinstance(missing, (bool, np.bool_)) else False


def _observed_type(value: Any) -> str:
    if _is_empty(value):
        return "empty"
    if isinstance(value, (bool, np.bool_)):
        return "boolean"
    if isinstance(value, (int, np.integer)):
        return "integer"
    if isinstance(value, (float, np.floating)):
        return "float"
    if isinstance(value, (pd.Timestamp, np.datetime64)):
        return "datetime"
    return "string" if isinstance(value, str) else type(value).__name__


def _infer_column_type(series: pd.Series) -> str:
    values = [value for value in series.tolist() if not _is_empty(value)]
    if not values:
        return "empty"

    observed = {_observed_type(value) for value in values}
    if observed <= {"integer", "float"}:
        return "integer" if observed == {"integer"} else "float"
    if observed == {"datetime"}:
        return "datetime"
    if observed == {"boolean"}:
        return "boolean"

    text_values = [str(value).strip() for value in values]
    if all(text_values):
        numeric = pd.to_numeric(pd.Series(text_values), errors="coerce")
        if numeric.notna().all():
            return "integer" if (numeric % 1 == 0).all() else "float"
    return next(iter(observed)) if len(observed) == 1 else "mixed"


class DataIngestion:
    def __init__(
        self,
        column_aliases: Mapping[str, Sequence[str]] | None = None,
        *,
        header_scan_rows: int = 25,
    ):
        if header_scan_rows < 1:
            raise ValueError("header_scan_rows must be a positive integer")
        self.header_scan_rows = header_scan_rows
        self.column_aliases = {
            field_name: list(aliases)
            for field_name, aliases in DEFAULT_COLUMN_ALIASES.items()
        }
        for field_name, aliases in (column_aliases or {}).items():
            if field_name not in CANONICAL_FIELDS:
                raise ValueError(f"Unknown canonical attribute: {field_name}")
            if isinstance(aliases, str):
                raise ValueError("Column aliases must be a sequence of strings")
            self.column_aliases[field_name].extend(aliases)
        if any(
            not isinstance(alias, str) or not alias.strip()
            for aliases in self.column_aliases.values()
            for alias in aliases
        ):
            raise ValueError("Column aliases must be non-empty strings")

    def ingest(
        self,
        source: str | PathLike[str] | bytes | bytearray | BinaryIO,
        filename: str | None = None,
        *,
        sheet_name: str | int | None = None,
        header_row: int | None = None,
        column_mapping: Mapping[str, int] | None = None,
    ) -> IngestionResult:
        data, source_name = self._read_source(source, filename)
        suffix = Path(source_name).suffix.casefold()
        if suffix not in _SUPPORTED_SUFFIXES:
            raise DataIngestionError("Only CSV, XLSX, and XLS datasets are supported")
        if not data:
            raise DataIngestionError("The dataset is empty")

        worksheet_names: tuple[str, ...] = ()
        currency_formats: dict[tuple[int, int], str] = {}
        selected_worksheet = None
        issues: list[DataIssue] = []
        if suffix == ".csv":
            matrix = self._read_csv_matrix(data, source_name)
            file_format = "csv"
        else:
            matrix, worksheet_names, selected_worksheet, currency_formats, ambiguous_sheet = self._read_excel_matrix(
                data, source_name, suffix, sheet_name, header_row
            )
            file_format = "xlsx" if suffix == ".xlsx" else "xls"
            if ambiguous_sheet:
                issues.append(
                    DataIssue(
                        issue_code="ambiguous_worksheet_selection",
                        message="Select the worksheet that contains the placement records.",
                        severity="clarification",
                        details={"worksheets": worksheet_names},
                    )
                )

        if matrix.empty or matrix.shape[1] == 0:
            raise DataIngestionError("The dataset does not contain any readable rows")

        alias_index = self._alias_index()
        selected_header_index, header_candidates = self._select_header_row(
            matrix, alias_index, header_row
        )
        selected_candidate = next(
            candidate
            for candidate in header_candidates
            if candidate.source_row_number == selected_header_index + 1
        )
        if header_row is None:
            if not selected_candidate.matched_attributes:
                issues.append(
                    DataIssue(
                        issue_code="header_row_not_detected",
                        message="No recognized canonical column names were found in the header preview.",
                        severity="clarification",
                        details={
                            "candidate_header_rows": tuple(
                                candidate.source_row_number
                                for candidate in header_candidates
                            )
                        },
                    )
                )
            elif sum(
                candidate.score == selected_candidate.score
                for candidate in header_candidates
            ) > 1:
                issues.append(
                    DataIssue(
                        issue_code="ambiguous_header_row",
                        message="More than one row is a plausible header; select the correct header row.",
                        severity="clarification",
                        details={
                            "candidate_header_rows": tuple(
                                candidate.source_row_number
                                for candidate in header_candidates
                                if candidate.score == selected_candidate.score
                            )
                        },
                    )
                )

        headers = [self._header_value(value) for value in matrix.iloc[selected_header_index].tolist()]
        raw_frame = matrix.iloc[selected_header_index + 1 :].copy().reset_index(drop=True)
        raw_frame.columns = headers
        source_rows = tuple(
            range(selected_header_index + 2, selected_header_index + 2 + len(raw_frame))
        )
        mappings, mapping_issues = self._map_columns(
            headers, alias_index, column_mapping
        )
        issues.extend(mapping_issues)
        if not any(mapping.source_column_index is not None for mapping in mappings.values()):
            issues.append(
                DataIssue(
                    issue_code="no_canonical_columns_matched",
                    message="No columns could be mapped to the canonical placement attributes.",
                    severity="clarification",
                )
            )

        column_inspections = tuple(
            ColumnInspection(
                source_column_index=index,
                name=header,
                pandas_dtype=str(raw_frame.iloc[:, index].dtype),
                inferred_type=_infer_column_type(raw_frame.iloc[:, index]),
                sample_values=tuple(
                    value
                    for value in raw_frame.iloc[:, index].tolist()
                    if not _is_empty(value)
                )[:5],
                candidate_attributes=tuple(
                    sorted(self._header_candidates(header, alias_index))
                ),
                currency_hint=currency_formats.get((selected_header_index, index)),
            )
            for index, header in enumerate(headers)
        )
        preview = tuple(
            tuple(value for value in row)
            for row in matrix.head(self.header_scan_rows).itertuples(
                index=False, name=None
            )
        )
        inspection = DatasetInspection(
            source_name=Path(source_name).name,
            file_format=file_format,
            worksheet_names=worksheet_names,
            selected_worksheet=selected_worksheet,
            header_row_number=selected_header_index + 1,
            header_preview=preview,
            header_row_candidates=header_candidates,
            columns=column_inspections,
        )
        return IngestionResult(
            inspection=inspection,
            raw_frame=raw_frame,
            source_row_numbers=source_rows,
            column_mappings=mappings,
            issues=tuple(issues),
        )

    @staticmethod
    def _read_source(
        source: str | PathLike[str] | bytes | bytearray | BinaryIO,
        filename: str | None,
    ) -> tuple[bytes, str]:
        if isinstance(source, (str, PathLike)):
            path = Path(source)
            return path.read_bytes(), filename or path.name
        if isinstance(source, bytes):
            if not filename:
                raise DataIngestionError("Provide a filename for byte-based datasets")
            return source, filename
        if isinstance(source, bytearray):
            if not filename:
                raise DataIngestionError("Provide a filename for byte-based datasets")
            return bytes(source), filename
        if not hasattr(source, "read"):
            raise TypeError("source must be a filesystem path, bytes, or binary file")

        source_name = filename or Path(str(getattr(source, "name", ""))).name
        if not Path(source_name).suffix:
            raise DataIngestionError("Provide a filename with a supported extension")
        position = source.tell() if hasattr(source, "tell") else None
        data = source.read()
        if position is not None and hasattr(source, "seek"):
            source.seek(position)
        if not isinstance(data, bytes):
            raise TypeError("source must be opened in binary mode")
        return data, source_name

    @staticmethod
    def _read_csv_matrix(data: bytes, source_name: str) -> pd.DataFrame:
        for encoding in ("utf-8-sig", "cp1252"):
            try:
                text = data.decode(encoding)
                try:
                    dialect = csv.Sniffer().sniff(text[:65536], delimiters=",;\t|")
                except csv.Error:
                    dialect = csv.excel
                rows = list(csv.reader(StringIO(text, newline=""), dialect))
                return pd.DataFrame(rows, dtype=object)
            except UnicodeDecodeError:
                if encoding == "cp1252":
                    raise DataIngestionError(
                        f"Unable to decode CSV dataset {source_name}"
                    )
            except csv.Error as error:
                raise DataIngestionError(
                    f"Unable to parse CSV dataset {source_name}"
                ) from error
        raise DataIngestionError(f"Unable to decode CSV dataset {source_name}")

    def _read_excel_matrix(
        self,
        data: bytes,
        source_name: str,
        suffix: str,
        sheet_name: str | int | None,
        header_row: int | None,
    ) -> tuple[pd.DataFrame, tuple[str, ...], str, dict[tuple[int, int], str], bool]:
        engine = "openpyxl" if suffix == ".xlsx" else "xlrd"
        try:
            with pd.ExcelFile(BytesIO(data), engine=engine) as workbook:
                worksheet_names = tuple(workbook.sheet_names)
                ambiguous_sheet = False
                if not worksheet_names:
                    raise DataIngestionError("The Excel workbook contains no worksheets")
                if isinstance(sheet_name, bool):
                    raise DataIngestionError("The selected worksheet is invalid")
                if isinstance(sheet_name, int):
                    if sheet_name < 0 or sheet_name >= len(worksheet_names):
                        raise DataIngestionError("The selected worksheet index is invalid")
                    selected = worksheet_names[sheet_name]
                elif sheet_name is None:
                    selected = worksheet_names[0]
                    if len(worksheet_names) > 1:
                        matching_sheets = self._placement_worksheets(workbook, worksheet_names)
                        if len(matching_sheets) == 1:
                            selected = matching_sheets[0]
                        else:
                            ambiguous_sheet = True
                else:
                    if sheet_name not in worksheet_names:
                        raise DataIngestionError(
                            f"Worksheet {sheet_name!r} was not found in {source_name}"
                        )
                    selected = sheet_name
                matrix = pd.read_excel(
                    workbook,
                    sheet_name=selected,
                    header=None,
                    dtype=object,
                    keep_default_na=False,
                )
                currency_formats = {}
                if suffix == ".xlsx":
                    for row_index, row in enumerate(workbook.book[selected].iter_rows(
                        max_row=min(max(self.header_scan_rows, header_row or 1), len(matrix)),
                        max_col=matrix.shape[1],
                    )):
                        for column_index, cell in enumerate(row):
                            if "₹" in (cell.number_format or ""):
                                currency_formats[row_index, column_index] = "INR"
        except DataIngestionError:
            raise
        except (ValueError, OSError, ImportError, zipfile.BadZipFile, XLRDError) as error:
            raise DataIngestionError(
                f"Unable to read Excel dataset {source_name}"
            ) from error
        return matrix, worksheet_names, selected, currency_formats, ambiguous_sheet

    def _placement_worksheets(
        self, workbook: pd.ExcelFile, names: tuple[str, ...]
    ) -> list[str]:
        alias_index = self._alias_index()
        required = {"student_id", "placement_status"}
        matches = []
        for name in names:
            preview = workbook.parse(
                name, header=None, dtype=object, keep_default_na=False,
                nrows=self.header_scan_rows + 1,
            )
            for row_index in range(len(preview) - 1):
                matched = self._score_header_row(
                    row_index, preview.iloc[row_index].tolist(), alias_index
                ).matched_attributes
                if required.issubset(matched):
                    matches.append(name)
                    break
        return matches

    @staticmethod
    def _header_value(value: Any) -> str:
        return "" if _is_empty(value) else str(value).strip()

    def _alias_index(self) -> dict[str, set[str]]:
        result: dict[str, set[str]] = {}
        for canonical, aliases in self.column_aliases.items():
            for alias in (CANONICAL_LABELS[canonical], canonical, *aliases):
                normalized = normalize_column_label(alias)
                result.setdefault(normalized, set()).add(canonical)
        return result

    @staticmethod
    def _header_candidates(
        header: Any, alias_index: Mapping[str, set[str]]
    ) -> set[str]:
        normalized = normalize_column_label(header)
        return set(alias_index.get(normalized, set()))

    def _select_header_row(
        self,
        matrix: pd.DataFrame,
        alias_index: Mapping[str, set[str]],
        header_row: int | None,
    ) -> tuple[int, tuple[HeaderRowCandidate, ...]]:
        preview = matrix.head(self.header_scan_rows)
        scores: list[HeaderRowCandidate] = []
        for row_index, row in preview.iterrows():
            scores.append(
                self._score_header_row(int(row_index), row.tolist(), alias_index)
            )

        nonempty_candidates = [
            candidate
            for candidate in scores
            if any(not _is_empty(value) for value in candidate.values)
        ]
        if not nonempty_candidates:
            raise DataIngestionError("The dataset contains no non-empty rows")

        if header_row is not None:
            if isinstance(header_row, bool):
                raise DataIngestionError(
                    "header_row must refer to an existing 1-based source row"
                )
            if header_row < 1 or header_row > len(matrix):
                raise DataIngestionError(
                    "header_row must refer to an existing 1-based source row"
                )
            selected = next(
                (
                    candidate
                    for candidate in scores
                    if candidate.source_row_number == header_row
                ),
                self._score_header_row(
                    header_row - 1, matrix.iloc[header_row - 1].tolist(), alias_index
                ),
            )
            ranked = sorted(
                scores,
                key=lambda candidate: (-candidate.score, candidate.source_row_number),
            )
            candidates = [
                candidate
                for candidate in ranked
                if candidate.source_row_number != selected.source_row_number
            ][:4]
            return header_row - 1, tuple([selected, *candidates[:4]])

        chosen = max(
            nonempty_candidates,
            key=lambda candidate: (
                candidate.score,
                -candidate.source_row_number,
            ),
        )
        candidates = tuple(
            sorted(scores, key=lambda candidate: (-candidate.score, candidate.source_row_number))[:5]
        )
        return chosen.source_row_number - 1, candidates

    def _score_header_row(
        self,
        row_index: int,
        row_values: Sequence[Any],
        alias_index: Mapping[str, set[str]],
    ) -> HeaderRowCandidate:
        values = tuple(row_values)
        candidates = [
            self._header_candidates(value, alias_index)
            for value in values
            if not _is_empty(value)
        ]
        matched = tuple(sorted({field for fields in candidates for field in fields}))
        recognized_columns = sum(bool(fields) for fields in candidates)
        nonempty_values = [value for value in values if not _is_empty(value)]
        text_count = sum(isinstance(value, str) for value in nonempty_values)
        unique_count = len(
            {normalize_column_label(value) for value in nonempty_values}
        )
        score = 100 * len(matched) + 10 * recognized_columns + 2 * text_count + unique_count
        return HeaderRowCandidate(
            source_row_number=row_index + 1,
            score=score,
            matched_attributes=matched,
            values=values,
        )

    def _map_columns(
        self,
        headers: Sequence[str],
        alias_index: Mapping[str, set[str]],
        explicit_mapping: Mapping[str, int] | None,
    ) -> tuple[dict[str, ColumnMapping], list[DataIssue]]:
        explicit_mapping = explicit_mapping or {}
        unknown_fields = set(explicit_mapping).difference(CANONICAL_FIELDS)
        if unknown_fields:
            raise ValueError(
                f"Unknown canonical attributes in column_mapping: {sorted(unknown_fields)}"
            )
        for field_name, source_index in explicit_mapping.items():
            if (
                isinstance(source_index, bool)
                or not isinstance(source_index, int)
                or source_index < 0
                or source_index >= len(headers)
            ):
                raise ValueError(
                    f"Invalid source column index for {field_name}: {source_index!r}"
                )
        if len(set(explicit_mapping.values())) != len(explicit_mapping):
            raise ValueError("An explicit source column cannot map to multiple attributes")

        candidates_by_field = {
            field_name: tuple(
                index
                for index, header in enumerate(headers)
                if field_name in self._header_candidates(header, alias_index)
            )
            for field_name in CANONICAL_FIELDS
        }
        fields_by_source = {
            index: self._header_candidates(header, alias_index)
            for index, header in enumerate(headers)
        }
        reserved_indexes = set(explicit_mapping.values())
        mappings: dict[str, ColumnMapping] = {}
        issues: list[DataIssue] = []
        for field_name in CANONICAL_FIELDS:
            candidates = candidates_by_field[field_name]
            source_index = explicit_mapping.get(field_name)
            status = "explicit"
            if source_index is None:
                eligible = tuple(
                    index
                    for index in candidates
                    if index not in reserved_indexes
                    and len(fields_by_source[index]) == 1
                )
                if len(candidates) == 1 and len(eligible) == 1:
                    source_index = eligible[0]
                    status = "automatic"
                elif candidates:
                    status = "ambiguous"
                    candidate_names = tuple(
                        dict.fromkeys(headers[index] for index in candidates)
                    )
                    issues.append(
                        DataIssue(
                            issue_code="ambiguous_column_mapping",
                            message=(
                                f"Select the source column for "
                                f"{CANONICAL_LABELS[field_name]}."
                            ),
                            severity="clarification",
                            column_name=CANONICAL_LABELS[field_name],
                            details={
                                "canonical_attribute": field_name,
                                "candidate_source_indices": candidates,
                                "candidate_headers": candidate_names,
                            },
                        )
                    )
                else:
                    status = "unmapped"
            mappings[field_name] = ColumnMapping(
                canonical_attribute=field_name,
                source_column_index=source_index,
                source_column_name=headers[source_index] if source_index is not None else None,
                candidate_source_indices=candidates,
                status=status,
            )
        return mappings, issues

    @staticmethod
    def _read_source_name(source_name: str) -> str:
        return Path(source_name).name
