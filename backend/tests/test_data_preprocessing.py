import io
import unittest

import pandas as pd
from openpyxl import Workbook

from app.data_ingestion import DataIngestion, DataIngestionError
from app.data_preprocessor import DataPreprocessor
from test_upload_manager import xls_bytes


class DataPreprocessingTests(unittest.TestCase):
    def setUp(self):
        self.ingestion = DataIngestion()

    def test_csv_preamble_duplicate_removal_and_confirmed_normalization(self):
        content = (
            "Placement records, confidential\r\n"
            "Student ID,Cohort,Branch,CGPA,Grading Scale,Internships,Skills,Placement Status,Salary (INR per month)\r\n"
            "001,2025,cse,8.5,10-point,2,Python; SQL; python,yes,50000\r\n"
            "001,2025,cse,8.5,10-point,2,Python; SQL; python,yes,50000\r\n"
        ).encode()

        dataset = self.ingestion.ingest(content, "placement.csv")
        result = DataPreprocessor().process(dataset)

        self.assertEqual(dataset.inspection.header_row_number, 2)
        self.assertEqual(result.duplicate_source_rows, (4,))
        self.assertEqual(result.processed_frame["source_row_number"].tolist(), [3])
        self.assertEqual(result.processed_frame.loc[0, "student_id"], "001")
        self.assertEqual(
            result.processed_frame.loc[0, "branch"],
            "Computer Science and Engineering",
        )
        self.assertEqual(result.processed_frame.loc[0, "skills"], ["Python", "SQL"])
        self.assertEqual(result.processed_frame.loc[0, "placement_status"], "Placed")
        self.assertEqual(result.processed_frame.loc[0, "annual_salary"], 600000)
        self.assertEqual(result.processed_frame.loc[0, "annual_salary_unit"], "INR/year")
        self.assertEqual(result.original_frame.iloc[0, 0], "001")
        self.assertEqual(result.original_frame.iloc[0, 2], "cse")

    def test_xlsx_inspection_and_header_row_source_numbers(self):
        workbook = Workbook()
        worksheet = workbook.active
        worksheet.title = "Placement"
        worksheet.append(["Annual Placement Report"])
        worksheet.append(["Student ID", "CGPA", "CGPA Scale"])
        worksheet.append(["S-1", 3.2, "4-point"])
        content = io.BytesIO()
        workbook.save(content)

        dataset = self.ingestion.ingest(content.getvalue(), "students.xlsx")
        result = DataPreprocessor().process(dataset)

        self.assertEqual(dataset.inspection.worksheet_names, ("Placement",))
        self.assertEqual(dataset.inspection.header_row_number, 2)
        self.assertEqual(result.processed_frame.loc[0, "source_row_number"], 3)
        self.assertEqual(result.processed_frame.loc[0, "cgpa"], 3.2)
        self.assertEqual(result.processed_frame.loc[0, "grading_scale"], "4-point")

    def test_multiple_worksheets_are_reported_and_can_be_selected(self):
        workbook = Workbook()
        workbook.active.title = "Summary"
        workbook.active.append(["Placement report"])
        placements = workbook.create_sheet("Placements")
        placements.append(["Student ID", "CGPA"])
        placements.append(["S-3", 7.5])
        content = io.BytesIO()
        workbook.save(content)

        unresolved = self.ingestion.ingest(content.getvalue(), "multi-sheet.xlsx")
        selected = self.ingestion.ingest(
            content.getvalue(),
            "multi-sheet.xlsx",
            sheet_name="Placements",
        )

        self.assertIn(
            "ambiguous_worksheet_selection",
            {issue.issue_code for issue in unresolved.issues},
        )
        self.assertEqual(selected.inspection.selected_worksheet, "Placements")
        self.assertEqual(selected.raw_frame.loc[0, "Student ID"], "S-3")

    def test_xls_workbook_is_read_and_unknown_columns_are_reported(self):
        dataset = self.ingestion.ingest(xls_bytes(), "legacy.xls")

        self.assertEqual(dataset.inspection.file_format, "xls")
        self.assertGreater(len(dataset.inspection.columns), 0)
        self.assertGreater(len(dataset.raw_frame), 0)

    def test_corrupted_excel_workbooks_raise_ingestion_errors(self):
        for filename in ("broken.xlsx", "broken.xls"):
            with self.subTest(filename=filename):
                with self.assertRaises(DataIngestionError):
                    self.ingestion.ingest(b"not an Excel workbook", filename)

    def test_explicit_header_row_outside_preview_is_selected(self):
        preamble = "".join(f"Report line {index}\n" for index in range(30))
        content = (
            preamble
            + "Student ID,CGPA,Grading Scale\n"
            + "S-2,8.0,10-point\n"
        ).encode()

        dataset = self.ingestion.ingest(
            content, "late-header.csv", header_row=31
        )

        self.assertEqual(dataset.inspection.header_row_number, 31)
        self.assertEqual(
            dataset.inspection.header_row_candidates[0].source_row_number, 31
        )
        self.assertEqual(dataset.raw_frame.iloc[0, 0], "S-2")

    def test_ambiguous_column_mapping_can_be_resolved_by_position(self):
        content = b"Student ID,Student Number,CGPA\nS-1,S-1,8.1\n"

        unresolved = self.ingestion.ingest(content, "ambiguous.csv")
        resolved = self.ingestion.ingest(
            content,
            "ambiguous.csv",
            column_mapping={"student_id": 1},
        )

        self.assertTrue(unresolved.requires_clarification)
        self.assertEqual(
            unresolved.column_mappings["student_id"].status, "ambiguous"
        )
        self.assertEqual(resolved.column_mappings["student_id"].source_column_index, 1)

    def test_unknown_scale_and_salary_units_are_not_guessed(self):
        dataset = self.ingestion.ingest(
            b"CGPA,CGPA Scale,Salary\n3.8,5-point,85000\n",
            "uncertain-units.csv",
        )
        result = DataPreprocessor().process(dataset)
        issue_codes = {issue.issue_code for issue in result.issues}

        self.assertTrue(result.requires_clarification)
        self.assertIn("unknown_grading_scale", issue_codes)
        self.assertIn("unknown_salary_unit", issue_codes)
        self.assertEqual(result.processed_frame.loc[0, "cgpa"], 3.8)
        self.assertTrue(pd.isna(result.processed_frame.loc[0, "annual_salary"]))

    def test_ambiguous_numeric_ranges_are_not_coerced_to_the_first_number(self):
        dataset = self.ingestion.ingest(
            b"CGPA,Grading Scale,Internship Count,Annual Salary\n"
            b"3.2,4-point,2 internships,USD 70-80 thousand per annum\n",
            "ambiguous-numeric.csv",
        )
        result = DataPreprocessor().process(dataset)

        self.assertEqual(result.processed_frame.loc[0, "internship_count"], 2)
        self.assertTrue(pd.isna(result.processed_frame.loc[0, "annual_salary"]))
        self.assertIn(
            "unknown_salary_unit",
            {issue.issue_code for issue in result.issues},
        )

    def test_scale_conversion_only_occurs_when_explicitly_configured(self):
        dataset = self.ingestion.ingest(
            b"CGPA,Grading Scale\n3.2,4-point\n",
            "grading.csv",
        )

        unchanged = DataPreprocessor().process(dataset)
        converted = DataPreprocessor(
            grading_scale_conversions={"4-point": ("10-point", 2.5)}
        ).process(dataset)

        self.assertEqual(unchanged.processed_frame.loc[0, "cgpa"], 3.2)
        self.assertEqual(converted.processed_frame.loc[0, "cgpa"], 8.0)
        self.assertEqual(converted.processed_frame.loc[0, "grading_scale"], "10-point")
        self.assertIn(
            "grading_scale_converted",
            {issue.issue_code for issue in converted.issues},
        )

    def test_grading_scale_in_cgpa_ratio_is_detected_without_invention(self):
        dataset = self.ingestion.ingest(
            b"CGPA\n8/10\n",
            "ratio.csv",
        )
        result = DataPreprocessor().process(dataset)

        self.assertEqual(result.processed_frame.loc[0, "cgpa"], 8.0)
        self.assertEqual(result.processed_frame.loc[0, "grading_scale"], "10-point")
        self.assertFalse(result.requires_clarification)

    def test_missing_values_remain_missing_and_empty_rows_are_removed(self):
        dataset = self.ingestion.ingest(
            b"Student ID,CGPA\nS-1,\n,\n",
            "missing.csv",
        )
        result = DataPreprocessor().process(dataset)

        self.assertEqual(result.empty_source_rows, (3,))
        self.assertEqual(len(result.processed_frame), 1)
        self.assertEqual(result.processed_frame.loc[0, "student_id"], "S-1")
        self.assertTrue(pd.isna(result.processed_frame.loc[0, "cgpa"]))
        self.assertTrue(pd.isna(result.processed_frame.loc[0, "annual_salary"]))

    def test_distinguishes_missing_internships_and_skills_from_confirmed_zero_and_none(
        self,
    ):
        dataset = self.ingestion.ingest(
            b"Student ID,Internships,Skills\n"
            b"S-1,0,None\n"
            b"S-2,,\n",
            "skills-internships.csv",
        )
        result = DataPreprocessor().process(dataset)

        self.assertEqual(result.processed_frame.loc[0, "internship_count"], 0)
        self.assertEqual(result.processed_frame.loc[0, "skills"], [])
        self.assertTrue(pd.isna(result.processed_frame.loc[1, "internship_count"]))
        self.assertTrue(pd.isna(result.processed_frame.loc[1, "skills"]))

    def test_confirmed_scale_and_salary_unit_reuse_respects_conflicts(self):
        dataset = self.ingestion.ingest(
            b"Student ID,CGPA,Salary,Placement Status\n"
            b"S-1,68.5,350000,Placed\n"
            b"S-2,72.0,USD 60000 per year,Placed\n",
            "confirmed-units.csv",
        )
        result = DataPreprocessor().process(
            dataset,
            confirmed_grading_scale="percentage",
            confirmed_salary_unit="INR/year",
        )

        self.assertEqual(result.processed_frame.loc[0, "grading_scale"], "percentage")
        self.assertEqual(result.processed_frame.loc[0, "annual_salary"], 350000)
        self.assertEqual(result.processed_frame.loc[0, "annual_salary_unit"], "INR/year")
        self.assertEqual(result.processed_frame.loc[1, "annual_salary"], 60000)
        self.assertEqual(result.processed_frame.loc[1, "annual_salary_unit"], "USD/year")


if __name__ == "__main__":
    unittest.main()
