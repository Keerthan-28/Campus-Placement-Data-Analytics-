import unittest

from app.data_ingestion import DataIngestion
from app.data_preprocessor import DataPreprocessor
from app.data_validator import (
    DataValidator,
    PLACEMENT_RECORD_SCHEMA,
    RecordClassification,
)


class DataValidatorTests(unittest.TestCase):
    def test_classifies_valid_invalid_clarification_and_duplicate_rows(self):
        source = (
            "Student ID,CGPA,Grading Scale,Internship Count,Placement Status\n"
            "S-1,8.2,10-point,1,Placed\n"
            "S-2,11,10-point,0,Not Placed\n"
            "S-3,7.5,10-point,0,Pending\n"
            "S-1,8.2,10-point,1,Placed\n"
        ).encode()
        ingested = DataIngestion().ingest(source, "placements.csv")
        preprocessed = DataPreprocessor().process(ingested)

        result = DataValidator().validate(preprocessed)
        by_row = {record.source_row_number: record for record in result.records}

        self.assertEqual(by_row[2].classification, RecordClassification.VALID)
        self.assertEqual(by_row[3].classification, RecordClassification.INVALID)
        self.assertIn("cgpa_out_of_range", {issue.issue_code for issue in by_row[3].issues})
        self.assertEqual(
            by_row[4].classification,
            RecordClassification.REQUIRES_CLARIFICATION,
        )
        self.assertIn(
            "unknown_placement_status",
            {issue.issue_code for issue in by_row[4].issues},
        )
        self.assertEqual(by_row[5].classification, RecordClassification.INVALID)
        self.assertIn(
            "duplicate_source_row",
            {issue.issue_code for issue in by_row[5].issues},
        )
        self.assertEqual(
            by_row[5].raw_data["columns"][0]["value"],
            "S-1",
        )

    def test_ambiguous_student_column_requires_clarification(self):
        ingested = DataIngestion().ingest(
            b"Student ID,Student Number,Placement Status\nS-1,S-1,Placed\n",
            "ambiguous.csv",
        )

        result = DataValidator().validate(DataPreprocessor().process(ingested))

        self.assertEqual(
            result.records[0].classification,
            RecordClassification.REQUIRES_CLARIFICATION,
        )
        self.assertIn(
            "ambiguous_column_mapping",
            {issue.issue_code for issue in result.records[0].issues},
        )

    def test_pandera_schema_and_salary_checks_reject_invalid_values(self):
        record = DataValidator().validate_record(
            {
                "student_id": "S-1",
                "cgpa": 3.5,
                "grading_scale": "4-point",
                "internship_count": 1.5,
                "placement_status": "Placed",
                "annual_salary": -1,
                "annual_salary_unit": "INR/year",
            },
            source_row_number=2,
        )

        self.assertEqual(record.classification, RecordClassification.INVALID)
        self.assertTrue(
            {"invalid_internship_count", "invalid_salary"}.issubset(
                {issue.issue_code for issue in record.issues}
            )
        )
        self.assertTrue(PLACEMENT_RECORD_SCHEMA.columns["student_id"].nullable)

    def test_unknown_salary_unit_requires_clarification(self):
        record = DataValidator().validate_record(
            {
                "student_id": "S-1",
                "placement_status": "Placed",
                "annual_salary": 75000,
                "annual_salary_unit": "unknown_currency/year",
            },
            source_row_number=2,
        )

        self.assertEqual(
            record.classification,
            RecordClassification.REQUIRES_CLARIFICATION,
        )
        self.assertIn(
            "unknown_salary_unit",
            {issue.issue_code for issue in record.issues},
        )

    def test_unknown_grading_scale_requires_clarification(self):
        record = DataValidator().validate_record(
            {
                "student_id": "S-1",
                "cgpa": 4.5,
                "grading_scale": "5-point",
                "placement_status": "Placed",
            },
            source_row_number=2,
        )

        self.assertEqual(
            record.classification,
            RecordClassification.REQUIRES_CLARIFICATION,
        )
        self.assertIn(
            "unknown_grading_scale",
            {issue.issue_code for issue in record.issues},
        )


if __name__ == "__main__":
    unittest.main()
