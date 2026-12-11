import json
import unittest

import httpx

from app.data_ingestion import (
    ColumnInspection,
    DatasetInspection,
    HeaderRowCandidate,
)
from app.llm_service import (
    ApprovedToolName,
    ApprovedWorkflowTool,
    ColumnMappingSuggestion,
    LLMInvalidResponseError,
    LLMUnavailableError,
    OllamaLLMService,
    OllamaSettings,
    RequirementUnderstanding,
    WorkflowExecutionPlan,
)


def valid_mapping_response():
    mapped = {"student_id": 0, "cgpa": 1}
    return {
        "mappings": mapped,
        "ambiguous_fields": [],
        "unmapped_fields": [
            field
            for field in (
                "cohort",
                "branch",
                "grading_scale",
                "internship_count",
                "skills",
                "placement_status",
                "annual_salary",
            )
        ],
        "confidence": 0.8,
        "rationale": "The column labels and types match the suggested fields.",
    }


def mock_service(handler, *, retries=0):
    settings = OllamaSettings(
        base_url="http://ollama:11434",
        max_retries=retries,
        retry_backoff_seconds=0,
    )
    client = httpx.Client(
        base_url=settings.base_url,
        transport=httpx.MockTransport(handler),
    )
    return OllamaLLMService(settings, client=client)


def ollama_response(content, status_code=200):
    return httpx.Response(
        status_code,
        json={"message": {"content": json.dumps(content)}},
    )


def sample_inspection():
    return DatasetInspection(
        source_name="private-filename.csv",
        file_format="csv",
        worksheet_names=(),
        selected_worksheet=None,
        header_row_number=1,
        header_preview=(("Student ID", "CGPA"),),
        header_row_candidates=(
            HeaderRowCandidate(
                source_row_number=1,
                score=2,
                matched_attributes=("cgpa", "student_id"),
                values=("Student ID", "CGPA"),
            ),
        ),
        columns=(
            ColumnInspection(
                source_column_index=0,
                name="Student ID",
                pandas_dtype="object",
                inferred_type="text",
                sample_values=("STUDENT-12345",),
                candidate_attributes=("student_id",),
            ),
            ColumnInspection(
                source_column_index=1,
                name="CGPA",
                pandas_dtype="float64",
                inferred_type="number",
                sample_values=(8.4,),
                candidate_attributes=("cgpa",),
            ),
        ),
    )


class LLMServiceTests(unittest.TestCase):
    def test_execution_plan_accepts_only_ordered_approved_tools(self):
        response = {
            "tools": [
                "suggest_column_mapping",
                "preprocess_dataset",
                "validate_dataset",
                "store_accepted_records",
            ],
            "missing_attributes": ["annual_salary"],
            "requires_clarification": False,
            "rationale": "The data can be safely normalized and validated.",
        }
        service = mock_service(lambda _request: ollama_response(response))
        try:
            result = service.create_execution_plan(
                sample_inspection(),
                available_attributes=["student_id", "cgpa"],
            )
        finally:
            service.close()

        self.assertIsInstance(result, WorkflowExecutionPlan)
        self.assertEqual(
            result.tools,
            [
                ApprovedWorkflowTool.SUGGEST_COLUMN_MAPPING,
                ApprovedWorkflowTool.PREPROCESS_DATASET,
                ApprovedWorkflowTool.VALIDATE_DATASET,
                ApprovedWorkflowTool.STORE_ACCEPTED_RECORDS,
            ],
        )

    def test_execution_plan_rejects_missing_mandatory_storage_tool(self):
        response = {
            "tools": ["preprocess_dataset", "validate_dataset"],
            "missing_attributes": [],
            "requires_clarification": False,
            "rationale": "Incomplete plan.",
        }
        service = mock_service(lambda _request: ollama_response(response))
        try:
            with self.assertRaises(LLMInvalidResponseError):
                service.create_execution_plan(
                    sample_inspection(),
                    available_attributes=["student_id", "cgpa"],
                )
        finally:
            service.close()

    def test_execution_plan_rejects_mapping_after_preprocessing(self):
        response = {
            "tools": [
                "preprocess_dataset",
                "suggest_column_mapping",
                "validate_dataset",
                "store_accepted_records",
            ],
            "missing_attributes": [],
            "requires_clarification": False,
            "rationale": "Invalid stage ordering.",
        }
        service = mock_service(lambda _request: ollama_response(response))
        try:
            with self.assertRaises(LLMInvalidResponseError):
                service.create_execution_plan(
                    sample_inspection(),
                    available_attributes=["student_id", "cgpa"],
                )
        finally:
            service.close()

    def test_dataset_understanding_omits_identifier_samples_and_validates_header(self):
        requests = []

        def handler(request):
            payload = json.loads(request.content)
            requests.append(payload)
            return ollama_response(
                {
                    "dataset_type": "placement_records",
                    "header_row_number": 1,
                    "likely_fields": ["student_id", "cgpa"],
                    "ambiguous_column_indices": [],
                    "explanation": "The inspected columns resemble placement data.",
                }
            )

        service = mock_service(handler)
        try:
            result = service.understand_dataset(sample_inspection())
        finally:
            service.close()

        request_text = json.dumps(requests[0])
        self.assertNotIn("STUDENT-12345", request_text)
        self.assertNotIn("private-filename.csv", request_text)
        self.assertIn("8.4", request_text)
        self.assertEqual(result.header_row_number, 1)

    def test_column_mapping_is_a_validated_suggestion_not_an_auto_applied_mapping(self):
        service = mock_service(
            lambda _request: ollama_response(valid_mapping_response())
        )
        try:
            result = service.suggest_column_mapping(sample_inspection())
        finally:
            service.close()

        self.assertIsInstance(result, ColumnMappingSuggestion)
        self.assertEqual(result.mappings, {"student_id": 0, "cgpa": 1})
        self.assertEqual(result.unmapped_fields[0], "cohort")

    def test_column_mapping_normalizes_bounded_percentage_confidence(self):
        response = valid_mapping_response()
        response["confidence"] = 85

        result = ColumnMappingSuggestion.model_validate(response)

        self.assertEqual(result.confidence, 0.85)
        response["confidence"] = 101
        with self.assertRaises(ValueError):
            ColumnMappingSuggestion.model_validate(response)

    def test_unknown_mapping_indices_are_rejected(self):
        response = valid_mapping_response()
        response["mappings"]["cgpa"] = 99
        service = mock_service(lambda _request: ollama_response(response))
        try:
            with self.assertRaises(LLMInvalidResponseError):
                service.suggest_column_mapping(sample_inspection())
        finally:
            service.close()

    def test_requirement_understanding_redacts_student_identifiers(self):
        requests = []

        def handler(request):
            requests.append(json.loads(request.content))
            return ollama_response(
                {
                    "supported": True,
                    "analysis_type": "placement_rate",
                    "group_by": ["branch"],
                    "filters": [],
                    "needs_clarification": False,
                    "clarification_questions": [],
                    "interpretation": "Compare placement rates by branch.",
                }
            )

        service = mock_service(handler)
        try:
            result = service.understand_requirement(
                "Compare placement rate by branch for student ID STUDENT-12345"
            )
        finally:
            service.close()

        prompt = json.dumps(requests[0])
        self.assertNotIn("STUDENT-12345", prompt)
        self.assertIn("[redacted identifier]", prompt)
        self.assertIsInstance(result, RequirementUnderstanding)

    def test_tool_selection_rejects_tools_outside_the_approved_subset(self):
        service = mock_service(
            lambda _request: ollama_response(
                {
                    "tool_name": "branch_comparison",
                    "group_by": ["branch"],
                    "reason": "The request asks to compare branches.",
                }
            )
        )
        try:
            with self.assertRaises(LLMInvalidResponseError):
                service.select_approved_tool(
                    "Compare branches",
                    approved_tools=[ApprovedToolName.PLACEMENT_RATE_SUMMARY],
                )
        finally:
            service.close()

    def test_network_retries_are_bounded_and_then_succeed(self):
        calls = 0

        def handler(_request):
            nonlocal calls
            calls += 1
            if calls < 3:
                return httpx.Response(503)
            return ollama_response(
                {
                    "supported": False,
                    "analysis_type": "unsupported",
                    "group_by": [],
                    "filters": [],
                    "needs_clarification": True,
                    "clarification_questions": ["Which supported analysis is needed?"],
                    "interpretation": "The request needs clarification.",
                }
            )

        service = mock_service(handler, retries=2)
        try:
            service.understand_requirement("Do something")
        finally:
            service.close()

        self.assertEqual(calls, 3)

    def test_exhausted_network_retries_raise_a_safe_unavailable_error(self):
        calls = 0

        def handler(_request):
            nonlocal calls
            calls += 1
            return httpx.Response(503)

        service = mock_service(handler, retries=2)
        try:
            with self.assertRaises(LLMUnavailableError) as raised:
                service.understand_requirement("Summarize placement")
        finally:
            service.close()

        self.assertEqual(calls, 3)
        self.assertNotIn("Summarize placement", str(raised.exception))

    def test_explanations_receive_only_non_identifier_aggregate_fields(self):
        requests = []

        def handler(request):
            requests.append(json.loads(request.content))
            return ollama_response(
                {
                    "explanation": "The supplied placement rate is 0.72.",
                    "caveats": ["Only the provided aggregate is described."],
                }
            )

        service = mock_service(handler)
        try:
            service.generate_explanation(
                {
                    "placement_rate": 0.72,
                    "student_ids": ["STUDENT-1"],
                    "student_name": "Private Name",
                    "branch": "Engineering",
                }
            )
        finally:
            service.close()

        prompt = json.dumps(requests[0])
        self.assertNotIn("STUDENT-1", prompt)
        self.assertNotIn("Private Name", prompt)
        self.assertIn("Engineering", prompt)

    def test_explanations_refuse_context_containing_only_identifiers(self):
        service = mock_service(
            lambda _request: self.fail("No Ollama request should be made")
        )
        try:
            with self.assertRaises(ValueError):
                service.generate_explanation(
                    {"student_ids": ["STUDENT-1"], "student_name": "Private Name"}
                )
        finally:
            service.close()

    def test_external_ollama_hosts_and_unbounded_retries_are_rejected(self):
        with self.assertRaises(ValueError):
            OllamaSettings(base_url="https://example.com")
        with self.assertRaises(ValueError):
            OllamaSettings(max_retries=4)

    def test_rejects_truncated_response_and_incomplete_explanation(self):
        truncated = mock_service(
            lambda _request: httpx.Response(
                200,
                json={
                    "done_reason": "length",
                    "message": {
                        "content": json.dumps(
                            {
                                "explanation": "The rate is 68%.",
                                "caveats": ["Limited sample."],
                            }
                        )
                    },
                },
            )
        )
        incomplete = mock_service(
            lambda _request: ollama_response(
                {
                    "explanation": "Truncated sentence without punctuation",
                    "caveats": [],
                }
            )
        )
        try:
            with self.assertRaises(LLMInvalidResponseError):
                truncated.generate_explanation({"placement_percentage": 68.0})
            with self.assertRaises(LLMInvalidResponseError):
                incomplete.generate_explanation({"placement_percentage": 68.0})
        finally:
            truncated.close()
            incomplete.close()


if __name__ == "__main__":
    unittest.main()
