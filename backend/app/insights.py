import math
from typing import Any, Mapping


def deterministic_insight_fallback(
    analytics: Mapping[str, Any],
    evaluation: Mapping[str, Any],
) -> dict[str, Any]:
    return render_insight(insight_facts(analytics, evaluation))


def insight_facts(analytics: Mapping[str, Any], evaluation: Mapping[str, Any]) -> list[str]:
    statements = []
    placement_counts = analytics.get("placement_counts", {})
    if isinstance(placement_counts, Mapping):
        placed = placement_counts.get("Placed")
        not_placed = placement_counts.get("Not Placed")
        if isinstance(placed, int) and isinstance(not_placed, int):
            statements.append(
                f"Accepted records include {placed} placed and {not_placed} "
                "not-placed outcomes."
            )

    rate = analytics.get("placement_percentage")
    if isinstance(rate, (int, float)) and math.isfinite(float(rate)):
        statements.append(
            f"The verified placement percentage is {float(rate):.2f}%."
        )

    for unit, stats in (analytics.get("salary_statistics") or {}).items():
        mean = stats.get("mean")
        if isinstance(mean, (int, float)) and math.isfinite(float(mean)):
            statements.append(f"Mean annual salary for {unit} is {mean:,.2f}.")

    participation = (analytics.get("internship_statistics") or {}).get("participation") or {}
    yes, no = participation.get("with_internship"), participation.get("without_internship")
    if isinstance(yes, int) and isinstance(no, int) and yes + no > 0:
        statements.append(f"Internship experience was reported by {yes} students and absent for {no} students.")

    models = evaluation.get("models", [])
    for model in models if isinstance(models, list) else []:
        if not isinstance(model, Mapping):
            continue
        metrics = model.get("metrics", {})
        if not isinstance(metrics, Mapping):
            continue
        task = metrics.get("task")
        if task == "placement_classification":
            values = (
                metrics.get("accuracy"),
                metrics.get("precision"),
                metrics.get("recall"),
                metrics.get("f1"),
            )
            if all(
                isinstance(value, (int, float))
                and math.isfinite(float(value))
                for value in values
            ):
                statements.append(
                    "Held-out placement evaluation ("
                    f"{metrics.get('held_out_test_count', 0)} records): "
                    f"accuracy {values[0]:.3f}, precision {values[1]:.3f}, "
                    f"recall {values[2]:.3f}, F1 {values[3]:.3f}."
                )
        elif task == "salary_regression":
            values = (
                metrics.get("mae"),
                metrics.get("rmse"),
                metrics.get("r_squared"),
            )
            if all(
                isinstance(value, (int, float))
                and math.isfinite(float(value))
                for value in values
            ):
                unit = metrics.get("salary_unit", "the recorded salary unit")
                statements.append(
                    "Held-out salary evaluation "
                    f"({metrics.get('held_out_test_count', 0)} records, {unit}): "
                    f"MAE {values[0]:.2f}, RMSE {values[1]:.2f}, "
                    f"R-squared {values[2]:.3f}."
                )

    unavailable = analytics.get("unavailable_attributes", [])
    if isinstance(unavailable, list) and unavailable:
        statements.append(
            f"Unavailable attributes in accepted records: {', '.join(str(item) for item in unavailable)}."
        )

    if not statements:
        statements.append(
            "There are not yet sufficient verified placement aggregates or "
            "held-out model metrics to summarize."
        )
    return statements


def render_insight(facts: list[str], indices: list[int] | None = None) -> dict[str, Any]:
    if indices is not None and (not indices or len(set(indices)) != len(indices)
                                or any(index < 0 or index >= len(facts) for index in indices)):
        raise ValueError("The selected insight facts are invalid")
    return {
        "explanation": " ".join(facts if indices is None else (facts[index] for index in indices)),
        "caveats": [
            "These results describe accepted records and held-out evaluation only; "
            "they do not establish causal relationships or guarantee individual outcomes."
        ],
        "source": "local_llm" if indices is not None else "deterministic_fallback",
        "verification": "fact_selection_v1",
    }
