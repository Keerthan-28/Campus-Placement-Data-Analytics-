import unittest

from app.insights import deterministic_insight_fallback, insight_facts, render_insight


class InsightTests(unittest.TestCase):
    def test_fallback_uses_only_supplied_aggregate_and_held_out_metrics(self):
        analytics = {
            "placement_counts": {"Placed": 12, "Not Placed": 8},
            "placement_percentage": 60.0,
        }
        evaluation = {
            "models": [
                {
                    "metrics": {
                        "task": "placement_classification",
                        "held_out_test_count": 5,
                        "accuracy": 0.8,
                        "precision": 0.75,
                        "recall": 1.0,
                        "f1": 0.857,
                    }
                }
            ]
        }

        result = deterministic_insight_fallback(analytics, evaluation)

        self.assertIn("12 placed and 8 not-placed", result["explanation"])
        self.assertIn("60.00%", result["explanation"])
        self.assertIn("held-out placement evaluation", result["explanation"].lower())
        self.assertIn("accuracy 0.800", result["explanation"])
        self.assertEqual(result["source"], "deterministic_fallback")

    def test_missing_metrics_are_not_filled_with_assumed_values(self):
        result = deterministic_insight_fallback({}, {"models": []})

        self.assertIn("not yet sufficient", result["explanation"])
        self.assertNotIn("accuracy", result["explanation"])

    def test_verified_insight_only_uses_selected_server_rendered_facts(self):
        facts = insight_facts({"placement_percentage": 50.0}, {})
        rendered = render_insight(facts, [0])
        self.assertEqual(rendered["explanation"], "The verified placement percentage is 50.00%.")
        self.assertEqual(rendered["verification"], "fact_selection_v1")
        for indices in ([1], [-1], [0, 0], []):
            with self.assertRaises(ValueError):
                render_insight(facts, indices)


if __name__ == "__main__":
    unittest.main()
