import hashlib
import json
import math
import os
import re
import tempfile
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

import joblib
import numpy as np
import pandas as pd
from sklearn.compose import ColumnTransformer
from sklearn.dummy import DummyClassifier, DummyRegressor
from sklearn.ensemble import RandomForestClassifier, RandomForestRegressor
from sklearn.impute import SimpleImputer
from sklearn.inspection import permutation_importance
from sklearn.linear_model import LogisticRegression, Ridge
from sklearn.metrics import (
    accuracy_score,
    confusion_matrix,
    f1_score,
    make_scorer,
    mean_absolute_error,
    mean_squared_error,
    precision_score,
    r2_score,
    recall_score,
)
from sklearn.model_selection import KFold, StratifiedKFold, cross_validate, train_test_split
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import MultiLabelBinarizer, OneHotEncoder, StandardScaler
from sklearn.base import BaseEstimator, TransformerMixin
from sqlalchemy import String, cast, func, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from .database import get_engine
from .models import (
    ImportedPlacementRecord,
    ModelVersion,
    UploadedFile,
    WorkflowExecution,
)


CORE_FEATURE_COLUMNS = ("cgpa", "internship_count", "skills", "branch")
FEATURE_COLUMNS = CORE_FEATURE_COLUMNS
EXTRA_NUMERIC_FEATURES = ("ssc_p", "hsc_p", "degree_p", "mba_p", "etest_p")
EXTRA_CATEGORICAL_FEATURES = ("workex", "degree_t", "specialisation")
EXTRA_PREPLACEMENT_FEATURES = (
    *EXTRA_NUMERIC_FEATURES,
    *EXTRA_CATEGORICAL_FEATURES,
)
PIPELINE_VERSION = "placement-features-v4"
MIN_CLASSIFICATION_ROWS = 20
MIN_REGRESSION_ROWS = 20
TEST_FRACTION = 0.25
RANDOM_STATE = 42
PERMUTATION_REPEATS = 5
_NO_SKILLS_MARKERS = {"none", "nil", "no skills", "no skill"}
_RF_CANDIDATES = (
    {"max_depth": None, "min_samples_leaf": 2},
    {"max_depth": 6, "min_samples_leaf": 2},
    {"max_depth": 10, "min_samples_leaf": 2},
    {"max_depth": None, "min_samples_leaf": 4},
    {"max_depth": 6, "min_samples_leaf": 4},
)


class ModelArtifactError(RuntimeError):
    pass


class ModelUnavailableError(RuntimeError):
    pass


class SkillsMultiHotEncoder(BaseEstimator, TransformerMixin):
    def fit(self, values, y=None):
        self.encoder_ = MultiLabelBinarizer()
        self.encoder_.fit(
            [self._tokens(value) for value in self._values(values)]
        )
        return self

    def transform(self, values):
        return self.encoder_.transform(
            [self._tokens(value) for value in self._values(values)]
        )

    def get_feature_names_out(self, input_features=None):
        return np.asarray(
            [f"skill_{name}" for name in self.encoder_.classes_],
            dtype=object,
        )

    @staticmethod
    def _values(values) -> list[Any]:
        if isinstance(values, pd.DataFrame):
            return values.iloc[:, 0].tolist()
        return np.asarray(values, dtype=object).reshape(-1).tolist()

    @staticmethod
    def _tokens(value: Any) -> list[str]:
        if value is None or (
            isinstance(value, (float, np.floating)) and math.isnan(float(value))
        ):
            return ["__MISSING_SKILLS__"]
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return ["__MISSING_SKILLS__"]
            if stripped.casefold() in _NO_SKILLS_MARKERS:
                return ["__NO_SKILLS__"]
            values = re.split(r"[,;|\n\r]+", stripped)
        elif isinstance(value, (list, tuple, set, np.ndarray)):
            values = list(value)
            if not values:
                return ["__NO_SKILLS__"]
        else:
            values = [value]
        tokens = sorted(
            {
                token.strip().casefold()
                for token in values
                if isinstance(token, str) and token.strip()
            }
        )
        return tokens if tokens else ["__NO_SKILLS__"]


def build_feature_pipeline(
    estimator,
    *,
    feature_columns: Sequence[str] = CORE_FEATURE_COLUMNS,
    scale_numeric: bool = False,
) -> Pipeline:
    selected = tuple(feature_columns)
    numeric_cols = [
        col
        for col in ("cgpa", "internship_count", *EXTRA_NUMERIC_FEATURES)
        if col in selected
    ]
    categorical_cols = [
        col
        for col in ("branch", *EXTRA_CATEGORICAL_FEATURES)
        if col in selected
    ]
    transformers = []
    if numeric_cols:
        numeric_steps: list[tuple[str, Any]] = [
            (
                "imputer",
                SimpleImputer(
                    strategy="median",
                    add_indicator=True,
                    keep_empty_features=True,
                ),
            )
        ]
        if scale_numeric:
            numeric_steps.append(("scaler", StandardScaler()))
        transformers.append(("numeric", Pipeline(numeric_steps), numeric_cols))
    if "skills" in selected:
        transformers.append(("skills", SkillsMultiHotEncoder(), ["skills"]))
    if categorical_cols:
        categorical = Pipeline(
            [
                (
                    "imputer",
                    SimpleImputer(
                        strategy="constant",
                        fill_value="__MISSING_BRANCH__",
                    ),
                ),
                ("one_hot", OneHotEncoder(handle_unknown="ignore")),
            ]
        )
        transformers.append(("categorical", categorical, categorical_cols))
    features = ColumnTransformer(transformers, remainder="drop")
    return Pipeline([("features", features), ("model", estimator)])


class PlacementModelService:
    def __init__(
        self,
        engine: Engine | None = None,
        artifact_dir: str | Path | None = None,
        *,
        extra_features: Sequence[str] | None = None,
    ):
        self.engine = engine or get_engine()
        self.session_factory = sessionmaker(
            bind=self.engine, expire_on_commit=False
        )
        self.artifact_dir = Path(
            artifact_dir
            or os.getenv("MODEL_ARTIFACT_DIR", "/app/model-artifacts")
        ).expanduser()
        self.extra_features = self._resolve_extra_features(extra_features)

    @staticmethod
    def _resolve_extra_features(
        extra_features: Sequence[str] | None,
    ) -> tuple[str, ...]:
        if extra_features is None:
            raw = os.getenv("ML_ADDITIONAL_PREPLACEMENT_FEATURES")
            if raw is None:
                candidates = list(EXTRA_PREPLACEMENT_FEATURES)
            elif not raw.strip() or raw.strip().casefold() == "none":
                candidates = []
            else:
                candidates = [
                    item.strip() for item in raw.split(",") if item.strip()
                ]
        else:
            candidates = [str(item).strip() for item in extra_features]

        unknown = [
            name for name in candidates if name not in EXTRA_PREPLACEMENT_FEATURES
        ]
        if unknown:
            raise ValueError(
                f"Unsupported additional ML features: {', '.join(unknown)}"
            )
        deduped: list[str] = []
        for name in candidates:
            if name not in deduped:
                deduped.append(name)
        return tuple(deduped)

    def train_models(self) -> dict[str, Any]:
        records = self._load_training_records()
        if not records:
            return self._skipped_training_result(
                0,
                list(CORE_FEATURE_COLUMNS),
                "No accepted placement records are available.",
            )
        active_features = self._active_features(records)
        missing_features = self._missing_features(records, active_features)
        by_scale: dict[str, list[dict[str, Any]]] = defaultdict(list)
        missing_scale_count = 0
        for record in records:
            scale = record["grading_scale"]
            if scale:
                by_scale[scale].append(record)
            else:
                missing_scale_count += 1

        classifier_results = []
        regressor_results = []
        for scale, scale_records in sorted(by_scale.items()):
            scale_features = self._active_features(scale_records)
            scale_missing = self._missing_features(scale_records, scale_features)
            classifier_results.append(
                self._train_classifier(
                    scale, scale_records, scale_features, scale_missing
                )
            )
            salary_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for record in scale_records:
                if record["annual_salary"] is not None and record["annual_salary_unit"]:
                    salary_groups[record["annual_salary_unit"]].append(record)
            for unit, salary_records in sorted(salary_groups.items()):
                reg_features = self._active_features(salary_records)
                reg_missing = self._missing_features(salary_records, reg_features)
                regressor_results.append(
                    self._train_regressor(
                        scale, unit, salary_records, reg_features, reg_missing
                    )
                )

        model_count = sum(
            result["status"] == "completed"
            for result in classifier_results + regressor_results
        )
        return {
            "status": "completed" if model_count else "insufficient_training_data",
            "training_record_count": len(records),
            "active_features": list(active_features),
            "missing_attributes": sorted(
                set(missing_features)
                | ({"grading_scale"} if missing_scale_count else set())
            ),
            "untrained_record_count": missing_scale_count,
            "classifier_models": classifier_results,
            "salary_models": regressor_results,
        }

    def predict_placement(
        self,
        features: Mapping[str, Any],
        grading_scale: str,
    ) -> dict[str, Any]:
        model_name = self._classifier_name(grading_scale)
        version = self._latest_model(model_name)
        pipeline = self._load_pipeline(version)
        expected_columns = self._pipeline_feature_columns(pipeline, version)
        frame = self._feature_frame(features, expected_columns)
        probabilities = pipeline.predict_proba(frame)[0]
        class_labels = [str(label) for label in pipeline.named_steps["model"].classes_]
        probability_by_class = {
            label: round(float(probability), 6)
            for label, probability in zip(class_labels, probabilities)
        }
        placed_probability = probability_by_class.get("Placed", 0.0)
        predicted = pipeline.predict(frame)[0] == "Placed"
        return {
            "model_version_id": str(version.id),
            "model_name": version.model_name,
            "version": version.version,
            "grading_scale": grading_scale,
            "predicted_placement": bool(predicted),
            "placement_probability": placed_probability,
            "probabilities": probability_by_class,
        }

    def predict_salary(
        self,
        features: Mapping[str, Any],
        grading_scale: str,
        salary_unit: str,
    ) -> dict[str, Any]:
        model_name = self._regressor_name(grading_scale, salary_unit)
        version = self._latest_model(model_name)
        pipeline = self._load_pipeline(version)
        expected_columns = self._pipeline_feature_columns(pipeline, version)
        estimate = float(
            pipeline.predict(self._feature_frame(features, expected_columns))[0]
        )
        return {
            "model_version_id": str(version.id),
            "model_name": version.model_name,
            "version": version.version,
            "grading_scale": grading_scale,
            "salary_unit": salary_unit,
            "estimated_annual_salary": round(estimate, 2),
        }

    def list_models(self) -> list[dict[str, Any]]:
        with self.session_factory() as session:
            versions = session.scalars(
                select(ModelVersion).where(
                    ModelVersion.metrics["pipeline_version"].as_string() == PIPELINE_VERSION
                ).order_by(
                    ModelVersion.created_at.desc(),
                    ModelVersion.model_name,
                    ModelVersion.version.desc(),
                )
            ).all()
            summaries = []
            for version in versions:
                summary = self._model_summary(version)
                summary["metrics"] = {
                    key: value
                    for key, value in summary["metrics"].items()
                    if key not in {"artifact_sha256", "training_fingerprint"}
                }
                summaries.append(summary)
            return summaries

    def _train_classifier(
        self,
        grading_scale: str,
        records: Sequence[dict[str, Any]],
        active_features: Sequence[str],
        missing_features: Sequence[str],
    ) -> dict[str, Any]:
        labeled = [
            record
            for record in records
            if record["placement_status"] in {"Placed", "Not Placed"}
        ]
        counts = defaultdict(int)
        for record in labeled:
            counts[record["placement_status"]] += 1
        if (
            len(labeled) < MIN_CLASSIFICATION_ROWS
            or len(counts) != 2
            or min(counts.values(), default=0) < 2
        ):
            return {
                "status": "insufficient_training_data",
                "grading_scale": grading_scale,
                "labeled_record_count": len(labeled),
                "reason": (
                    "At least 20 labeled records and two examples of each "
                    "placement outcome are required."
                ),
            }

        model_name = self._classifier_name(grading_scale)
        cached = self._cached_model_result(
            model_name, "RandomForestClassifier", labeled, None, active_features
        )
        if cached is not None:
            return cached

        frame = self._feature_frame_from_records(labeled, active_features)
        target = np.asarray([row["placement_status"] for row in labeled])
        try:
            x_train, x_test, y_train, y_test = train_test_split(
                frame,
                target,
                test_size=TEST_FRACTION,
                random_state=RANDOM_STATE,
                stratify=target,
            )
        except ValueError as error:
            return {
                "status": "insufficient_training_data",
                "grading_scale": grading_scale,
                "labeled_record_count": len(labeled),
                "reason": str(error)[:240],
            }

        best_params, cv_summary = self._select_and_cv_classifier(
            x_train, y_train, active_features
        )
        pipeline = build_feature_pipeline(
            RandomForestClassifier(
                n_estimators=200,
                max_features="sqrt",
                max_depth=best_params["max_depth"],
                min_samples_leaf=best_params["min_samples_leaf"],
                class_weight="balanced_subsample",
                random_state=RANDOM_STATE,
                n_jobs=1,
            ),
            feature_columns=active_features,
        )
        pipeline.fit(x_train, y_train)
        predictions = pipeline.predict(x_test)
        matrix = confusion_matrix(
            y_test,
            predictions,
            labels=["Not Placed", "Placed"],
        )
        importance = self._permutation_importance(
            pipeline,
            x_test,
            y_test,
            make_scorer(
                f1_score,
                pos_label="Placed",
                zero_division=0,
            ),
            active_features,
        )
        held_out_baselines = self._evaluate_classification_baselines(
            x_train, y_train, x_test, y_test, active_features
        )
        metrics = {
            "task": "placement_classification",
            "grading_scale": grading_scale,
            "features": list(active_features),
            "missing_feature_attributes": list(missing_features),
            "training_data_count": len(x_train),
            "held_out_test_count": len(x_test),
            "random_state": RANDOM_STATE,
            "test_fraction": TEST_FRACTION,
            "selected_hyperparameters": {
                "n_estimators": 200,
                **best_params,
            },
            "accuracy": float(accuracy_score(y_test, predictions)),
            "precision": float(
                precision_score(
                    y_test, predictions, pos_label="Placed", zero_division=0
                )
            ),
            "recall": float(
                recall_score(
                    y_test, predictions, pos_label="Placed", zero_division=0
                )
            ),
            "f1": float(
                f1_score(
                    y_test, predictions, pos_label="Placed", zero_division=0
                )
            ),
            "confusion_matrix": {
                "labels": ["Not Placed", "Placed"],
                "matrix": matrix.tolist(),
            },
            "cross_validation": cv_summary,
            "baseline_comparison": {
                "selection_scope": "training_split_only",
                "held_out_test_independent": True,
                "held_out_test": held_out_baselines,
            },
            "grouped_permutation_importance": importance,
        }
        return self._fit_and_register(
            model_name,
            "RandomForestClassifier",
            "placement_classification",
            grading_scale,
            None,
            labeled,
            pipeline,
            metrics,
            active_features,
        )

    def _train_regressor(
        self,
        grading_scale: str,
        salary_unit: str,
        records: Sequence[dict[str, Any]],
        active_features: Sequence[str],
        missing_features: Sequence[str],
    ) -> dict[str, Any]:
        labeled = [
            record
            for record in records
            if record["annual_salary"] is not None
            and record["placement_status"] == "Placed"
        ]
        if len(labeled) < MIN_REGRESSION_ROWS:
            return {
                "status": "insufficient_training_data",
                "grading_scale": grading_scale,
                "salary_unit": salary_unit,
                "labeled_record_count": len(labeled),
                "reason": (
                    "At least 20 records with a confirmed salary unit are required."
                ),
            }
        model_name = self._regressor_name(grading_scale, salary_unit)
        cached = self._cached_model_result(
            model_name,
            "RandomForestRegressor",
            labeled,
            salary_unit,
            active_features,
        )
        if cached is not None:
            return cached
        frame = self._feature_frame_from_records(labeled, active_features)
        target = np.asarray(
            [record["annual_salary"] for record in labeled],
            dtype=float,
        )
        x_train, x_test, y_train, y_test = train_test_split(
            frame,
            target,
            test_size=TEST_FRACTION,
            random_state=RANDOM_STATE,
        )
        best_params, cv_summary = self._select_and_cv_regressor(
            x_train, y_train, active_features
        )
        pipeline = build_feature_pipeline(
            RandomForestRegressor(
                n_estimators=200,
                max_depth=best_params["max_depth"],
                min_samples_leaf=best_params["min_samples_leaf"],
                random_state=RANDOM_STATE,
                n_jobs=1,
            ),
            feature_columns=active_features,
        )
        pipeline.fit(x_train, y_train)
        predictions = pipeline.predict(x_test)
        importance = self._permutation_importance(
            pipeline,
            x_test,
            y_test,
            "neg_mean_absolute_error",
            active_features,
        )
        held_out_baselines = self._evaluate_regression_baselines(
            x_train, y_train, x_test, y_test, active_features
        )
        metrics = {
            "task": "salary_regression",
            "grading_scale": grading_scale,
            "salary_unit": salary_unit,
            "features": list(active_features),
            "missing_feature_attributes": list(missing_features),
            "training_data_count": len(x_train),
            "held_out_test_count": len(x_test),
            "random_state": RANDOM_STATE,
            "test_fraction": TEST_FRACTION,
            "selected_hyperparameters": {
                "n_estimators": 200,
                **best_params,
            },
            "mae": float(mean_absolute_error(y_test, predictions)),
            "rmse": float(mean_squared_error(y_test, predictions) ** 0.5),
            "r_squared": float(r2_score(y_test, predictions)),
            "cross_validation": cv_summary,
            "baseline_comparison": {
                "selection_scope": "training_split_only",
                "held_out_test_independent": True,
                "held_out_test": held_out_baselines,
            },
            "grouped_permutation_importance": importance,
        }
        return self._fit_and_register(
            model_name,
            "RandomForestRegressor",
            "salary_regression",
            grading_scale,
            salary_unit,
            labeled,
            pipeline,
            metrics,
            active_features,
        )

    @staticmethod
    def _select_and_cv_classifier(
        x_train: pd.DataFrame,
        y_train: np.ndarray,
        active_features: Sequence[str],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        min_class = min(Counter(y_train).values(), default=0)
        n_splits = min(5, int(min_class))
        default_params = {"max_depth": None, "min_samples_leaf": 2}
        if n_splits < 2:
            return default_params, {
                "method": "StratifiedKFold",
                "n_splits": 0,
                "reason": "Insufficient samples per class in training split for cross-validation.",
            }
        cv = StratifiedKFold(
            n_splits=n_splits, shuffle=True, random_state=RANDOM_STATE
        )
        scoring = {
            "accuracy": "accuracy",
            "f1": make_scorer(f1_score, pos_label="Placed", zero_division=0),
        }
        best_score = (-1.0, -1.0, -1)
        best_params = default_params
        best_rf_cv: dict[str, float] = {}
        for candidate in _RF_CANDIDATES:
            rf_pipe = build_feature_pipeline(
                RandomForestClassifier(
                    n_estimators=200,
                    max_features="sqrt",
                    max_depth=candidate["max_depth"],
                    min_samples_leaf=candidate["min_samples_leaf"],
                    class_weight="balanced_subsample",
                    random_state=RANDOM_STATE,
                    n_jobs=1,
                ),
                feature_columns=active_features,
            )
            scores = cross_validate(
                rf_pipe, x_train, y_train, cv=cv, scoring=scoring, n_jobs=1
            )
            mean_f1 = float(np.mean(scores["test_f1"]))
            mean_acc = float(np.mean(scores["test_accuracy"]))
            rank = (
                round(mean_f1, 6),
                round(mean_acc, 6),
                1 if candidate["max_depth"] is not None else 0,
            )
            if rank > best_score:
                best_score = rank
                best_params = dict(candidate)
                best_rf_cv = {
                    "f1_mean": mean_f1,
                    "f1_std": float(np.std(scores["test_f1"])),
                    "accuracy_mean": mean_acc,
                    "accuracy_std": float(np.std(scores["test_accuracy"])),
                }

        dummy_scores = cross_validate(
            build_feature_pipeline(
                DummyClassifier(strategy="most_frequent"),
                feature_columns=active_features,
            ),
            x_train,
            y_train,
            cv=cv,
            scoring=scoring,
            n_jobs=1,
        )
        logreg_scores = cross_validate(
            build_feature_pipeline(
                LogisticRegression(
                    max_iter=1000,
                    class_weight="balanced",
                    random_state=RANDOM_STATE,
                ),
                feature_columns=active_features,
                scale_numeric=True,
            ),
            x_train,
            y_train,
            cv=cv,
            scoring=scoring,
            n_jobs=1,
        )
        return best_params, {
            "method": "StratifiedKFold",
            "n_splits": n_splits,
            "random_state": RANDOM_STATE,
            "random_forest": best_rf_cv,
            "dummy_most_frequent": {
                "f1_mean": float(np.mean(dummy_scores["test_f1"])),
                "f1_std": float(np.std(dummy_scores["test_f1"])),
                "accuracy_mean": float(np.mean(dummy_scores["test_accuracy"])),
                "accuracy_std": float(np.std(dummy_scores["test_accuracy"])),
            },
            "logistic_regression": {
                "f1_mean": float(np.mean(logreg_scores["test_f1"])),
                "f1_std": float(np.std(logreg_scores["test_f1"])),
                "accuracy_mean": float(np.mean(logreg_scores["test_accuracy"])),
                "accuracy_std": float(np.std(logreg_scores["test_accuracy"])),
            },
        }

    @staticmethod
    def _evaluate_classification_baselines(
        x_train: pd.DataFrame,
        y_train: np.ndarray,
        x_test: pd.DataFrame,
        y_test: np.ndarray,
        active_features: Sequence[str],
    ) -> dict[str, dict[str, float]]:
        results: dict[str, dict[str, float]] = {}
        baselines = {
            "dummy_most_frequent": build_feature_pipeline(
                DummyClassifier(strategy="most_frequent"),
                feature_columns=active_features,
            ),
            "logistic_regression": build_feature_pipeline(
                LogisticRegression(
                    max_iter=1000,
                    class_weight="balanced",
                    random_state=RANDOM_STATE,
                ),
                feature_columns=active_features,
                scale_numeric=True,
            ),
        }
        for name, pipe in baselines.items():
            pipe.fit(x_train, y_train)
            preds = pipe.predict(x_test)
            results[name] = {
                "accuracy": float(accuracy_score(y_test, preds)),
                "precision": float(
                    precision_score(
                        y_test, preds, pos_label="Placed", zero_division=0
                    )
                ),
                "recall": float(
                    recall_score(
                        y_test, preds, pos_label="Placed", zero_division=0
                    )
                ),
                "f1": float(
                    f1_score(
                        y_test, preds, pos_label="Placed", zero_division=0
                    )
                ),
            }
        return results

    @staticmethod
    def _select_and_cv_regressor(
        x_train: pd.DataFrame,
        y_train: np.ndarray,
        active_features: Sequence[str],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        n_splits = min(5, len(x_train))
        default_params = {"max_depth": None, "min_samples_leaf": 2}
        if n_splits < 2:
            return default_params, {
                "method": "KFold",
                "n_splits": 0,
                "reason": "Insufficient samples in training split for cross-validation.",
            }
        cv = KFold(
            n_splits=n_splits, shuffle=True, random_state=RANDOM_STATE
        )
        scoring = {
            "mae": "neg_mean_absolute_error",
            "rmse": "neg_root_mean_squared_error",
            "r2": "r2",
        }
        best_mae = float("inf")
        best_params = default_params
        best_rf_cv: dict[str, float] = {}
        for candidate in _RF_CANDIDATES:
            rf_pipe = build_feature_pipeline(
                RandomForestRegressor(
                    n_estimators=200,
                    max_depth=candidate["max_depth"],
                    min_samples_leaf=candidate["min_samples_leaf"],
                    random_state=RANDOM_STATE,
                    n_jobs=1,
                ),
                feature_columns=active_features,
            )
            scores = cross_validate(
                rf_pipe, x_train, y_train, cv=cv, scoring=scoring, n_jobs=1
            )
            mean_mae = float(-np.mean(scores["test_mae"]))
            if mean_mae < best_mae:
                best_mae = mean_mae
                best_params = dict(candidate)
                best_rf_cv = {
                    "mae_mean": mean_mae,
                    "mae_std": float(np.std(-scores["test_mae"])),
                    "rmse_mean": float(-np.mean(scores["test_rmse"])),
                    "r_squared_mean": float(np.mean(scores["test_r2"])),
                }

        dummy_scores = cross_validate(
            build_feature_pipeline(
                DummyRegressor(strategy="median"),
                feature_columns=active_features,
            ),
            x_train,
            y_train,
            cv=cv,
            scoring=scoring,
            n_jobs=1,
        )
        ridge_scores = cross_validate(
            build_feature_pipeline(
                Ridge(alpha=1.0),
                feature_columns=active_features,
                scale_numeric=True,
            ),
            x_train,
            y_train,
            cv=cv,
            scoring=scoring,
            n_jobs=1,
        )
        return best_params, {
            "method": "KFold",
            "n_splits": n_splits,
            "random_state": RANDOM_STATE,
            "random_forest": best_rf_cv,
            "dummy_median": {
                "mae_mean": float(-np.mean(dummy_scores["test_mae"])),
                "mae_std": float(np.std(-dummy_scores["test_mae"])),
                "rmse_mean": float(-np.mean(dummy_scores["test_rmse"])),
                "r_squared_mean": float(np.mean(dummy_scores["test_r2"])),
            },
            "ridge": {
                "mae_mean": float(-np.mean(ridge_scores["test_mae"])),
                "mae_std": float(np.std(-ridge_scores["test_mae"])),
                "rmse_mean": float(-np.mean(ridge_scores["test_rmse"])),
                "r_squared_mean": float(np.mean(ridge_scores["test_r2"])),
            },
        }

    @staticmethod
    def _evaluate_regression_baselines(
        x_train: pd.DataFrame,
        y_train: np.ndarray,
        x_test: pd.DataFrame,
        y_test: np.ndarray,
        active_features: Sequence[str],
    ) -> dict[str, dict[str, float]]:
        results: dict[str, dict[str, float]] = {}
        baselines = {
            "dummy_median": build_feature_pipeline(
                DummyRegressor(strategy="median"),
                feature_columns=active_features,
            ),
            "ridge": build_feature_pipeline(
                Ridge(alpha=1.0),
                feature_columns=active_features,
                scale_numeric=True,
            ),
        }
        for name, pipe in baselines.items():
            pipe.fit(x_train, y_train)
            preds = pipe.predict(x_test)
            results[name] = {
                "mae": float(mean_absolute_error(y_test, preds)),
                "rmse": float(mean_squared_error(y_test, preds) ** 0.5),
                "r_squared": float(r2_score(y_test, preds)),
            }
        return results

    def _fit_and_register(
        self,
        model_name: str,
        algorithm: str,
        task: str,
        grading_scale: str,
        salary_unit: str | None,
        records: Sequence[dict[str, Any]],
        pipeline: Pipeline,
        metrics: dict[str, Any],
        active_features: Sequence[str],
    ) -> dict[str, Any]:
        version = self._dataset_version(
            model_name, algorithm, records, salary_unit, active_features
        )
        existing = self._find_model(model_name, version)
        if existing is not None:
            self._load_pipeline(existing)
            return self._trained_result(existing)

        relative_path = Path(model_name) / f"{version}.joblib"
        artifact_path = self.artifact_dir / relative_path
        artifact_path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=".model-",
            suffix=".tmp",
            dir=artifact_path.parent,
        )
        os.close(descriptor)
        temporary_path = Path(temporary_name)
        try:
            joblib.dump(pipeline, temporary_path)
            digest = self._sha256_file(temporary_path)
            os.replace(temporary_path, artifact_path)
        finally:
            temporary_path.unlink(missing_ok=True)

        persisted_metrics = {
            **metrics,
            "artifact_sha256": digest,
            "pipeline_version": PIPELINE_VERSION,
            "model_version": version,
            "training_fingerprint": version,
        }
        try:
            with self.session_factory.begin() as session:
                model_version = ModelVersion(
                    model_name=model_name,
                    version=version,
                    algorithm=algorithm,
                    artifact_uri=relative_path.as_posix(),
                    metrics=persisted_metrics,
                    trained_at=datetime.now(timezone.utc),
                )
                session.add(model_version)
                session.flush()
                session.refresh(model_version)
                model_summary = self._model_summary(model_version)
        except IntegrityError:
            model_version = self._find_model(model_name, version)
            if model_version is None:
                raise
            self._load_pipeline(model_version)
            return self._trained_result(model_version)
        return {
            "status": "completed",
            "model": model_summary,
            "task": task,
            "grading_scale": grading_scale,
            "salary_unit": salary_unit,
        }

    def _cached_model_result(
        self,
        model_name: str,
        algorithm: str,
        records: Sequence[dict[str, Any]],
        salary_unit: str | None,
        active_features: Sequence[str],
    ) -> dict[str, Any] | None:
        version = self._dataset_version(
            model_name, algorithm, records, salary_unit, active_features
        )
        existing = self._find_model(model_name, version)
        if existing is None:
            return None
        self._load_pipeline(existing)
        return self._trained_result(existing)

    def _load_training_records(self) -> list[dict[str, Any]]:
        record = ImportedPlacementRecord
        data = record.normalized_data
        ranked = (
            select(
                record.student_number.label("student_number"),
                record.raw_data.label("raw_data"),
                record.normalized_data.label("normalized_data"),
                WorkflowExecution.column_mappings.label("column_mappings"),
                cast(data["cgpa"].as_string(), String).label("cgpa"),
                cast(data["internship_count"].as_string(), String).label(
                    "internship_count"
                ),
                data["skills"].label("skills"),
                cast(data["branch"].as_string(), String).label("branch"),
                cast(data["grading_scale"].as_string(), String).label(
                    "grading_scale"
                ),
                cast(data["placement_status"].as_string(), String).label(
                    "placement_status"
                ),
                cast(data["annual_salary"].as_string(), String).label(
                    "annual_salary"
                ),
                cast(data["annual_salary_unit"].as_string(), String).label(
                    "annual_salary_unit"
                ),
                func.row_number()
                .over(
                    partition_by=func.coalesce(
                        cast(record.student_id, String),
                        func.nullif(
                            func.lower(func.trim(record.student_number)), ""
                        ),
                        cast(record.id, String),
                    ),
                    order_by=(
                        UploadedFile.uploaded_at.desc(),
                        record.updated_at.desc(),
                        record.id.desc(),
                    ),
                )
                .label("student_rank"),
            )
            .join(UploadedFile, UploadedFile.id == record.uploaded_file_id)
            .outerjoin(
                WorkflowExecution,
                WorkflowExecution.uploaded_file_id == UploadedFile.id,
            )
            .where(record.classification == "valid")
        )
        ranked_records = ranked.subquery()
        statement = select(
            ranked_records.c.raw_data,
            ranked_records.c.normalized_data,
            ranked_records.c.column_mappings,
            ranked_records.c.cgpa,
            ranked_records.c.internship_count,
            ranked_records.c.skills,
            ranked_records.c.branch,
            ranked_records.c.grading_scale,
            ranked_records.c.placement_status,
            ranked_records.c.annual_salary,
            ranked_records.c.annual_salary_unit,
        ).where(ranked_records.c.student_rank == 1)
        with self.session_factory() as session:
            rows = session.execute(statement).mappings().all()
        records = []
        for row in rows:
            raw_cols = self._raw_column_map(row["raw_data"])
            raw_by_idx = self._raw_column_names_by_index(row["raw_data"])
            col_mappings = (
                row["column_mappings"]
                if isinstance(row["column_mappings"], Mapping)
                else {}
            )
            mapped_sources = sorted(
                {
                    raw_by_idx[col_mappings[field]]
                    for field in CORE_FEATURE_COLUMNS
                    if isinstance(col_mappings.get(field), int)
                    and col_mappings[field] in raw_by_idx
                }
            )
            norm_data = (
                row["normalized_data"]
                if isinstance(row["normalized_data"], Mapping)
                else {}
            )
            entry: dict[str, Any] = {
                "cgpa": self._number(row["cgpa"]),
                "internship_count": self._number(row["internship_count"]),
                "skills": self._skills(row["skills"]),
                "branch": self._text(row["branch"]),
                "grading_scale": self._text(row["grading_scale"]),
                "placement_status": self._text(row["placement_status"]),
                "annual_salary": self._number(row["annual_salary"]),
                "annual_salary_unit": self._text(row["annual_salary_unit"]),
                "_mapped_source_columns": mapped_sources,
            }
            for col in self.extra_features:
                raw_val = raw_cols.get(col)
                if raw_val is None:
                    raw_val = norm_data.get(col)
                if col in EXTRA_NUMERIC_FEATURES:
                    entry[col] = self._number(raw_val)
                else:
                    entry[col] = self._text(raw_val)
            records.append(entry)
        return sorted(records, key=self._record_fingerprint)

    @staticmethod
    def _raw_column_names_by_index(raw_data: Any) -> dict[int, str]:
        if not isinstance(raw_data, Mapping):
            return {}
        columns = raw_data.get("columns")
        if not isinstance(columns, list):
            return {}
        return {
            col["column_index"]: col["column_name"].strip().casefold()
            for col in columns
            if isinstance(col, Mapping)
            and isinstance(col.get("column_index"), int)
            and isinstance(col.get("column_name"), str)
        }

    @staticmethod
    def _raw_column_map(raw_data: Any) -> dict[str, Any]:
        if not isinstance(raw_data, Mapping):
            return {}
        columns = raw_data.get("columns")
        if isinstance(columns, list):
            mapped: dict[str, Any] = {}
            for col in columns:
                if isinstance(col, Mapping) and isinstance(
                    col.get("column_name"), str
                ):
                    key = col["column_name"].strip().casefold()
                    mapped[key] = col.get("value")
            return mapped
        return {
            str(k).strip().casefold(): v for k, v in raw_data.items()
        }

    def _active_features(
        self, records: Sequence[Mapping[str, Any]]
    ) -> tuple[str, ...]:
        mapped_sources = {
            source
            for record in records
            for source in record.get("_mapped_source_columns", ())
        }
        active = list(CORE_FEATURE_COLUMNS)
        for col in self.extra_features:
            if col in mapped_sources:
                continue
            observed = [record for record in records if record.get(col) is not None]
            if not observed:
                continue
            if col in EXTRA_NUMERIC_FEATURES:
                if all(
                    record.get("cgpa") is not None
                    and abs(float(record[col]) - float(record["cgpa"])) < 1e-9
                    for record in observed
                ):
                    continue
            else:
                if all(
                    record.get("branch") is not None
                    and str(record[col]).strip().casefold()
                    == str(record["branch"]).strip().casefold()
                    for record in observed
                ):
                    continue
            active.append(col)
        return tuple(active)

    @staticmethod
    def _pipeline_feature_columns(
        pipeline: Pipeline, version: ModelVersion
    ) -> tuple[str, ...]:
        features_step = pipeline.named_steps.get("features")
        names = getattr(features_step, "feature_names_in_", None)
        if names is not None:
            return tuple(str(name) for name in names)
        saved = (version.metrics or {}).get("features")
        if isinstance(saved, list) and saved:
            return tuple(str(name) for name in saved)
        return CORE_FEATURE_COLUMNS

    @staticmethod
    def _feature_frame(
        features: Mapping[str, Any],
        feature_columns: Sequence[str] = CORE_FEATURE_COLUMNS,
    ) -> pd.DataFrame:
        row: dict[str, Any] = {}
        for field in feature_columns:
            val = features.get(field)
            if field == "skills":
                row[field] = PlacementModelService._skills(val)
            elif field in ("cgpa", "internship_count", *EXTRA_NUMERIC_FEATURES):
                row[field] = PlacementModelService._number(val)
            else:
                row[field] = PlacementModelService._text(val)
        return pd.DataFrame([row], columns=list(feature_columns))

    @staticmethod
    def _feature_frame_from_records(
        records: Sequence[dict[str, Any]],
        feature_columns: Sequence[str] = CORE_FEATURE_COLUMNS,
    ) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {field: record.get(field) for field in feature_columns}
                for record in records
            ],
            columns=list(feature_columns),
        )

    @staticmethod
    def _missing_features(
        records: Sequence[dict[str, Any]],
        feature_columns: Sequence[str] = CORE_FEATURE_COLUMNS,
    ) -> list[str]:
        if not records:
            return list(feature_columns)
        missing = []
        for field in feature_columns:
            if any(record.get(field) is not None for record in records):
                continue
            missing.append(field)
        return sorted(missing)

    def _dataset_version(
        self,
        model_name: str,
        algorithm: str,
        records: Sequence[dict[str, Any]],
        salary_unit: str | None,
        active_features: Sequence[str] = CORE_FEATURE_COLUMNS,
    ) -> str:
        rows = [
            {
                "features": {
                    field: record.get(field) for field in active_features
                },
                "target": (
                    record["placement_status"]
                    if "classifier" in model_name
                    else record["annual_salary"]
                ),
            }
            for record in records
        ]
        payload = json.dumps(
            {
                "pipeline_version": PIPELINE_VERSION,
                "algorithm": algorithm,
                "model_name": model_name,
                "salary_unit": salary_unit,
                "features": list(active_features),
                "rows": rows,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:20]

    @staticmethod
    def _record_fingerprint(record: Mapping[str, Any]) -> str:
        clean = {
            key: value
            for key, value in record.items()
            if not key.startswith("_")
        }
        return json.dumps(
            clean,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        )

    @staticmethod
    def _permutation_importance(
        pipeline: Pipeline,
        x_test: pd.DataFrame,
        y_test: np.ndarray,
        scoring: Any,
        feature_columns: Sequence[str] = CORE_FEATURE_COLUMNS,
    ) -> list[dict[str, float | str]]:
        result = permutation_importance(
            pipeline,
            x_test,
            y_test,
            scoring=scoring,
            n_repeats=PERMUTATION_REPEATS,
            random_state=RANDOM_STATE,
            n_jobs=1,
        )
        return [
            {
                "feature": feature,
                "importance_mean": float(mean),
                "importance_std": float(deviation),
            }
            for feature, mean, deviation in sorted(
                zip(
                    feature_columns,
                    result.importances_mean,
                    result.importances_std,
                ),
                key=lambda item: (-item[1], item[0]),
            )
        ]

    def _latest_model(self, model_name: str) -> ModelVersion:
        with self.session_factory() as session:
            version = session.scalar(
                select(ModelVersion)
                .where(
                    ModelVersion.model_name == model_name,
                    ModelVersion.metrics["pipeline_version"].as_string() == PIPELINE_VERSION,
                )
                .order_by(
                    ModelVersion.created_at.desc(),
                    ModelVersion.version.desc(),
                )
                .limit(1)
            )
            if version is None:
                raise ModelUnavailableError(
                    f"No trained model is available for {model_name}"
                )
            session.expunge(version)
        return version

    def _find_model(
        self, model_name: str, version: str
    ) -> ModelVersion | None:
        with self.session_factory() as session:
            model = session.scalar(
                select(ModelVersion).where(
                    ModelVersion.model_name == model_name,
                    ModelVersion.version == version,
                )
            )
            if model is not None:
                session.expunge(model)
            return model

    def _load_pipeline(self, version: ModelVersion) -> Pipeline:
        if not version.artifact_uri:
            raise ModelArtifactError("The model version has no artifact URI")
        root = self.artifact_dir.resolve()
        path = (root / version.artifact_uri).resolve()
        if not path.is_relative_to(root):
            raise ModelArtifactError("The model artifact path is invalid")
        if not path.is_file():
            raise ModelArtifactError("The persisted model artifact is missing")
        expected_digest = (version.metrics or {}).get("artifact_sha256")
        if not expected_digest or self._sha256_file(path) != expected_digest:
            raise ModelArtifactError("The model artifact checksum does not match")
        pipeline = joblib.load(path)
        if not isinstance(pipeline, Pipeline):
            raise ModelArtifactError("The model artifact has an invalid format")
        return pipeline

    def _trained_result(self, version: ModelVersion) -> dict[str, Any]:
        metrics = version.metrics or {}
        return {
            "status": "completed",
            "model": self._model_summary(version),
            "task": metrics.get("task"),
            "grading_scale": metrics.get("grading_scale"),
            "salary_unit": metrics.get("salary_unit"),
        }

    @staticmethod
    def _model_summary(version: ModelVersion) -> dict[str, Any]:
        return {
            "id": str(version.id),
            "model_name": version.model_name,
            "version": version.version,
            "algorithm": version.algorithm,
            "metrics": version.metrics or {},
            "trained_at": (
                version.trained_at.isoformat()
                if version.trained_at is not None
                else None
            ),
        }

    @staticmethod
    def _skipped_training_result(
        record_count: int,
        missing_attributes: list[str],
        reason: str,
    ) -> dict[str, Any]:
        return {
            "status": "insufficient_training_data",
            "training_record_count": record_count,
            "missing_attributes": missing_attributes,
            "reason": reason,
            "classifier_models": [],
            "salary_models": [],
        }

    @staticmethod
    def _classifier_name(grading_scale: str) -> str:
        return f"placement_classifier__{PlacementModelService._slug(grading_scale)}"

    @staticmethod
    def _regressor_name(grading_scale: str, salary_unit: str) -> str:
        return (
            f"salary_regressor__{PlacementModelService._slug(grading_scale)}"
            f"__{PlacementModelService._slug(salary_unit)}"
        )

    @staticmethod
    def _slug(value: str) -> str:
        return re.sub(r"[^a-z0-9]+", "_", value.casefold()).strip("_")[:40]

    @staticmethod
    def _number(value: Any) -> float | None:
        if value is None or isinstance(value, bool):
            return None
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return number if math.isfinite(number) else None

    @staticmethod
    def _text(value: Any) -> str | None:
        if not isinstance(value, str):
            return None
        stripped = value.strip()
        return stripped or None

    @staticmethod
    def _skills(value: Any) -> list[str] | None:
        if value is None:
            return None
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return None
            if stripped.casefold() in _NO_SKILLS_MARKERS:
                return []
            values = re.split(r"[,;|\n\r]+", stripped)
        elif isinstance(value, (list, tuple, set)):
            values = list(value)
            if not values:
                return []
        else:
            return None
        cleaned = sorted(
            {
                skill.strip()
                for skill in values
                if isinstance(skill, str) and any(character.isalpha() for character in skill)
            }
        )
        return cleaned or None

    @staticmethod
    def _sha256_file(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as artifact:
            for chunk in iter(lambda: artifact.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
