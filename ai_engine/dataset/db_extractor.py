from collections import defaultdict
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple
import math
import pandas as pd
from django.utils import timezone

from ai_engine.dataset.features import ALL_DATASET_COLUMNS
from apps.energy.models import EnergyReading
from apps.sensors.models import SensorTypeChoices
from apps.telemetry.models import DeviceHeartbeat, TelemetryReading


def _ensure_aware(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if timezone.is_naive(dt):
        return timezone.make_aware(dt, timezone.get_current_timezone())
    return dt


def _floor_bucket(ts: datetime, bucket_minutes: int) -> datetime:
    local_ts = timezone.localtime(ts)
    floored_minute = (local_ts.minute // bucket_minutes) * bucket_minutes
    return local_ts.replace(minute=floored_minute, second=0, microsecond=0)


def _mean_or_nan(values: List[float]) -> float:
    if not values:
        return math.nan
    return sum(values) / len(values)


def extract_room_dataset(
    room_id: Optional[int] = None,
    start_time: Optional[datetime] = None,
    end_time: Optional[datetime] = None,
    bucket_minutes: int = 5,
) -> pd.DataFrame:
    """
    Extract real energy, heartbeat, and sensor telemetry records via Django ORM
    and aggregate them into configurable time buckets per room.

    Missing sensors or missing readings remain NaN; never fabricates data.
    """
    if not isinstance(bucket_minutes, int) or bucket_minutes < 1:
        raise ValueError("'bucket_minutes' must be a positive integer.")

    start_dt = _ensure_aware(start_time)
    end_dt = _ensure_aware(end_time)
    if start_dt and end_dt and start_dt > end_dt:
        raise ValueError("'start_time' must not be after 'end_time'.")

    energy_qs = EnergyReading.objects.filter(room_id__isnull=False)
    telemetry_qs = TelemetryReading.objects.filter(
        sensor__room_id__isnull=False,
        sensor__sensor_type__in=[
            SensorTypeChoices.TEMPERATURE,
            SensorTypeChoices.HUMIDITY,
            SensorTypeChoices.AMBIENT_LIGHT,
            SensorTypeChoices.PIR_MOTION,
        ],
    ).select_related("sensor")
    heartbeat_qs = DeviceHeartbeat.objects.filter(device__room_id__isnull=False).select_related("device")

    if room_id is not None:
        energy_qs = energy_qs.filter(room_id=room_id)
        telemetry_qs = telemetry_qs.filter(sensor__room_id=room_id)
        heartbeat_qs = heartbeat_qs.filter(device__room_id=room_id)

    if start_dt is not None:
        energy_qs = energy_qs.filter(timestamp__gte=start_dt)
        telemetry_qs = telemetry_qs.filter(timestamp__gte=start_dt)
        heartbeat_qs = heartbeat_qs.filter(timestamp__gte=start_dt)

    if end_dt is not None:
        energy_qs = energy_qs.filter(timestamp__lte=end_dt)
        telemetry_qs = telemetry_qs.filter(timestamp__lte=end_dt)
        heartbeat_qs = heartbeat_qs.filter(timestamp__lte=end_dt)

    buckets: Dict[Tuple[int, datetime], Dict[str, List[float]]] = defaultdict(
        lambda: {
            "e_voltage": [],
            "e_current": [],
            "e_power": [],
            "e_kwh": [],
            "hb_voltage": [],
            "hb_current": [],
            "hb_power": [],
            "temperature": [],
            "humidity": [],
            "ambient_light": [],
            "pir_values": [],
        }
    )

    for row in energy_qs.values("room_id", "timestamp", "voltage_volts", "current_amps", "active_power_watts", "energy_kwh"):
        b_start = _floor_bucket(row["timestamp"], bucket_minutes)
        entry = buckets[(row["room_id"], b_start)]
        entry["e_voltage"].append(float(row["voltage_volts"]))
        entry["e_current"].append(float(row["current_amps"]))
        entry["e_power"].append(float(row["active_power_watts"]))
        entry["e_kwh"].append(float(row["energy_kwh"]))

    for row in heartbeat_qs.values("device__room_id", "timestamp", "voltage", "current", "power_watts"):
        b_start = _floor_bucket(row["timestamp"], bucket_minutes)
        entry = buckets[(row["device__room_id"], b_start)]
        entry["hb_voltage"].append(float(row["voltage"]))
        entry["hb_current"].append(float(row["current"]))
        entry["hb_power"].append(float(row["power_watts"]))

    pir_motion_events: Dict[int, List[datetime]] = defaultdict(list)
    for row in telemetry_qs.values("sensor__room_id", "sensor__sensor_type", "value", "timestamp"):
        rid = row["sensor__room_id"]
        stype = row["sensor__sensor_type"]
        b_start = _floor_bucket(row["timestamp"], bucket_minutes)
        entry = buckets[(rid, b_start)]
        val = float(row["value"])
        if stype == SensorTypeChoices.TEMPERATURE:
            entry["temperature"].append(val)
        elif stype == SensorTypeChoices.HUMIDITY:
            entry["humidity"].append(val)
        elif stype == SensorTypeChoices.AMBIENT_LIGHT:
            entry["ambient_light"].append(val)
        elif stype == SensorTypeChoices.PIR_MOTION:
            entry["pir_values"].append(val)
            if val > 0:
                pir_motion_events[rid].append(timezone.localtime(row["timestamp"]))

    if not buckets:
        return pd.DataFrame(columns=ALL_DATASET_COLUMNS)

    for rid in pir_motion_events:
        pir_motion_events[rid].sort()

    records = []
    bucket_delta = timedelta(minutes=bucket_minutes)
    for (rid, b_start), data in sorted(buckets.items(), key=lambda item: (item[0][0], item[0][1])):
        voltage = _mean_or_nan(data["e_voltage"]) if data["e_voltage"] else _mean_or_nan(data["hb_voltage"])
        current = _mean_or_nan(data["e_current"]) if data["e_current"] else _mean_or_nan(data["hb_current"])
        power = _mean_or_nan(data["e_power"]) if data["e_power"] else _mean_or_nan(data["hb_power"])
        energy_kwh = sum(data["e_kwh"]) if data["e_kwh"] else math.nan

        if data["pir_values"]:
            motion_count: float = float(sum(1 for v in data["pir_values"] if v > 0))
            b_end = b_start + bucket_delta
            motion_times = [t for t in pir_motion_events.get(rid, []) if t <= b_end]
            no_motion_seconds = (b_end - motion_times[-1]).total_seconds() if motion_times else math.nan
        else:
            motion_count = math.nan
            no_motion_seconds = math.nan

        records.append({
            "bucket_start": b_start,
            "room_id": rid,
            "voltage_volts": voltage,
            "current_amps": current,
            "active_power_watts": power,
            "energy_kwh": energy_kwh,
            "temperature": _mean_or_nan(data["temperature"]),
            "humidity": _mean_or_nan(data["humidity"]),
            "ambient_light": _mean_or_nan(data["ambient_light"]),
            "motion_count": motion_count,
            "no_motion_seconds": no_motion_seconds,
            "hour_of_day": int(b_start.hour),
            "is_weekend": int(b_start.weekday() >= 5),
        })

    return pd.DataFrame(records, columns=ALL_DATASET_COLUMNS)
