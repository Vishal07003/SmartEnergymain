from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from django.conf import settings
from django.utils import timezone

from apps.devices.models import Device
from apps.energy.models import EnergyReading
from apps.rooms.models import Room
from apps.sensors.models import Sensor, SensorTypeChoices
from apps.telemetry.models import DeviceHeartbeat, TelemetryReading

DEFAULT_THRESHOLDS = {
    "stale_seconds": 300,
    "temperature_min_c": 10.0,
    "temperature_max_c": 36.0,
    "humidity_min_pct": 20.0,
    "humidity_max_pct": 80.0,
    "ambient_light_min_lux": 0.0,
    "ambient_light_max_lux": 10000.0,
    "voltage_min_v": 200.0,
    "voltage_max_v": 250.0,
    "current_max_a": 20.0,
}

EXPECTED_ENV_SENSOR_TYPES = [
    SensorTypeChoices.PIR_MOTION,
    SensorTypeChoices.TEMPERATURE,
    SensorTypeChoices.HUMIDITY,
    SensorTypeChoices.AMBIENT_LIGHT,
]

def _get_thresholds(stale_seconds_override: Optional[int] = None) -> Dict[str, float]:
    thresholds = dict(DEFAULT_THRESHOLDS)
    setting_map = {
        "temperature_min_c": ("TELEMETRY_TEMPERATURE_MIN_C", "TEMPERATURE_LOW_THRESHOLD_CELSIUS"),
        "temperature_max_c": ("TELEMETRY_TEMPERATURE_MAX_C", "TEMPERATURE_HIGH_THRESHOLD_CELSIUS"),
        "humidity_min_pct": ("TELEMETRY_HUMIDITY_MIN_PCT",),
        "humidity_max_pct": ("TELEMETRY_HUMIDITY_MAX_PCT",),
        "ambient_light_min_lux": ("TELEMETRY_AMBIENT_LIGHT_MIN_LUX",),
        "ambient_light_max_lux": ("TELEMETRY_AMBIENT_LIGHT_MAX_LUX",),
        "voltage_min_v": ("TELEMETRY_VOLTAGE_MIN_V",),
        "voltage_max_v": ("TELEMETRY_VOLTAGE_MAX_V",),
        "current_max_a": ("TELEMETRY_CURRENT_MAX_A",),
    }
    for key, attr_names in setting_map.items():
        for attr in attr_names:
            val = getattr(settings, attr, None)
            if val is not None:
                try:
                    thresholds[key] = float(val)
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"Invalid threshold setting '{attr}': {val}") from exc
                break

    stale_val = (
        stale_seconds_override
        if stale_seconds_override is not None
        else getattr(settings, "TELEMETRY_STALE_SECONDS", getattr(settings, "HEARTBEAT_TIMEOUT_SECONDS", DEFAULT_THRESHOLDS["stale_seconds"]))
    )
    try:
        thresholds["stale_seconds"] = float(stale_val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid stale_seconds threshold: {stale_val}") from exc

    if thresholds["stale_seconds"] < 10 or thresholds["stale_seconds"] > 86400:
        raise ValueError("'stale_seconds' must be between 10 and 86400.")
    if thresholds["temperature_min_c"] >= thresholds["temperature_max_c"]:
        raise ValueError("'temperature_min_c' must be less than 'temperature_max_c'.")
    if thresholds["humidity_min_pct"] >= thresholds["humidity_max_pct"]:
        raise ValueError("'humidity_min_pct' must be less than 'humidity_max_pct'.")
    if thresholds["ambient_light_min_lux"] >= thresholds["ambient_light_max_lux"]:
        raise ValueError("'ambient_light_min_lux' must be less than 'ambient_light_max_lux'.")
    if thresholds["voltage_min_v"] >= thresholds["voltage_max_v"]:
        raise ValueError("'voltage_min_v' must be less than 'voltage_max_v'.")
    if thresholds["current_max_a"] <= 0:
        raise ValueError("'current_max_a' must be positive.")
    return thresholds
    
def _evaluate_sensor_value(sensor_type: str, value: float, thresholds: Dict[str, float]) -> Tuple[bool, Optional[str]]:
    if sensor_type == SensorTypeChoices.TEMPERATURE:
        if value > thresholds["temperature_max_c"]:
            return True, f"Temperature {value:.1f}°C exceeds {thresholds['temperature_max_c']:.1f}°C threshold."
        if value < thresholds["temperature_min_c"]:
            return True, f"Temperature {value:.1f}°C is below {thresholds['temperature_min_c']:.1f}°C threshold."
    elif sensor_type == SensorTypeChoices.HUMIDITY:
        if value > thresholds["humidity_max_pct"]:
            return True, f"Humidity {value:.1f}% exceeds {thresholds['humidity_max_pct']:.1f}% threshold."
        if value < thresholds["humidity_min_pct"]:
            return True, f"Humidity {value:.1f}% is below {thresholds['humidity_min_pct']:.1f}% threshold."
    elif sensor_type == SensorTypeChoices.AMBIENT_LIGHT:
        if value < thresholds["ambient_light_min_lux"] or value > thresholds["ambient_light_max_lux"]:
            return True, (
                f"Ambient light {value:.1f} lux is outside expected range "
                f"[{thresholds['ambient_light_min_lux']:.0f}, {thresholds['ambient_light_max_lux']:.0f}]."
            )
    return False, None


def compute_telemetry_intelligence(
    room_id: Optional[int] = None,
    stale_seconds: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Deterministic, rule-based telemetry intelligence over real Sensor,
    TelemetryReading, DeviceHeartbeat, and EnergyReading records.
    Never fabricates sensor values or claims to be trained ML.
    """
    if stale_seconds is not None and (not isinstance(stale_seconds, int) or stale_seconds < 10 or stale_seconds > 86400):
        raise ValueError("'stale_seconds' must be an integer between 10 and 86400.")

    thresholds = _get_thresholds(stale_seconds)
    stale_limit = thresholds["stale_seconds"]
    now = timezone.now()

    rooms_qs = Room.objects.filter(is_active=True).order_by("room_number")
    if room_id is not None:
        rooms_qs = rooms_qs.filter(id=room_id)
    rooms = list(rooms_qs)

    room_reports: List[Dict[str, Any]] = []
    insights: List[Dict[str, Any]] = []

    total_sensors = 0
    active_sensors = 0
    healthy_sensors = 0
    stale_sensors = 0
    abnormal_sensors = 0
    no_data_sensors = 0
    offline_devices = 0

    for room in rooms:
        sensors = list(Sensor.objects.filter(room=room).select_related("device").order_by("sensor_type", "id"))
        devices = list(Device.objects.filter(room=room).order_by("hardware_id"))

        present_types = {s.sensor_type for s in sensors if s.is_active}
        missing_sensor_types = [stype for stype in EXPECTED_ENV_SENSOR_TYPES if stype not in present_types]

        sensor_items: List[Dict[str, Any]] = []
        for sensor in sensors:
            total_sensors += 1
            if sensor.is_active:
                active_sensors += 1

            latest = TelemetryReading.objects.filter(sensor=sensor).order_by("-timestamp", "-id").first()
            if not sensor.is_active:
                s_status = "INACTIVE"
                age_sec = round((now - latest.timestamp).total_seconds(), 1) if latest else None
                reason = "Sensor is marked inactive."
            elif latest is None:
                s_status = "NO_DATA"
                no_data_sensors += 1
                age_sec = None
                reason = "No telemetry readings recorded for this sensor yet."
                insights.append({
                    "room_number": room.room_number,
                    "target": f"{sensor.sensor_type} (Sensor #{sensor.id})",
                    "severity": "WARNING",
                    "reason": reason,
                })
            else:
                age_sec = round(max(0.0, (now - latest.timestamp).total_seconds()), 1)
                is_stale = age_sec > stale_limit
                is_abnormal, abnormal_reason = _evaluate_sensor_value(sensor.sensor_type, float(latest.value), thresholds)
                if is_abnormal:
                    s_status = "ABNORMAL"
                    abnormal_sensors += 1
                    reason = abnormal_reason or "Measured value outside configured range."
                    insights.append({
                        "room_number": room.room_number,
                        "target": f"{sensor.sensor_type} (Sensor #{sensor.id})",
                        "severity": "HIGH",
                        "reason": reason,
                    })
                elif is_stale:
                    s_status = "STALE"
                    stale_sensors += 1
                    reason = f"Latest reading is {int(age_sec)}s old (stale threshold: {int(stale_limit)}s)."
                    insights.append({
                        "room_number": room.room_number,
                        "target": f"{sensor.sensor_type} (Sensor #{sensor.id})",
                        "severity": "WARNING",
                        "reason": reason,
                    })
                else:
                    s_status = "HEALTHY"
                    healthy_sensors += 1
                    reason = None

            sensor_items.append({
                "sensor_id": sensor.id,
                "sensor_type": sensor.sensor_type,
                "sensor_model": sensor.sensor_model,
                "unit": sensor.unit_of_measurement,
                "is_active": sensor.is_active,
                "latest_value": float(latest.value) if latest else None,
                "timestamp": latest.timestamp.isoformat() if latest else None,
                "age_seconds": age_sec,
                "status": s_status,
                "attention_reason": reason,
            })

        # Device heartbeat & electrical (voltage/current) analysis
        latest_hb: Optional[DeviceHeartbeat] = None
        for dev in devices:
            hb = DeviceHeartbeat.objects.filter(device=dev).order_by("-timestamp", "-id").first()
            if hb is None or (now - hb.timestamp).total_seconds() > stale_limit:
                offline_devices += 1
                hb_age = int((now - hb.timestamp).total_seconds()) if hb else None
                insights.append({
                    "room_number": room.room_number,
                    "target": dev.hardware_id,
                    "severity": "HIGH",
                    "reason": (
                        f"Device {dev.hardware_id} has never sent a heartbeat."
                        if hb_age is None
                        else f"Device {dev.hardware_id} heartbeat is stale ({hb_age}s old > {int(stale_limit)}s)."
                    ),
                })
            if hb is not None and (latest_hb is None or hb.timestamp > latest_hb.timestamp):
                latest_hb = hb

        latest_energy = EnergyReading.objects.filter(room=room).order_by("-timestamp", "-id").first()
        elec_source = "NONE"
        voltage_v: Optional[float] = None
        current_a: Optional[float] = None
        elec_ts: Optional[datetime] = None

        if latest_energy and (latest_hb is None or latest_energy.timestamp >= latest_hb.timestamp):
            elec_source = "ENERGY_READING"
            voltage_v = float(latest_energy.voltage_volts)
            current_a = float(latest_energy.current_amps)
            elec_ts = latest_energy.timestamp
        elif latest_hb:
            elec_source = "DEVICE_HEARTBEAT"
            voltage_v = float(latest_hb.voltage)
            current_a = float(latest_hb.current)
            elec_ts = latest_hb.timestamp

        elec_age = round(max(0.0, (now - elec_ts).total_seconds()), 1) if elec_ts else None
        elec_stale = bool(elec_age is not None and elec_age > stale_limit)

        if voltage_v is None:
            voltage_status = "NO_DATA"
        elif voltage_v < thresholds["voltage_min_v"]:
            voltage_status = "LOW"
            insights.append({
                "room_number": room.room_number,
                "target": "Voltage",
                "severity": "HIGH",
                "reason": f"Measured voltage {voltage_v:.1f}V is below {thresholds['voltage_min_v']:.1f}V.",
            })
        elif voltage_v > thresholds["voltage_max_v"]:
            voltage_status = "HIGH"
            insights.append({
                "room_number": room.room_number,
                "target": "Voltage",
                "severity": "HIGH",
                "reason": f"Measured voltage {voltage_v:.1f}V exceeds {thresholds['voltage_max_v']:.1f}V.",
            })
        else:
            voltage_status = "NORMAL"

        if current_a is None:
            current_status = "NO_DATA"
        elif current_a > thresholds["current_max_a"]:
            current_status = "HIGH"
            insights.append({
                "room_number": room.room_number,
                "target": "Current",
                "severity": "HIGH",
                "reason": f"Measured current {current_a:.2f}A exceeds {thresholds['current_max_a']:.1f}A.",
            })
        else:
            current_status = "NORMAL"

        if missing_sensor_types:
            insights.append({
                "room_number": room.room_number,
                "target": "Sensor Coverage",
                "severity": "INFO",
                "reason": f"Missing configured sensors: {', '.join(missing_sensor_types)}.",
            })

        room_reports.append({
            "room_id": room.id,
            "room_number": room.room_number,
            "room_name": room.name,
            "occupancy_state": room.occupancy_state,
            "sensors": sensor_items,
            "missing_sensor_types": missing_sensor_types,
            "electrical": {
                "source": elec_source,
                "voltage_volts": voltage_v,
                "current_amps": current_a,
                "timestamp": elec_ts.isoformat() if elec_ts else None,
                "age_seconds": elec_age,
                "is_stale": elec_stale,
                "voltage_status": voltage_status,
                "current_status": current_status,
            },
        })

    availability_pct = round((healthy_sensors / active_sensors) * 100.0, 2) if active_sensors > 0 else 0.0
    if not rooms or (active_sensors == 0 and all(r["electrical"]["source"] == "NONE" for r in room_reports)):
        overall_status = "NO_DATA"
    elif abnormal_sensors > 0 or offline_devices > 0 or stale_sensors > 0:
        overall_status = "ATTENTION_REQUIRED"
    elif no_data_sensors > 0:
        overall_status = "PARTIAL"
    else:
        overall_status = "HEALTHY"

    return {
        "methodology": "RULE_BASED_TELEMETRY_INTELLIGENCE",
        "thresholds": thresholds,
        "summary": {
            "status": overall_status,
            "rooms_evaluated": len(room_reports),
            "total_sensors": total_sensors,
            "active_sensors": active_sensors,
            "healthy_sensors": healthy_sensors,
            "stale_sensors": stale_sensors,
            "abnormal_sensors": abnormal_sensors,
            "no_data_sensors": no_data_sensors,
            "offline_devices": offline_devices,
            "sensor_availability_percent": availability_pct,
        },
        "rooms": room_reports,
        "insights": insights,
    }
