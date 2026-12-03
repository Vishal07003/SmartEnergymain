from datetime import timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional
import math
from django.conf import settings
from django.utils import timezone

from ai_engine.telemetry import DEFAULT_THRESHOLDS
from apps.alerts.models import AIAlert, AlertCategoryChoices, AlertSeverityChoices
from apps.alerts.services import (
    EMPTY_ROOM_WASTAGE_THRESHOLD_WATTS,
    HIGH_POWER_CRITICAL_THRESHOLD_WATTS,
)
from apps.energy.models import DailyEnergyAggregation, EnergyReading
from apps.rooms.models import OccupancyStateChoices, Room
from apps.telemetry.models import DeviceHeartbeat


MIN_HISTORY_READINGS_FOR_BASELINE = 10
MIN_HISTORY_DAYS_FOR_BASELINE = 3
ALERT_DEDUP_HOURS = 2


def _get_ml_model_status() -> str:
    model_path = getattr(settings, "AI_ANOMALY_MODEL_PATH", None)
    if model_path and Path(model_path).is_file():
        return "AVAILABLE"
    return "NOT_TRAINED"


def _persist_deduplicated_alert(
    room: Room,
    device,
    category: str,
    severity: str,
    title: str,
    description: str,
    possible_reason: str,
    recommended_action: str,
    power_wastage_watts: float,
    detection_method: str,
) -> bool:
    """
    Create an AIAlert only if no unresolved alert of the same category
    exists for this room within the deduplication window.
    Returns True if a new alert was created, False if deduplicated.
    """
    cutoff = timezone.now() - timedelta(hours=ALERT_DEDUP_HOURS)
    exists = AIAlert.objects.filter(
        room=room,
        category=category,
        is_resolved=False,
        timestamp__gte=cutoff,
    ).exists()
    if exists:
        return False

    AIAlert.objects.create(
        title=title,
        severity=severity,
        category=category,
        room=room,
        device=device,
        description=description,
        possible_reason=possible_reason,
        recommended_action=recommended_action,
        power_wastage_estimate_watts=power_wastage_watts,
        detection_method=detection_method,
    )
    return True


def detect_anomalies(
    room_id: Optional[int] = None,
    days: int = 7,
    persist_alerts: bool = False,
) -> Dict[str, Any]:
    """
    Detect energy wastage, sudden power spikes, unusually high energy usage,
    and abnormal voltage/current readings using real database records.

    Distinguishes RULE_BASED vs ML_MODEL honestly (uses statistical/rule-based
    fallback unless an actual trained & validated ML model artifact exists).
    Never automatically controls relays or fabricates readings.
    """
    if not isinstance(days, int) or days < 1 or days > 3650:
        raise ValueError("'days' must be an integer between 1 and 3650.")

    ml_status = _get_ml_model_status()
    thresholds = {
        "empty_wastage_watts": float(getattr(settings, "EMPTY_ROOM_WASTAGE_THRESHOLD_WATTS", EMPTY_ROOM_WASTAGE_THRESHOLD_WATTS)),
        "critical_power_watts": float(getattr(settings, "HIGH_POWER_CRITICAL_THRESHOLD_WATTS", HIGH_POWER_CRITICAL_THRESHOLD_WATTS)),
        "voltage_min_v": float(DEFAULT_THRESHOLDS["voltage_min_v"]),
        "voltage_max_v": float(DEFAULT_THRESHOLDS["voltage_max_v"]),
        "current_max_a": float(DEFAULT_THRESHOLDS["current_max_a"]),
    }

    rooms_qs = Room.objects.filter(is_active=True).order_by("room_number")
    if room_id is not None:
        rooms_qs = rooms_qs.filter(id=room_id)
    rooms = list(rooms_qs)

    today = timezone.localdate()
    history_start = today - timedelta(days=days)

    anomalies: List[Dict[str, Any]] = []
    alerts_persisted = 0
    alerts_deduplicated = 0

    for room in rooms:
        latest_energy = EnergyReading.objects.filter(room=room).select_related("device").order_by("-timestamp", "-id").first()
        latest_hb = DeviceHeartbeat.objects.filter(device__room=room).select_related("device").order_by("-timestamp", "-id").first()

        latest_power: Optional[float] = None
        latest_voltage: Optional[float] = None
        latest_current: Optional[float] = None
        latest_ts = None
        latest_device = None

        if latest_energy and (latest_hb is None or latest_energy.timestamp >= latest_hb.timestamp):
            latest_power = float(latest_energy.active_power_watts)
            latest_voltage = float(latest_energy.voltage_volts)
            latest_current = float(latest_energy.current_amps)
            latest_ts = latest_energy.timestamp
            latest_device = latest_energy.device
        elif latest_hb:
            latest_power = float(latest_hb.power_watts)
            latest_voltage = float(latest_hb.voltage)
            latest_current = float(latest_hb.current)
            latest_ts = latest_hb.timestamp
            latest_device = latest_hb.device

        # 1. Energy wastage while room is EMPTY
        if (
            latest_power is not None
            and room.occupancy_state == OccupancyStateChoices.EMPTY
            and latest_power >= thresholds["empty_wastage_watts"]
        ):
            sev = AlertSeverityChoices.HIGH if latest_power >= 1500.0 else AlertSeverityChoices.MEDIUM
            reason = (
                f"Room {room.room_number} is {room.occupancy_state} while drawing "
                f"{latest_power:.1f}W (threshold: {thresholds['empty_wastage_watts']:.1f}W)."
            )
            action = "Review active appliances in the room and schedule/perform manual shutoff."
            item = {
                "room_id": room.id,
                "room_number": room.room_number,
                "category": AlertCategoryChoices.ENERGY_WASTE,
                "severity": sev,
                "detection_method": "RULE_BASED",
                "baseline_status": "OCCUPANCY_RULE",
                "title": f"Energy Wastage in Empty Room {room.room_number}",
                "reason": reason,
                "recommended_action": action,
                "power_watts": round(latest_power, 2),
                "baseline_watts": None,
                "timestamp": latest_ts.isoformat() if latest_ts else None,
            }
            anomalies.append(item)
            if persist_alerts:
                created = _persist_deduplicated_alert(
                    room=room,
                    device=latest_device,
                    category=AlertCategoryChoices.ENERGY_WASTE,
                    severity=sev,
                    title=item["title"],
                    description=reason,
                    possible_reason="Lighting, fan, or equipment left ON while room is unoccupied.",
                    recommended_action=action,
                    power_wastage_watts=latest_power,
                    detection_method="RULE_BASED",
                )
                alerts_persisted += 1 if created else 0
                alerts_deduplicated += 0 if created else 1

        # 2. Sudden power spike / unusually high power vs room baseline or threshold fallback
        if latest_energy is not None and latest_power is not None:
            hist_powers = list(
                EnergyReading.objects.filter(room=room, timestamp__date__gte=history_start)
                .exclude(pk=latest_energy.pk)
                .order_by("-timestamp")
                .values_list("active_power_watts", flat=True)[:200]
            )
            if len(hist_powers) >= MIN_HISTORY_READINGS_FOR_BASELINE:
                mean_w = sum(hist_powers) / len(hist_powers)
                variance = sum((x - mean_w) ** 2 for x in hist_powers) / len(hist_powers)
                std_w = math.sqrt(variance)
                spike_limit = max(mean_w + 3.0 * std_w, mean_w * 1.5) if mean_w > 0 else thresholds["critical_power_watts"]
                if latest_power > spike_limit and latest_power >= thresholds["empty_wastage_watts"]:
                    sev = AlertSeverityChoices.CRITICAL if latest_power >= thresholds["critical_power_watts"] else AlertSeverityChoices.HIGH
                    reason = (
                        f"Sudden power spike of {latest_power:.1f}W exceeds room baseline "
                        f"({mean_w:.1f}W ± {std_w:.1f}W, spike threshold {spike_limit:.1f}W)."
                    )
                    action = "Inspect high-draw appliances or sudden load changes in this room."
                    item = {
                        "room_id": room.id,
                        "room_number": room.room_number,
                        "category": AlertCategoryChoices.SAFETY_TRIGGER if sev == AlertSeverityChoices.CRITICAL else AlertCategoryChoices.THRESHOLD_EXCEEDED,
                        "severity": sev,
                        "detection_method": "RULE_BASED",
                        "baseline_status": "STATISTICAL_BASELINE",
                        "title": f"Sudden Power Spike in Room {room.room_number}",
                        "reason": reason,
                        "recommended_action": action,
                        "power_watts": round(latest_power, 2),
                        "baseline_watts": round(mean_w, 2),
                        "timestamp": latest_ts.isoformat() if latest_ts else None,
                    }
                    anomalies.append(item)
                    if persist_alerts:
                        created = _persist_deduplicated_alert(
                            room=room,
                            device=latest_device,
                            category=item["category"],
                            severity=sev,
                            title=item["title"],
                            description=reason,
                            possible_reason="Sudden heavy appliance startup or abnormal electrical load spike.",
                            recommended_action=action,
                            power_wastage_watts=latest_power,
                            detection_method="RULE_BASED",
                        )
                        alerts_persisted += 1 if created else 0
                        alerts_deduplicated += 0 if created else 1
            elif latest_power >= thresholds["critical_power_watts"]:
                reason = (
                    f"Critical power draw of {latest_power:.1f}W exceeds {thresholds['critical_power_watts']:.1f}W "
                    f"(insufficient history for statistical baseline: {len(hist_powers)} readings)."
                )
                action = "Inspect room electrical load and circuit breaker immediately."
                item = {
                    "room_id": room.id,
                    "room_number": room.room_number,
                    "category": AlertCategoryChoices.SAFETY_TRIGGER,
                    "severity": AlertSeverityChoices.CRITICAL,
                    "detection_method": "RULE_BASED",
                    "baseline_status": "INSUFFICIENT_HISTORY_THRESHOLD_FALLBACK",
                    "title": f"Critical Power Surge in Room {room.room_number}",
                    "reason": reason,
                    "recommended_action": action,
                    "power_watts": round(latest_power, 2),
                    "baseline_watts": None,
                    "timestamp": latest_ts.isoformat() if latest_ts else None,
                }
                anomalies.append(item)
                if persist_alerts:
                    created = _persist_deduplicated_alert(
                        room=room,
                        device=latest_device,
                        category=AlertCategoryChoices.SAFETY_TRIGGER,
                        severity=AlertSeverityChoices.CRITICAL,
                        title=item["title"],
                        description=reason,
                        possible_reason="Heavy simultaneous load or electrical surge.",
                        recommended_action=action,
                        power_wastage_watts=latest_power,
                        detection_method="RULE_BASED",
                    )
                    alerts_persisted += 1 if created else 0
                    alerts_deduplicated += 0 if created else 1

        # 3. Unusually high daily consumption vs room daily baseline
        today_agg = DailyEnergyAggregation.objects.filter(room=room, date=today).first()
        prior_aggs = list(
            DailyEnergyAggregation.objects.filter(room=room, date__lt=today, date__gte=history_start)
            .values_list("total_kwh", flat=True)
        )
        if today_agg and len(prior_aggs) >= MIN_HISTORY_DAYS_FOR_BASELINE:
            avg_daily_kwh = sum(prior_aggs) / len(prior_aggs)
            if avg_daily_kwh > 0 and today_agg.total_kwh > avg_daily_kwh * 1.5:
                reason = (
                    f"Today's consumption ({today_agg.total_kwh:.2f} kWh) is "
                    f"{((today_agg.total_kwh - avg_daily_kwh) / avg_daily_kwh) * 100:.1f}% above "
                    f"the room's {len(prior_aggs)}-day average ({avg_daily_kwh:.2f} kWh)."
                )
                action = "Audit extended runtime or unexpected daytime/after-hours usage."
                item = {
                    "room_id": room.id,
                    "room_number": room.room_number,
                    "category": AlertCategoryChoices.ENERGY_WASTE,
                    "severity": AlertSeverityChoices.MEDIUM,
                    "detection_method": "RULE_BASED",
                    "baseline_status": "STATISTICAL_BASELINE",
                    "title": f"High Daily Energy Usage in Room {room.room_number}",
                    "reason": reason,
                    "recommended_action": action,
                    "power_watts": round(float(today_agg.peak_power_watts), 2),
                    "baseline_watts": None,
                    "timestamp": latest_ts.isoformat() if latest_ts else None,
                }
                anomalies.append(item)

        # 4. Abnormal voltage / current readings
        if latest_voltage is not None and (
            latest_voltage < thresholds["voltage_min_v"] or latest_voltage > thresholds["voltage_max_v"]
        ):
            reason = (
                f"Abnormal voltage {latest_voltage:.1f}V outside safe band "
                f"[{thresholds['voltage_min_v']:.0f}V, {thresholds['voltage_max_v']:.0f}V]."
            )
            action = "Inspect supply voltage stability and surge protection."
            item = {
                "room_id": room.id,
                "room_number": room.room_number,
                "category": AlertCategoryChoices.THRESHOLD_EXCEEDED,
                "severity": AlertSeverityChoices.HIGH,
                "detection_method": "RULE_BASED",
                "baseline_status": "THRESHOLD_RULE",
                "title": f"Abnormal Voltage in Room {room.room_number}",
                "reason": reason,
                "recommended_action": action,
                "power_watts": round(latest_power, 2) if latest_power is not None else None,
                "baseline_watts": None,
                "timestamp": latest_ts.isoformat() if latest_ts else None,
            }
            anomalies.append(item)
            if persist_alerts:
                created = _persist_deduplicated_alert(
                    room=room,
                    device=latest_device,
                    category=AlertCategoryChoices.THRESHOLD_EXCEEDED,
                    severity=AlertSeverityChoices.HIGH,
                    title=item["title"],
                    description=reason,
                    possible_reason="Mains voltage sag/swell or sensor calibration drift.",
                    recommended_action=action,
                    power_wastage_watts=latest_power or 0.0,
                    detection_method="RULE_BASED",
                )
                alerts_persisted += 1 if created else 0
                alerts_deduplicated += 0 if created else 1

        if latest_current is not None and latest_current > thresholds["current_max_a"]:
            reason = f"High current {latest_current:.2f}A exceeds {thresholds['current_max_a']:.1f}A threshold."
            action = "Check connected loads and wiring thermal limits."
            item = {
                "room_id": room.id,
                "room_number": room.room_number,
                "category": AlertCategoryChoices.THRESHOLD_EXCEEDED,
                "severity": AlertSeverityChoices.HIGH,
                "detection_method": "RULE_BASED",
                "baseline_status": "THRESHOLD_RULE",
                "title": f"Overcurrent Detected in Room {room.room_number}",
                "reason": reason,
                "recommended_action": action,
                "power_watts": round(latest_power, 2) if latest_power is not None else None,
                "baseline_watts": None,
                "timestamp": latest_ts.isoformat() if latest_ts else None,
            }
            anomalies.append(item)
            if persist_alerts:
                created = _persist_deduplicated_alert(
                    room=room,
                    device=latest_device,
                    category=AlertCategoryChoices.THRESHOLD_EXCEEDED,
                    severity=AlertSeverityChoices.HIGH,
                    title=item["title"],
                    description=reason,
                    possible_reason="Excessive current draw on room circuit.",
                    recommended_action=action,
                    power_wastage_watts=latest_power or 0.0,
                    detection_method="RULE_BASED",
                )
                alerts_persisted += 1 if created else 0
                alerts_deduplicated += 0 if created else 1

    by_severity: Dict[str, int] = {}
    by_method: Dict[str, int] = {}
    for a in anomalies:
        by_severity[a["severity"]] = by_severity.get(a["severity"], 0) + 1
        by_method[a["detection_method"]] = by_method.get(a["detection_method"], 0) + 1

    return {
        "methodology": "HYBRID_RULE_AND_STATISTICAL_FALLBACK",
        "ml_model_status": ml_status,
        "thresholds": thresholds,
        "rooms_evaluated": len(rooms),
        "summary": {
            "total_anomalies": len(anomalies),
            "by_severity": by_severity,
            "by_detection_method": by_method,
            "alerts_persisted": alerts_persisted,
            "alerts_deduplicated": alerts_deduplicated,
        },
        "anomalies": anomalies,
    }
