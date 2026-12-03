"""
Smart Energy Manager - AI Dataset Features

Defines required identifiers, core energy columns, optional sensor columns,
and time features extracted from real database records or CSV inputs.
"""

REQUIRED_COLUMNS = [
    "bucket_start",
    "room_id",
]

CORE_ENERGY_COLUMNS = [
    "voltage_volts",
    "current_amps",
    "active_power_watts",
    "energy_kwh",
]

OPTIONAL_SENSOR_COLUMNS = [
    "temperature",
    "humidity",
    "ambient_light",
    "motion_count",
    "no_motion_seconds",
]

TIME_FEATURE_COLUMNS = [
    "hour_of_day",
    "is_weekend",
]

NUMERIC_FEATURE_COLUMNS = (
    CORE_ENERGY_COLUMNS
    + OPTIONAL_SENSOR_COLUMNS
    + TIME_FEATURE_COLUMNS
)

FEATURE_COLUMNS = CORE_ENERGY_COLUMNS + OPTIONAL_SENSOR_COLUMNS

ALL_DATASET_COLUMNS = REQUIRED_COLUMNS + NUMERIC_FEATURE_COLUMNS
