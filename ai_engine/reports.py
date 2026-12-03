from datetime import date, datetime
import io
from typing import Any, Dict, List, Optional, Tuple

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.backends.backend_pdf import PdfPages
from django.utils import timezone

from ai_engine.analytics import PERIOD_DAYS_MAP, compute_energy_analytics
from ai_engine.anomaly import detect_anomalies
from ai_engine.financial import compute_financial_savings
from ai_engine.recommendations import generate_recommendations
from ai_engine.telemetry import compute_telemetry_intelligence


def _parse_iso_date(raw: Optional[str], field_name: str) -> Optional[date]:
    if raw is None or not str(raw).strip():
        return None
    try:
        return datetime.strptime(str(raw).strip(), "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError(f"Invalid '{field_name}'; expected YYYY-MM-DD.") from exc


def _resolve_report_days(
    period: str,
    start_date: Optional[date],
    end_date: Optional[date],
) -> Tuple[int, str]:
    today = timezone.localdate()
    if start_date or end_date:
        eff_end = end_date or today
        eff_start = start_date or eff_end
        if eff_start > eff_end:
            raise ValueError("'start_date' must not be after 'end_date'.")
        days = (eff_end - eff_start).days + 1
        if days < 1 or days > 3650:
            raise ValueError("Date range must span between 1 and 3650 days.")
        return days, f"{eff_start} to {eff_end}"

    if period not in PERIOD_DAYS_MAP:
        raise ValueError("'period' must be one of: daily, weekly, monthly.")
    return PERIOD_DAYS_MAP[period], period


def _render_text_page(
    pdf: PdfPages,
    title: str,
    lines: List[str],
) -> None:
    fig = plt.figure(figsize=(8.27, 11.69))  # A4 portrait
    fig.patch.set_facecolor("white")
    ax = fig.add_axes([0.07, 0.05, 0.86, 0.90])
    ax.axis("off")

    ax.text(0.0, 0.98, title, fontsize=14, fontweight="bold", va="top", color="#111827")
    y = 0.93
    for line in lines:
        if y < 0.04:
            break
        is_header = line.startswith("## ")
        text_val = line[3:] if is_header else line
        ax.text(
            0.0,
            y,
            text_val,
            fontsize=10.5 if is_header else 9.0,
            fontweight="bold" if is_header else "normal",
            va="top",
            color="#1F2937" if is_header else "#374151",
            family="monospace" if not is_header else "sans-serif",
        )
        y -= 0.032 if is_header else 0.025

    pdf.savefig(fig)
    plt.close(fig)


def generate_ai_pdf_report(
    period: str = "weekly",
    room_id: Optional[int] = None,
    start_date_str: Optional[str] = None,
    end_date_str: Optional[str] = None,
    tariff_inr_per_kwh: Optional[float] = None,
) -> Tuple[bytes, str]:
    """
    Generate an in-memory multi-page PDF report reusing all existing AI modules.
    Returns (pdf_bytes, filename).
    """
    start_dt = _parse_iso_date(start_date_str, "start_date")
    end_dt = _parse_iso_date(end_date_str, "end_date")
    days, period_label = _resolve_report_days(period, start_dt, end_dt)

    analytics = compute_energy_analytics(
        period=period,
        days=days if (start_dt is None and end_dt is None) else None,
        room_id=room_id,
        start_date=start_dt,
        end_date=end_dt,
    )
    telemetry = compute_telemetry_intelligence(room_id=room_id)
    anomalies = detect_anomalies(room_id=room_id, days=days, persist_alerts=False)
    recommendations = generate_recommendations(room_id=room_id, days=days)
    financial = compute_financial_savings(
        room_id=room_id,
        days=days,
        tariff_inr_per_kwh=tariff_inr_per_kwh,
        start_date=start_dt,
        end_date=end_dt,
    )

    now_local = timezone.localtime(timezone.now())
    filename_period = period if not (start_dt or end_dt) else "custom"
    filename = f"smart_energy_report_{filename_period}_{now_local.strftime('%Y%m%d_%H%M%S')}.pdf"

    buf = io.BytesIO()
    with PdfPages(buf) as pdf:
        # Page 1: Header, Energy Summary, Peak Power & Financial Summary
        s = analytics["summaries"]
        peak = analytics["peak_analysis"]
        comp = analytics["comparison"]
        page1_lines = [
            f"Generated: {now_local.strftime('%Y-%m-%d %H:%M %Z')} | Period: {period_label} | Room Filter: {room_id or 'All'}",
            "## 1. Energy Consumption Summary",
            f"  Daily   ({s['daily']['start_date']}):   {s['daily']['total_kwh']:.3f} kWh | Peak: {s['daily']['peak_power_watts']:.1f} W",
            f"  Weekly  ({s['weekly']['start_date']}..{s['weekly']['end_date']}): {s['weekly']['total_kwh']:.3f} kWh | Peak: {s['weekly']['peak_power_watts']:.1f} W",
            f"  Monthly ({s['monthly']['start_date']}..{s['monthly']['end_date']}): {s['monthly']['total_kwh']:.3f} kWh | Peak: {s['monthly']['peak_power_watts']:.1f} W",
            f"  Previous-Period Delta: {comp['delta_kwh']:.3f} kWh ({comp['percentage_change'] if comp['percentage_change'] is not None else 'N/A'}%)",
            "## 2. Peak Power & Usage Hours",
            f"  Peak Power: {peak['peak_power_watts'] if peak['peak_power_watts'] is not None else 'Not available'} W (Room: {peak['peak_room_number'] or 'N/A'})",
        ]
        if peak["peak_usage_hours"]:
            for h in peak["peak_usage_hours"][:5]:
                page1_lines.append(f"  Hour {h['hour']}: {h['total_kwh']:.3f} kWh | Peak {h['peak_power_watts']:.1f} W")
        else:
            page1_lines.append("  No data available (no hourly energy readings recorded).")

        page1_lines.append("## 3. Financial Summary (INR)")
        if financial["status"] == "TARIFF_NOT_CONFIGURED":
            page1_lines.append("  Tariff not configured. Provide ?tariff=<INR/kWh> or ENERGY_TARIFF_INR_PER_KWH.")
        elif financial["status"] == "NO_DATA":
            tariff_val = financial.get("tariff_inr_per_kwh")
            tariff_txt = f"INR {tariff_val:.2f}/kWh" if tariff_val is not None else "Not configured"
            page1_lines.append(f"  Tariff: {tariff_txt} | No data available.")
        else:
            ec = financial["estimated_cost"]
            ps = financial["potential_savings"]
            rs = financial["realized_savings"]
            bill_txt = f"INR {ec['estimated_monthly_bill_inr']:.2f}" if ec["estimated_monthly_bill_inr"] is not None else "N/A"
            page1_lines.extend([
                f"  Tariff: INR {financial['tariff_inr_per_kwh']:.2f}/kWh",
                f"  Daily: INR {ec['daily_inr']:.2f} | Weekly: INR {ec['weekly_inr']:.2f} | Monthly: INR {ec['monthly_inr']:.2f}",
                f"  Estimated Monthly Bill: {bill_txt}",
                f"  Potential Wastage Cost: INR {ps['estimated_wastage_cost_inr']:.2f} ({ps['wasted_kwh']:.3f} kWh)",
                f"  Realized Savings:       INR {rs['realized_savings_inr']:.2f} ({rs['saved_kwh']:.3f} kWh)",
            ])

        _render_text_page(pdf, "Smart Energy Manager - AI Energy Report", page1_lines)

        # Page 2: Consumption Trends Chart + Room Breakdown
        daily_trend = analytics["trends"]["daily"]
        fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(8.27, 11.69))
        fig.patch.set_facecolor("white")

        if daily_trend:
            dates = [d["date"] for d in daily_trend]
            kwhs = [d["total_kwh"] for d in daily_trend]
            ax1.bar(dates, kwhs, color="#2563EB")
            ax1.set_title("Daily Energy Consumption Trend (kWh)", fontsize=11, fontweight="bold")
            ax1.set_ylabel("kWh")
            ax1.tick_params(axis="x", rotation=35, labelsize=8)
        else:
            ax1.axis("off")
            ax1.text(0.5, 0.5, "No data available for daily consumption trend.", ha="center", va="center", fontsize=11)

        ranking = analytics["room_ranking"]
        if ranking:
            r_labels = [f"{r['room_number']} ({r['total_kwh']:.2f} kWh)" for r in ranking[:8]]
            r_vals = [r["total_kwh"] for r in ranking[:8]]
            ax2.barh(r_labels[::-1], r_vals[::-1], color="#10B981")
            ax2.set_title("Room-wise Energy Breakdown (kWh)", fontsize=11, fontweight="bold")
            ax2.set_xlabel("kWh")
        else:
            ax2.axis("off")
            ax2.text(0.5, 0.5, "No data available for room-wise consumption.", ha="center", va="center", fontsize=11)

        plt.tight_layout(pad=2.5)
        pdf.savefig(fig)
        plt.close(fig)

        # Page 3: Telemetry Health, Anomalies, Recommendations & Data Coverage
        tel_sum = telemetry["summary"]
        anom_sum = anomalies["summary"]
        dq = analytics["data_quality"]
        page3_lines = [
            "## 4. Telemetry Health Summary",
            f"  Status: {tel_sum['status']} | Rooms: {tel_sum['rooms_evaluated']} | Offline Devices: {tel_sum['offline_devices']}",
            f"  Sensors: {tel_sum['healthy_sensors']}/{tel_sum['active_sensors']} healthy (Availability: {tel_sum['sensor_availability_percent']}%)",
            "## 5. Detected Anomalies & Severity",
            f"  Total Anomalies: {anom_sum['total_anomalies']} | ML Status: {anomalies['ml_model_status']}",
        ]
        if anomalies["anomalies"]:
            for a in anomalies["anomalies"][:6]:
                page3_lines.append(f"  [{a['severity']}] {a['room_number']}: {a['title']} ({a['detection_method']})")
        else:
            page3_lines.append("  No data available (no anomalies detected).")

        page3_lines.append("## 6. Energy-Saving Recommendations")
        if recommendations["recommendations"]:
            for rec in recommendations["recommendations"][:6]:
                page3_lines.append(f"  [{rec['priority']}] {rec['room_name']}: {rec['title']}")
        else:
            page3_lines.append("  No data available (insufficient data or no issues found).")

        page3_lines.extend([
            "## 7. Data Coverage & Limitations",
            f"  Data Quality: {dq['status']} | Day Coverage: {dq['day_coverage_percent']}% ({dq['daily_days_with_data']}/{dq['expected_days']} days)",
            f"  Note: {dq['note']}",
            "  Methodology: Deterministic aggregation & rule/statistical checks (no fabricated data).",
        ])
        _render_text_page(pdf, "Telemetry, Anomalies, Recommendations & Coverage", page3_lines)

    return buf.getvalue(), filename
