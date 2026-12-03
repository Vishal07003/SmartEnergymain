from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple
from django.db.models import Avg, Max, Sum
from django.db.models.functions import TruncHour
from django.utils import timezone

from ai_engine.dataset.db_extractor import extract_room_dataset
from apps.energy.models import DailyEnergyAggregation, EnergyReading


PERIOD_DAYS_MAP = {
    "daily": 1,
    "weekly": 7,
    "monthly": 30,
}


def _pct_change(current: float, previous: float) -> Optional[float]:
    if previous <= 0.0:
        return None
    return round(((current - previous) / previous) * 100.0, 2)


def _summarize_window(
    start_date,
    end_date,
    room_id: Optional[int] = None,
) -> Dict[str, Any]:
    agg_qs = DailyEnergyAggregation.objects.filter(date__gte=start_date, date__lte=end_date)
    if room_id is not None:
        agg_qs = agg_qs.filter(room_id=room_id)

    agg = agg_qs.aggregate(
        total_kwh=Sum("total_kwh"),
        peak_power_watts=Max("peak_power_watts"),
        wasted_kwh=Sum("wasted_kwh_estimate"),
        saved_kwh=Sum("saved_kwh_estimate"),
    )

    total_kwh = round(float(agg["total_kwh"] or 0.0), 4)
    peak_watts = round(float(agg["peak_power_watts"] or 0.0), 2)
    wasted_kwh = round(float(agg["wasted_kwh"] or 0.0), 4)
    saved_kwh = round(float(agg["saved_kwh"] or 0.0), 4)

    days_count = max(1, (end_date - start_date).days + 1)
    avg_watts = round((total_kwh * 1000.0) / (days_count * 24), 2)

    return {
        "start_date": str(start_date),
        "end_date": str(end_date),
        "days": days_count,
        "total_kwh": total_kwh,
        "average_power_watts": avg_watts,
        "peak_power_watts": peak_watts,
        "wasted_kwh_estimate": wasted_kwh,
        "saved_kwh_estimate": saved_kwh,
    }


def resolve_date_window(
    period: str = "weekly",
    days: Optional[int] = None,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
) -> Tuple[Any, Any, int, str]:
    """
    Resolve a consistent (start_date, end_date, eval_days, resolved_period) window.
    Explicit start_date/end_date take precedence over trailing days/period.
    """
    today = timezone.localdate()
    if start_date is not None or end_date is not None:
        eff_end = end_date or today
        eff_start = start_date or eff_end
        if eff_start > eff_end:
            raise ValueError("'start_date' must not be after 'end_date'.")
        eval_days = (eff_end - eff_start).days + 1
        if eval_days < 1 or eval_days > 3650:
            raise ValueError("Date range must span between 1 and 3650 days.")
        return eff_start, eff_end, eval_days, f"{eff_start} to {eff_end}"

    if days is not None:
        if not isinstance(days, int) or days < 1 or days > 3650:
            raise ValueError("'days' must be an integer between 1 and 3650.")
        eval_days = days
        resolved_period = period if period in PERIOD_DAYS_MAP else f"{days}d"
    else:
        if period not in PERIOD_DAYS_MAP:
            raise ValueError("'period' must be one of: daily, weekly, monthly.")
        eval_days = PERIOD_DAYS_MAP[period]
        resolved_period = period

    return today - timedelta(days=eval_days - 1), today, eval_days, resolved_period


def compute_energy_analytics(
    period: str = "weekly",
    days: Optional[int] = None,
    room_id: Optional[int] = None,
    bucket_minutes: int = 5,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
) -> Dict[str, Any]:
    """
    Deterministic energy analytics computed from actual EnergyReading and
    DailyEnergyAggregation records plus time-bucketed extractor data.
    Never fabricates readings, tariffs, or savings.
    """
    if not isinstance(bucket_minutes, int) or bucket_minutes < 1 or bucket_minutes > 1440:
        raise ValueError("'bucket_minutes' must be an integer between 1 and 1440.")

    today = timezone.localdate()
    current_start, current_end, eval_days, resolved_period = resolve_date_window(
        period=period,
        days=days,
        start_date=start_date,
        end_date=end_date,
    )
    prev_end = current_start - timedelta(days=1)
    prev_start = prev_end - timedelta(days=eval_days - 1)

    # 1. Standard daily, weekly, monthly summaries + selected window
    summaries = {
        "daily": _summarize_window(today, today, room_id=room_id),
        "weekly": _summarize_window(today - timedelta(days=6), today, room_id=room_id),
        "monthly": _summarize_window(today - timedelta(days=29), today, room_id=room_id),
        "selected": _summarize_window(current_start, current_end, room_id=room_id),
    }

    # 2. Previous-period comparison
    prev_summary = _summarize_window(prev_start, prev_end, room_id=room_id)
    curr_kwh = summaries["selected"]["total_kwh"]
    prev_kwh = prev_summary["total_kwh"]
    comparison = {
        "current_period": {
            "start_date": summaries["selected"]["start_date"],
            "end_date": summaries["selected"]["end_date"],
            "total_kwh": curr_kwh,
        },
        "previous_period": {
            "start_date": prev_summary["start_date"],
            "end_date": prev_summary["end_date"],
            "total_kwh": prev_kwh,
        },
        "delta_kwh": round(curr_kwh - prev_kwh, 4),
        "percentage_change": _pct_change(curr_kwh, prev_kwh),
    }

    # 3. Room-wise energy consumption ranking
    agg_qs = DailyEnergyAggregation.objects.filter(date__gte=current_start, date__lte=current_end)
    if room_id is not None:
        agg_qs = agg_qs.filter(room_id=room_id)

    room_rows = list(
        agg_qs.filter(room_id__isnull=False)
        .values("room_id", "room__room_number", "room__name")
        .annotate(
            total_kwh=Sum("total_kwh"),
            peak_power_watts=Max("peak_power_watts"),
        )
        .order_by("-total_kwh", "room__room_number")
    )
    room_ranking = [
        {
            "rank": idx + 1,
            "room_id": r["room_id"],
            "room_number": r["room__room_number"],
            "room_name": r["room__name"],
            "total_kwh": round(float(r["total_kwh"] or 0.0), 4),
            "peak_power_watts": round(float(r["peak_power_watts"] or 0.0), 2),
            "share_percent": round((float(r["total_kwh"] or 0.0) / curr_kwh) * 100.0, 2) if curr_kwh > 0 else 0.0,
        }
        for idx, r in enumerate(room_rows)
    ]

    # 4. Peak power & peak usage hours from EnergyReading
    tz = timezone.get_current_timezone()
    window_start_dt = timezone.make_aware(datetime.combine(current_start, datetime.min.time()), tz)
    window_end_dt = timezone.make_aware(datetime.combine(current_end, datetime.max.time()), tz)

    readings_qs = EnergyReading.objects.filter(timestamp__gte=window_start_dt, timestamp__lte=window_end_dt)
    if room_id is not None:
        readings_qs = readings_qs.filter(room_id=room_id)

    peak_reading = readings_qs.order_by("-active_power_watts", "-timestamp").values(
        "active_power_watts", "timestamp", "room_id", "room__room_number"
    ).first()

    hourly_qs = (
        readings_qs.annotate(hour=TruncHour("timestamp"))
        .values("hour")
        .annotate(
            total_kwh=Sum("energy_kwh"),
            average_power_watts=Avg("active_power_watts"),
            peak_power_watts=Max("active_power_watts"),
        )
        .order_by("-total_kwh", "hour")
    )
    peak_usage_hours = [
        {
            "hour": timezone.localtime(row["hour"]).strftime("%H:00"),
            "total_kwh": round(float(row["total_kwh"] or 0.0), 4),
            "average_power_watts": round(float(row["average_power_watts"] or 0.0), 2),
            "peak_power_watts": round(float(row["peak_power_watts"] or 0.0), 2),
        }
        for row in hourly_qs
        if row["hour"] is not None
    ]

    peak_analysis = {
        "peak_power_watts": round(float(peak_reading["active_power_watts"]), 2) if peak_reading else None,
        "peak_power_timestamp": peak_reading["timestamp"].isoformat() if peak_reading else None,
        "peak_room_number": peak_reading["room__room_number"] if peak_reading else None,
        "peak_usage_hours": peak_usage_hours[:5],
    }

    # 5. Time-series consumption trends (daily + recent bucketed series from db_extractor)
    daily_series = [
        {
            "date": str(row["date"]),
            "total_kwh": round(float(row["total_kwh"] or 0.0), 4),
            "peak_power_watts": round(float(row["peak_power_watts"] or 0.0), 2),
            "wasted_kwh_estimate": round(float(row["wasted_kwh_estimate"] or 0.0), 4),
            "saved_kwh_estimate": round(float(row["saved_kwh_estimate"] or 0.0), 4),
        }
        for row in agg_qs.values("date")
        .annotate(
            total_kwh=Sum("total_kwh"),
            peak_power_watts=Max("peak_power_watts"),
            wasted_kwh_estimate=Sum("wasted_kwh_estimate"),
            saved_kwh_estimate=Sum("saved_kwh_estimate"),
        )
        .order_by("date")
    ]

    bucket_df = extract_room_dataset(
        room_id=room_id,
        start_time=window_start_dt,
        end_time=window_end_dt,
        bucket_minutes=bucket_minutes,
    )
    bucket_series: List[Dict[str, Any]] = []
    if not bucket_df.empty:
        for _, row in bucket_df.tail(100).iterrows():
            bucket_series.append({
                "bucket_start": row["bucket_start"].isoformat() if hasattr(row["bucket_start"], "isoformat") else str(row["bucket_start"]),
                "room_id": int(row["room_id"]),
                "active_power_watts": None if row["active_power_watts"] != row["active_power_watts"] else round(float(row["active_power_watts"]), 2),
                "energy_kwh": None if row["energy_kwh"] != row["energy_kwh"] else round(float(row["energy_kwh"]), 4),
            })

    # 6. Data-quality indicators
    energy_count = readings_qs.count()
    daily_days_with_data = agg_qs.values("date").distinct().count()
    total_buckets = int(len(bucket_df))
    buckets_missing_energy = int(bucket_df["energy_kwh"].isnull().sum()) if total_buckets > 0 else 0
    buckets_with_energy = total_buckets - buckets_missing_energy
    coverage_pct = round((daily_days_with_data / eval_days) * 100.0, 2) if eval_days > 0 else 0.0

    if energy_count == 0 and daily_days_with_data == 0:
        quality_status = "NO_DATA"
        quality_note = "No EnergyReading or DailyEnergyAggregation records found for the selected window."
    elif coverage_pct < 50.0 or buckets_missing_energy > buckets_with_energy:
        quality_status = "INSUFFICIENT_DATA"
        quality_note = "Partial data available; some days or time buckets lack EnergyReading records."
    elif coverage_pct < 100.0 or buckets_missing_energy > 0:
        quality_status = "PARTIAL"
        quality_note = "Most days have readings, with minor gaps in time buckets or date coverage."
    else:
        quality_status = "GOOD"
        quality_note = "Complete daily coverage with energy readings across observed buckets."

    return {
        "methodology": "DETERMINISTIC_AGGREGATION",
        "period": resolved_period,
        "room_id": room_id,
        "summaries": summaries,
        "comparison": comparison,
        "room_ranking": room_ranking,
        "peak_analysis": peak_analysis,
        "trends": {
            "daily": daily_series,
            "bucket_minutes": bucket_minutes,
            "buckets": bucket_series,
        },
        "data_quality": {
            "status": quality_status,
            "energy_readings_count": energy_count,
            "daily_days_with_data": daily_days_with_data,
            "expected_days": eval_days,
            "day_coverage_percent": coverage_pct,
            "total_observed_buckets": total_buckets,
            "buckets_with_energy": buckets_with_energy,
            "buckets_missing_energy": buckets_missing_energy,
            "note": quality_note,
        },
    }
