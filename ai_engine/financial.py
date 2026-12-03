from datetime import date
import math
from typing import Any, Dict, List, Optional
from django.conf import settings

from ai_engine.analytics import compute_energy_analytics


def _resolve_tariff(tariff_override: Optional[float] = None) -> Optional[float]:
    raw = tariff_override if tariff_override is not None else getattr(settings, "ENERGY_TARIFF_INR_PER_KWH", None)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    try:
        tariff = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("Electricity tariff must be a positive number (INR/kWh).") from exc
    if not math.isfinite(tariff) or tariff <= 0.0:
        raise ValueError("Electricity tariff must be a positive number (INR/kWh).")
    return round(tariff, 4)


def compute_financial_savings(
    room_id: Optional[int] = None,
    days: int = 30,
    tariff_inr_per_kwh: Optional[float] = None,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
) -> Dict[str, Any]:
    """
    Compute electricity cost, potential wastage cost, and realized savings in INR
    strictly from recorded DailyEnergyAggregation kWh values and a configured tariff.

    Never assumes a fixed tariff when none is configured, never double-counts
    EnergyReading + DailyEnergyAggregation, and never treats recommendations as
    realized savings.
    """
    tariff = _resolve_tariff(tariff_inr_per_kwh)
    analytics = compute_energy_analytics(
        days=days if (start_date is None and end_date is None) else None,
        room_id=room_id,
        start_date=start_date,
        end_date=end_date,
    )
    selected_summary = analytics["summaries"]["selected"]
    eval_days = selected_summary["days"]
    data_quality = analytics["data_quality"]

    if tariff is None:
        return {
            "methodology": "DETERMINISTIC_TARIFF_MULTIPLICATION",
            "status": "TARIFF_NOT_CONFIGURED",
            "currency": "INR",
            "tariff_inr_per_kwh": None,
            "days": eval_days,
            "start_date": selected_summary["start_date"],
            "end_date": selected_summary["end_date"],
            "room_id": room_id,
            "message": "Electricity tariff (INR/kWh) is not configured. Provide ?tariff=<rate> or set ENERGY_TARIFF_INR_PER_KWH.",
            "estimated_cost": None,
            "potential_savings": None,
            "realized_savings": None,
            "room_costs": [],
            "data_coverage": data_quality,
        }

    if data_quality["status"] == "NO_DATA":
        return {
            "methodology": "DETERMINISTIC_TARIFF_MULTIPLICATION",
            "status": "NO_DATA",
            "currency": "INR",
            "tariff_inr_per_kwh": tariff,
            "days": eval_days,
            "start_date": selected_summary["start_date"],
            "end_date": selected_summary["end_date"],
            "room_id": room_id,
            "message": "No recorded energy consumption data available for the selected period.",
            "estimated_cost": {
                "daily_inr": 0.0,
                "weekly_inr": 0.0,
                "monthly_inr": 0.0,
                "selected_period_inr": 0.0,
                "estimated_monthly_bill_inr": None,
                "projection_basis": "NO_DATA",
            },
            "potential_savings": {
                "wasted_kwh": 0.0,
                "estimated_wastage_cost_inr": 0.0,
                "note": "No measured wastage data recorded.",
            },
            "realized_savings": {
                "saved_kwh": 0.0,
                "realized_savings_inr": 0.0,
                "note": "No measured savings data recorded.",
            },
            "room_costs": [],
            "data_coverage": data_quality,
        }

    summaries = analytics["summaries"]
    daily_kwh = summaries["daily"]["total_kwh"]
    weekly_kwh = summaries["weekly"]["total_kwh"]
    monthly_kwh = summaries["monthly"]["total_kwh"]
    selected_kwh = summaries["selected"]["total_kwh"]
    wasted_kwh = summaries["selected"]["wasted_kwh_estimate"]
    saved_kwh = summaries["selected"]["saved_kwh_estimate"]

    active_days = int(data_quality["daily_days_with_data"])
    if active_days > 0:
        projected_monthly_bill = round((selected_kwh / active_days) * 30.0 * tariff, 2)
        projection_basis = f"ACTUAL_DAILY_AVERAGE_OVER_{active_days}_ACTIVE_DAYS"
    else:
        projected_monthly_bill = None
        projection_basis = "NO_DATA"

    room_costs: List[Dict[str, Any]] = [
        {
            "room_id": r["room_id"],
            "room_number": r["room_number"],
            "room_name": r["room_name"],
            "total_kwh": r["total_kwh"],
            "estimated_cost_inr": round(r["total_kwh"] * tariff, 2),
            "share_percent": r["share_percent"],
        }
        for r in analytics["room_ranking"]
    ]

    return {
        "methodology": "DETERMINISTIC_TARIFF_MULTIPLICATION",
        "status": "OK",
        "currency": "INR",
        "tariff_inr_per_kwh": tariff,
        "days": eval_days,
        "start_date": selected_summary["start_date"],
        "end_date": selected_summary["end_date"],
        "room_id": room_id,
        "estimated_cost": {
            "daily_inr": round(daily_kwh * tariff, 2),
            "weekly_inr": round(weekly_kwh * tariff, 2),
            "monthly_inr": round(monthly_kwh * tariff, 2),
            "selected_period_inr": round(selected_kwh * tariff, 2),
            "estimated_monthly_bill_inr": projected_monthly_bill,
            "projection_basis": projection_basis,
        },
        "potential_savings": {
            "wasted_kwh": wasted_kwh,
            "estimated_wastage_cost_inr": round(wasted_kwh * tariff, 2),
            "note": (
                "Derived strictly from measured wasted_kwh_estimate in DailyEnergyAggregation."
                if wasted_kwh > 0
                else "No measured empty-room wastage recorded in this period."
            ),
        },
        "realized_savings": {
            "saved_kwh": saved_kwh,
            "realized_savings_inr": round(saved_kwh * tariff, 2),
            "note": (
                "Derived strictly from measured saved_kwh_estimate in DailyEnergyAggregation."
                if saved_kwh > 0
                else "No measured before/after realized savings recorded in this period."
            ),
        },
        "room_costs": room_costs,
        "data_coverage": data_quality,
    }
