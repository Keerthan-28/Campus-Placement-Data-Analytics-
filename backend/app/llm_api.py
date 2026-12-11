import json
from typing import Any, Callable, Literal, TypeVar

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .auth_dependencies import AuthenticatedSession, require_csrf
from .data_ingestion import (
    ColumnInspection,
    DatasetInspection,
    HeaderRowCandidate,
)
from .llm_service import (
    ApprovedToolName,
    ApprovedToolSelection,
    ColumnMappingSuggestion,
    DatasetUnderstanding,
    ExplanationResponse,
    LLMInvalidResponseError,
    LLMUnavailableError,
    OllamaLLMService,
    RequirementUnderstanding,
    get_llm_service,
)
from .permissions import require_permission


router = APIRouter(prefix="/api/llm", tags=["local-llm"])
_RESULT = TypeVar("_RESULT")


class APIModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DatasetColumnInput(APIModel):
    source_column_index: int = Field(ge=0, le=999)
    name: str = Field(min_length=1, max_length=160)
    pandas_dtype: str = Field(max_length=40)
    inferred_type: str = Field(max_length=40)
    sample_values: list[Any] = Field(default_factory=list, max_length=5)
    candidate_attributes: list[str] = Field(default_factory=list, max_length=9)

    @field_validator("sample_values")
    @classmethod
    def limit_sample_size(cls, values: list[Any]) -> list[Any]:
        for value in values:
            if isinstance(value, str) and len(value) > 500:
                raise ValueError("Sample values cannot exceed 500 characters")
            if isinstance(value, (dict, list, tuple)):
                raise ValueError("Sample values must be scalar")
        return values


class HeaderCandidateInput(APIModel):
    source_row_number: int = Field(ge=1)
    score: int = Field(ge=0, le=1000)
    matched_attributes: list[str] = Field(default_factory=list, max_length=9)


class DatasetInspectionInput(APIModel):
    file_format: Literal["csv", "xlsx", "xls"]
    worksheet_count: int = Field(ge=0, le=100)
    selected_worksheet: bool = False
    header_row_number: int = Field(ge=1)
    header_row_candidates: list[HeaderCandidateInput] = Field(
        default_factory=list, max_length=20
    )
    columns: list[DatasetColumnInput] = Field(min_length=1, max_length=100)

    @field_validator("columns")
    @classmethod
    def unique_column_indices(
        cls, columns: list[DatasetColumnInput]
    ) -> list[DatasetColumnInput]:
        indices = [column.source_column_index for column in columns]
        if len(set(indices)) != len(indices):
            raise ValueError("Source column indices must be unique")
        return columns


class RequirementInput(APIModel):
    request_text: str = Field(min_length=1, max_length=3000)


class ToolSelectionInput(RequirementInput):
    approved_tools: list[ApprovedToolName] = Field(
        default_factory=lambda: [
            tool
            for tool in ApprovedToolName
            if tool is not ApprovedToolName.NONE
        ],
        min_length=1,
        max_length=6,
    )


class ExplanationInput(APIModel):
    aggregate_results: dict[str, Any] = Field(max_length=100)

    @field_validator("aggregate_results")
    @classmethod
    def limit_payload(cls, value: dict[str, Any]) -> dict[str, Any]:
        if len(json.dumps(value, ensure_ascii=True, default=str).encode("utf-8")) > 64000:
            raise ValueError("Aggregate results exceed the request size limit")
        return value


def _inspection_from_request(request: DatasetInspectionInput) -> DatasetInspection:
    worksheet_names = tuple(
        f"worksheet-{index + 1}" for index in range(request.worksheet_count)
    )
    selected_worksheet = (
        worksheet_names[0]
        if request.selected_worksheet and worksheet_names
        else None
    )
    return DatasetInspection(
        source_name="uploaded dataset",
        file_format=request.file_format,
        worksheet_names=worksheet_names,
        selected_worksheet=selected_worksheet,
        header_row_number=request.header_row_number,
        header_preview=(),
        header_row_candidates=tuple(
            HeaderRowCandidate(
                source_row_number=candidate.source_row_number,
                score=candidate.score,
                matched_attributes=tuple(candidate.matched_attributes),
                values=(),
            )
            for candidate in request.header_row_candidates
        ),
        columns=tuple(
            ColumnInspection(
                source_column_index=column.source_column_index,
                name=column.name,
                pandas_dtype=column.pandas_dtype,
                inferred_type=column.inferred_type,
                sample_values=tuple(column.sample_values),
                candidate_attributes=tuple(column.candidate_attributes),
            )
            for column in request.columns
        ),
    )


def _run_llm(operation: Callable[[], _RESULT]) -> _RESULT:
    try:
        return operation()
    except LLMUnavailableError as error:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The local language model is unavailable",
        ) from error
    except LLMInvalidResponseError as error:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="The local language model returned an invalid response",
        ) from error
    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(error),
        ) from error


@router.post(
    "/dataset/understanding",
    response_model=DatasetUnderstanding,
)
def understand_dataset(
    request: DatasetInspectionInput,
    _identity: AuthenticatedSession = Depends(
        require_permission("datasets:upload")
    ),
    _csrf: AuthenticatedSession = Depends(require_csrf),
    service: OllamaLLMService = Depends(get_llm_service),
) -> DatasetUnderstanding:
    inspection = _inspection_from_request(request)
    return _run_llm(lambda: service.understand_dataset(inspection))


@router.post(
    "/dataset/column-mapping",
    response_model=ColumnMappingSuggestion,
)
def suggest_column_mapping(
    request: DatasetInspectionInput,
    _identity: AuthenticatedSession = Depends(
        require_permission("datasets:upload")
    ),
    _csrf: AuthenticatedSession = Depends(require_csrf),
    service: OllamaLLMService = Depends(get_llm_service),
) -> ColumnMappingSuggestion:
    inspection = _inspection_from_request(request)
    return _run_llm(lambda: service.suggest_column_mapping(inspection))


@router.post(
    "/requirements/understanding",
    response_model=RequirementUnderstanding,
)
def understand_requirement(
    request: RequirementInput,
    _identity: AuthenticatedSession = Depends(
        require_permission("requirements:submit")
    ),
    _csrf: AuthenticatedSession = Depends(require_csrf),
    service: OllamaLLMService = Depends(get_llm_service),
) -> RequirementUnderstanding:
    return _run_llm(lambda: service.understand_requirement(request.request_text))


@router.post(
    "/requirements/tool-selection",
    response_model=ApprovedToolSelection,
)
def select_approved_tool(
    request: ToolSelectionInput,
    _identity: AuthenticatedSession = Depends(
        require_permission("requirements:submit")
    ),
    _csrf: AuthenticatedSession = Depends(require_csrf),
    service: OllamaLLMService = Depends(get_llm_service),
) -> ApprovedToolSelection:
    return _run_llm(
        lambda: service.select_approved_tool(
            request.request_text,
            approved_tools=request.approved_tools,
        )
    )


@router.post(
    "/explanation",
    response_model=ExplanationResponse,
)
def generate_explanation(
    request: ExplanationInput,
    _identity: AuthenticatedSession = Depends(
        require_permission("dashboards:read")
    ),
    _csrf: AuthenticatedSession = Depends(require_csrf),
    service: OllamaLLMService = Depends(get_llm_service),
) -> ExplanationResponse:
    return _run_llm(
        lambda: service.generate_explanation(request.aggregate_results)
    )
