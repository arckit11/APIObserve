"""Feature engineering pipeline.

Turns raw per-minute metric snapshots into the feature matrix used across
all XGBoost / Random Forest / Isolation Forest models.
"""

from app.features.pipeline import (
    FAILURE_FEATURE_COLUMNS,
    FEATURE_COLUMNS,
    OPTIONAL_COLUMNS,
    RESOURCE_COLUMNS,
    SNAPSHOT_FEATURE_COLUMNS,
    SPEC,
    build_feature_frame,
    build_snapshot_feature_frame,
    engineer_row,
    engineer_snapshot_row,
    impute_with_train_means,
    required_columns,
    to_model_input,
    utc_datetime64,
)

__all__ = [
    "FAILURE_FEATURE_COLUMNS",
    "FEATURE_COLUMNS",
    "OPTIONAL_COLUMNS",
    "RESOURCE_COLUMNS",
    "SNAPSHOT_FEATURE_COLUMNS",
    "SPEC",
    "build_feature_frame",
    "build_snapshot_feature_frame",
    "engineer_row",
    "engineer_snapshot_row",
    "impute_with_train_means",
    "required_columns",
    "to_model_input",
    "utc_datetime64",
]
