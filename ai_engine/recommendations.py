from typing import Any, Dict, List, Optional, Set, Tuple

from ai_engine.analytics import compute_energy_analytics
from ai_engine.anomaly import detect_anomalies
from ai_engine.telemetry import compute_telemetry_intelligence
from apps.rooms.models import Room


def generate_recommendations(
    room_id: Optional[int] = None,
    days: int = 7,
) -> Dict[str, Any]:
    """
    Generate deterministic, room-specific energy-saving and reliability recommendations
    using existing AI analytics, telemetry intelligence, and anomaly detection services.

    Never invents savings amounts, percentages, or fixed tariffs, and never controls relays.
    """
    if not isinstance(days, int) or days < 1 or days > 3650:
        raise ValueError("'days' must be an integer between 1 and 3650.")

    analytics = compute_energy_analytics(days=days, room_id=room_id)
    telemetry = compute_telemetry_intelligence(room_id=room_id)
    anomalies_data = detect_anomalies(room_id=room_id, days=days, persist_alerts=False)

    room_name_map: Dict[int, str] = {
        r.id: r.name
        for r in Room.objects.filter(is_active=True)
    }

    has_energy_data = analytics["data_quality"]["status"] != "NO_DATA"
    has_telemetry_data = telemetry["summary"]["status"] != "NO_DATA"
    has_anomalies = anomalies_data["summary"]["total_anomalies"] > 0

    if not has_energy_data and not has_telemetry_data and not has_anomalies:
        return {
            "methodology": "DETERMINISTIC_RECOMMENDATIONS",
            "status": "INSUFFICIENT_DATA",
            "days": days,
            "room_id": room_id,
            "message": "Insufficient real database readings to generate energy recommendations.",
            "summary": {"total_recommendations": 0, "by_priority": {}, "by_category": {}},
            "recommendations": [],
        }

    recommendations: List[Dict[str, Any]] = []
    seen_keys: Set[Tuple[Optional[int], str, str]] = set()

    def _add_rec(
        *,
        rec_room_id: Optional[int],
        rec_room_name: str,
        category: str,
        priority: str,
        title: str,
        explanation: str,
        suggested_action: str,
        supporting_data: Dict[str, Any],
        dedup_key: str,
    ) -> None:
        key = (rec_room_id, category, dedup_key)
        if key in seen_keys:
            return
        seen_keys.add(key)
        rec_id = f"REC-{category}-{rec_room_id if rec_room_id is not None else 'ALL'}-{len(recommendations) + 1}"
        recommendations.append({
            "recommendation_id": rec_id,
            "room_id": rec_room_id,
            "room_name": rec_room_name,
            "category": category,
            "priority": priority,
            "title": title,
            "explanation": explanation,
            "suggested_action": suggested_action,
            "supporting_data": supporting_data,
        })

    # 1. Confirmed empty-room wastage & electrical anomalies
    for anom in anomalies_data["anomalies"]:
        rid = anom["room_id"]
        rname = room_name_map.get(rid, anom["room_number"])
        if anom["category"] == "ENERGY_WASTE":
            _add_rec(
                rec_room_id=rid,
                rec_room_name=rname,
                category="EMPTY_ROOM_WASTAGE",
                priority="HIGH" if anom["severity"] in ("HIGH", "CRITICAL") else "MEDIUM",
                title=f"Reduce empty-room energy wastage in {anom['room_number']}",
                explanation=anom["reason"],
                suggested_action="Verify whether lights, fans, or equipment can be turned off manually or scheduled off when the room is empty.",
                supporting_data={
                    "power_watts": anom["power_watts"],
                    "baseline_watts": anom["baseline_watts"],
                    "timestamp": anom["timestamp"],
                },
                dedup_key="empty_wastage",
            )
        elif anom["category"] in ("THRESHOLD_EXCEEDED", "SAFETY_TRIGGER"):
            _add_rec(
                rec_room_id=rid,
                rec_room_name=rname,
                category="ELECTRICAL_SAFETY",
                priority="HIGH",
                title=f"Investigate abnormal electrical load in {anom['room_number']}",
                explanation=anom["reason"],
                suggested_action=anom["recommended_action"],
                supporting_data={
                    "power_watts": anom["power_watts"],
                    "timestamp": anom["timestamp"],
                },
                dedup_key=anom["title"],
            )

    # 2. High energy-consuming rooms
    ranking = analytics["room_ranking"]
    if ranking:
        avg_room_kwh = sum(r["total_kwh"] for r in ranking) / len(ranking)
        for item in ranking:
            if item["total_kwh"] <= 0:
                continue
            is_top_or_above_avg = (len(ranking) == 1) or (item["total_kwh"] >= avg_room_kwh)
            if is_top_or_above_avg:
                _add_rec(
                    rec_room_id=item["room_id"],
                    rec_room_name=item["room_name"],
                    category="HIGH_ENERGY_CONSUMPTION",
                    priority="MEDIUM" if item["share_percent"] >= 50.0 else "LOW",
                    title=f"Audit top energy consumption in {item['room_number']}",
                    explanation=(
                        f"Room {item['room_number']} consumed {item['total_kwh']:.2f} kWh "
                        f"({item['share_percent']:.1f}% of evaluated total) with peak power {item['peak_power_watts']:.1f}W."
                    ),
                    suggested_action="Review operating hours and duty cycles of high-wattage appliances in this room.",
                    supporting_data={
                        "total_kwh": item["total_kwh"],
                        "peak_power_watts": item["peak_power_watts"],
                        "share_percent": item["share_percent"],
                        "days": days,
                    },
                    dedup_key="high_consumption",
                )

    # 3. Recurring peak usage hours
    peak_hours = [h for h in analytics["peak_analysis"]["peak_usage_hours"] if h["total_kwh"] > 0]
    if peak_hours:
        top_hour = peak_hours[0]
        target_rid = room_id if room_id is not None else (ranking[0]["room_id"] if len(ranking) == 1 else None)
        target_rname = room_name_map.get(target_rid, "All Monitored Rooms") if target_rid is not None else "All Monitored Rooms"
        _add_rec(
            rec_room_id=target_rid,
            rec_room_name=target_rname,
            category="PEAK_USAGE_MANAGEMENT",
            priority="MEDIUM",
            title=f"Shift non-essential loads away from peak hour {top_hour['hour']}",
            explanation=(
                f"Highest recorded hourly consumption occurred around {top_hour['hour']} "
                f"({top_hour['total_kwh']:.2f} kWh, peak {top_hour['peak_power_watts']:.1f}W)."
            ),
            suggested_action="Stagger non-essential appliance schedules away from this peak hour to flatten load demand.",
            supporting_data={
                "peak_hour": top_hour["hour"],
                "total_kwh": top_hour["total_kwh"],
                "peak_power_watts": top_hour["peak_power_watts"],
            },
            dedup_key=f"peak_{top_hour['hour']}",
        )

    # 4. Offline devices & missing/stale sensor telemetry
    for room_rep in telemetry["rooms"]:
        rid = room_rep["room_id"]
        rname = room_rep["room_name"]
        if room_rep["missing_sensor_types"]:
            _add_rec(
                rec_room_id=rid,
                rec_room_name=rname,
                category="SENSOR_COVERAGE",
                priority="LOW",
                title=f"Expand or verify sensor coverage in {room_rep['room_number']}",
                explanation=f"Missing active sensor types: {', '.join(room_rep['missing_sensor_types'])}.",
                suggested_action="Only provision additional sensors if matching physical hardware is installed on the node.",
                supporting_data={"missing_sensor_types": room_rep["missing_sensor_types"]},
                dedup_key="missing_sensors",
            )
        for sensor in room_rep["sensors"]:
            if sensor["status"] == "STALE":
                _add_rec(
                    rec_room_id=rid,
                    rec_room_name=rname,
                    category="SENSOR_COVERAGE",
                    priority="MEDIUM",
                    title=f"Check stale {sensor['sensor_type']} sensor in {room_rep['room_number']}",
                    explanation=sensor["attention_reason"] or "Sensor telemetry is stale.",
                    suggested_action="Inspect sensor wiring and verify the ESP32 node is posting telemetry regularly.",
                    supporting_data={
                        "sensor_id": sensor["sensor_id"],
                        "age_seconds": sensor["age_seconds"],
                    },
                    dedup_key=f"stale_{sensor['sensor_type']}",
                )

    for ins in telemetry["insights"]:
        if "heartbeat" in ins["reason"].lower():
            matched_room = next((r for r in telemetry["rooms"] if r["room_number"] == ins["room_number"]), None)
            rid = matched_room["room_id"] if matched_room else None
            rname = matched_room["room_name"] if matched_room else ins["room_number"]
            _add_rec(
                rec_room_id=rid,
                rec_room_name=rname,
                category="DEVICE_OFFLINE",
                priority="HIGH",
                title=f"Restore connectivity for {ins['target']} in {ins['room_number']}",
                explanation=ins["reason"],
                suggested_action="Verify device power supply, Wi-Fi signal, and backend reachability.",
                supporting_data={"device_hardware_id": ins["target"]},
                dedup_key=f"offline_{ins['target']}",
            )

    by_priority: Dict[str, int] = {}
    by_category: Dict[str, int] = {}
    for rec in recommendations:
        by_priority[rec["priority"]] = by_priority.get(rec["priority"], 0) + 1
        by_category[rec["category"]] = by_category.get(rec["category"], 0) + 1

    return {
        "methodology": "DETERMINISTIC_RECOMMENDATIONS",
        "status": "OK" if recommendations else "NO_ISSUES_FOUND",
        "days": days,
        "room_id": room_id,
        "summary": {
            "total_recommendations": len(recommendations),
            "by_priority": by_priority,
            "by_category": by_category,
        },
        "recommendations": recommendations,
    }
