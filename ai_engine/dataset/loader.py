from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional
import pandas as pd

from ai_engine.dataset.db_extractor import extract_room_dataset
from ai_engine.dataset.features import ALL_DATASET_COLUMNS, NUMERIC_FEATURE_COLUMNS
from ai_engine.dataset.validation import validate_dataset

def load_csv_dataset(file_path: str) -> pd.DataFrame:
    """
    Load and validate a dataset from a CSV file.
    """
    path = Path(file_path)
    if not path.is_file():
        raise FileNotFoundError(f"Dataset file not found: {file_path}")

    try:
        df = pd.read_csv(path)
    except pd.errors.EmptyDataError as exc:
        raise ValueError(f"Dataset CSV is empty: {file_path}") from exc
    except Exception as exc:
        raise ValueError(f"Failed to read CSV dataset '{file_path}': {exc}") from exc

    validate_dataset(df, allow_empty=False)
    ordered_cols = [col for col in ALL_DATASET_COLUMNS if col in df.columns]
    extra_cols = [col for col in df.columns if col not in ordered_cols]
    return df[ordered_cols + extra_cols]

def load_dataset(file_path: str) -> pd.DataFrame:
    """Backward-compatible alias for load_csv_dataset."""
    return load_csv_dataset(file_path)

def load_db_dataset(
    room_id: Optional[int] = None,
    start_time: Optional[datetime] = None,
    end_time: Optional[datetime] = None,
    bucket_minutes: int = 5,
    allow_empty: bool = True,
) -> pd.DataFrame:
    """
    Extract and validate a time-bucketed dataset directly from the database.
    """
    df = extract_room_dataset(
        room_id=room_id,
        start_time=start_time,
        end_time=end_time,
        bucket_minutes=bucket_minutes,
    )
    return validate_dataset(df, allow_empty=allow_empty)


def get_dataset_summary(df: pd.DataFrame) -> Dict[str, Any]:
    """
    Return a structured summary of dataset shape, rooms, and non-null coverage.
    """
    if df.empty:
        return {
            "rows": 0,
            "columns": list(df.columns),
            "rooms_count": 0,
            "missing_counts": {col: 0 for col in df.columns},
        }

    numeric_cols = [col for col in NUMERIC_FEATURE_COLUMNS if col in df.columns]
    return {
        "rows": int(len(df)),
        "columns": list(df.columns),
        "rooms_count": int(df["room_id"].nunique()) if "room_id" in df.columns else 0,
        "missing_counts": {col: int(df[col].isnull().sum()) for col in df.columns},
        "numeric_stats": df[numeric_cols].describe().to_dict() if numeric_cols else {},
    }


def show_dataset_summary(df: pd.DataFrame) -> None:
    summary = get_dataset_summary(df)
    print("\nDataset Shape:", (summary["rows"], len(summary["columns"])))
    print("Rooms Count:", summary["rooms_count"])
    print("Missing Values:", summary["missing_counts"])
    numeric_cols = [col for col in NUMERIC_FEATURE_COLUMNS if col in df.columns]
    if not df.empty and numeric_cols:
        print("\nFeature Statistics:")
        print(df[numeric_cols].describe())
