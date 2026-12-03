import pandas as pd

from ai_engine.dataset.features import (
    NUMERIC_FEATURE_COLUMNS,
    REQUIRED_COLUMNS,
)


def validate_dataset(df: pd.DataFrame, *, allow_empty: bool = False) -> pd.DataFrame:
    """
    Validate dataset structure, required identifiers, timestamps, and numeric fields.
    Optional sensor columns may contain NaN when hardware sensors are absent.
    """
    if not isinstance(df, pd.DataFrame):
        raise ValueError("Dataset must be a pandas DataFrame.")

    missing = [col for col in REQUIRED_COLUMNS if col not in df.columns]
    if missing:
        raise ValueError(f"Missing required columns: {missing}")

    if df.empty:
        if allow_empty:
            return df
        raise ValueError("Dataset is empty.")

    if df[REQUIRED_COLUMNS].isnull().any().any():
        raise ValueError("Dataset contains null values in required columns.")

    # Validate timestamps
    try:
        parsed_ts = pd.to_datetime(df["bucket_start"], errors="raise")
    except Exception as exc:
        raise ValueError(f"Invalid timestamp values in 'bucket_start': {exc}") from exc

    if parsed_ts.isnull().any():
        raise ValueError("Dataset contains null timestamps in 'bucket_start'.")

    # Validate room_id is numeric
    try:
        room_ids = pd.to_numeric(df["room_id"], errors="raise")
    except Exception as exc:
        raise ValueError(f"Invalid 'room_id' values: {exc}") from exc

    if room_ids.isnull().any():
        raise ValueError("Dataset contains null 'room_id' values.")

    # Validate numeric feature columns when present (NaN is allowed for missing readings/sensors)
    for col in NUMERIC_FEATURE_COLUMNS:
        if col not in df.columns:
            continue
        series = df[col]
        non_null = series.dropna()
        if non_null.empty:
            continue
        try:
            pd.to_numeric(non_null, errors="raise")
        except Exception as exc:
            raise ValueError(f"Column '{col}' contains non-numeric values: {exc}") from exc

    return df
