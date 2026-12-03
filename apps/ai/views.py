import json
from typing import Optional, Tuple
from django.http import HttpResponse
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.renderers import BaseRenderer, JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema

from ai_engine.analytics import PERIOD_DAYS_MAP, compute_energy_analytics
from ai_engine.anomaly import detect_anomalies
from ai_engine.financial import compute_financial_savings
from ai_engine.recommendations import generate_recommendations
from ai_engine.reports import _parse_iso_date, generate_ai_pdf_report
from ai_engine.telemetry import compute_telemetry_intelligence
from apps.rooms.models import Room


def _validate_room_id(room_id_raw) -> Tuple[Optional[int], Optional[Response]]:
    if room_id_raw is None or room_id_raw == '':
        return None, None
    try:
        room_id = int(room_id_raw)
        if room_id <= 0:
            raise ValueError
    except (TypeError, ValueError):
        return None, Response(
            {"detail": "Invalid 'room_id' query parameter; must be a positive integer."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if not Room.objects.filter(id=room_id).exists():
        return None, Response(
            {"detail": f"Room with id={room_id} not found."},
            status=status.HTTP_404_NOT_FOUND,
        )
    return room_id, None


class AIEnergyAnalyticsView(APIView):
    """
    Provides deterministic daily/weekly/monthly energy analytics, period comparisons,
    room rankings, peak usage hours, time-series trends, and data-quality indicators.
    """
    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary="AI Energy Analytics",
        description=(
            "Returns daily/weekly/monthly energy summaries, previous-period comparisons, "
            "room-wise rankings, peak power & peak hours, time-series trends, and data-quality indicators."
        ),
        parameters=[
            OpenApiParameter('period', str, required=False, default='weekly', description='daily, weekly, or monthly'),
            OpenApiParameter('days', int, required=False, description='Optional explicit trailing day count (1..3650)'),
            OpenApiParameter('start_date', str, required=False, description='Optional YYYY-MM-DD start date'),
            OpenApiParameter('end_date', str, required=False, description='Optional YYYY-MM-DD end date'),
            OpenApiParameter('room_id', int, required=False, description='Filter analytics to a specific room ID'),
            OpenApiParameter('bucket_minutes', int, required=False, default=5, description='Time-bucket interval in minutes (1..1440)'),
        ],
        responses={
            200: OpenApiResponse(description="AI energy analytics payload"),
            400: OpenApiResponse(description="Invalid query parameter"),
            404: OpenApiResponse(description="Room not found"),
        },
    )
    def get(self, request):
        period = (request.query_params.get('period') or 'weekly').strip().lower()
        days_raw = request.query_params.get('days')
        start_date_str = request.query_params.get('start_date')
        end_date_str = request.query_params.get('end_date')
        bucket_raw = request.query_params.get('bucket_minutes', 5)

        room_id, err_resp = _validate_room_id(request.query_params.get('room_id'))
        if err_resp is not None:
            return err_resp

        days = None
        if days_raw is not None and days_raw != '':
            try:
                days = int(days_raw)
                if days < 1 or days > 3650:
                    raise ValueError
            except (TypeError, ValueError):
                return Response(
                    {"detail": "Invalid 'days' query parameter; must be an integer between 1 and 3650."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        elif not (start_date_str or end_date_str) and period not in PERIOD_DAYS_MAP:
            return Response(
                {"detail": "Invalid 'period' query parameter; expected 'daily', 'weekly', or 'monthly'."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            bucket_minutes = int(bucket_raw)
            if bucket_minutes < 1 or bucket_minutes > 1440:
                raise ValueError
        except (TypeError, ValueError):
            return Response(
                {"detail": "Invalid 'bucket_minutes' query parameter; must be an integer between 1 and 1440."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            start_dt = _parse_iso_date(start_date_str, 'start_date')
            end_dt = _parse_iso_date(end_date_str, 'end_date')
            payload = compute_energy_analytics(
                period=period,
                days=days,
                room_id=room_id,
                bucket_minutes=bucket_minutes,
                start_date=start_dt,
                end_date=end_dt,
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        return Response(payload, status=status.HTTP_200_OK)


class AITelemetryIntelligenceView(APIView):
    """
    Provides room-wise latest sensor & electrical telemetry analysis,
    stale/offline detection, threshold-based abnormal value flags, and insights.
    """
    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary="AI Telemetry Intelligence",
        description=(
            "Returns room-wise latest sensor readings, voltage/current analysis, "
            "stale/offline detection, abnormal value flags, and actionable insights."
        ),
        parameters=[
            OpenApiParameter('room_id', int, required=False, description='Filter telemetry intelligence to a room ID'),
            OpenApiParameter('stale_seconds', int, required=False, description='Stale threshold in seconds (10..86400)'),
        ],
        responses={
            200: OpenApiResponse(description="AI telemetry intelligence payload"),
            400: OpenApiResponse(description="Invalid query parameter"),
            404: OpenApiResponse(description="Room not found"),
        },
    )
    def get(self, request):
        room_id, err_resp = _validate_room_id(request.query_params.get('room_id'))
        if err_resp is not None:
            return err_resp

        stale_raw = request.query_params.get('stale_seconds')
        stale_seconds = None
        if stale_raw is not None and stale_raw != '':
            try:
                stale_seconds = int(stale_raw)
                if stale_seconds < 10 or stale_seconds > 86400:
                    raise ValueError
            except (TypeError, ValueError):
                return Response(
                    {"detail": "Invalid 'stale_seconds' query parameter; must be an integer between 10 and 86400."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        try:
            payload = compute_telemetry_intelligence(
                room_id=room_id,
                stale_seconds=stale_seconds,
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        return Response(payload, status=status.HTTP_200_OK)


class AIAnomaliesView(APIView):
    """
    GET: Strictly read-only anomaly detection scan.
    POST: Explicitly persist deduplicated AIAlert records for detected anomalies.
    """
    permission_classes = [IsAuthenticated]

    @staticmethod
    def _parse_params(request) -> Tuple[Optional[int], Optional[int], Optional[Response]]:
        raw_room = request.data.get('room_id') if request.method == 'POST' and 'room_id' in request.data else request.query_params.get('room_id')
        room_id, err_resp = _validate_room_id(raw_room)
        if err_resp is not None:
            return None, None, err_resp

        raw_days = request.data.get('days') if request.method == 'POST' and 'days' in request.data else request.query_params.get('days', 7)
        try:
            days = int(raw_days)
            if days < 1 or days > 3650:
                raise ValueError
        except (TypeError, ValueError):
            return None, None, Response(
                {"detail": "Invalid 'days' parameter; must be an integer between 1 and 3650."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return room_id, days, None

    @extend_schema(
        summary="AI Anomaly Detection (Read-Only)",
        description="Read-only evaluation of rooms for energy wastage, power spikes, high daily usage, and abnormal electrical readings.",
        parameters=[
            OpenApiParameter('room_id', int, required=False, description='Filter anomaly scan to a room ID'),
            OpenApiParameter('days', int, required=False, default=7, description='Baseline history window in days (1..3650)'),
        ],
        responses={
            200: OpenApiResponse(description="Read-only AI anomaly detection payload"),
            400: OpenApiResponse(description="Invalid query parameter"),
            404: OpenApiResponse(description="Room not found"),
        },
    )
    def get(self, request):
        room_id, days, err_resp = self._parse_params(request)
        if err_resp is not None:
            return err_resp

        payload = detect_anomalies(
            room_id=room_id,
            days=days or 7,
            persist_alerts=False,
        )
        return Response(payload, status=status.HTTP_200_OK)

    @extend_schema(
        summary="Persist AI Anomaly Alerts",
        description="Runs anomaly detection and persists deduplicated AIAlert records to the database.",
        responses={
            200: OpenApiResponse(description="Anomaly scan completed with persisted/deduplicated counts"),
            400: OpenApiResponse(description="Invalid parameter"),
            404: OpenApiResponse(description="Room not found"),
        },
    )
    def post(self, request):
        room_id, days, err_resp = self._parse_params(request)
        if err_resp is not None:
            return err_resp

        payload = detect_anomalies(
            room_id=room_id,
            days=days or 7,
            persist_alerts=True,
        )
        return Response(payload, status=status.HTTP_200_OK)


class AIRecommendationsView(APIView):
    """
    Provides deterministic, room-specific energy-saving and reliability
    recommendations derived from real energy, telemetry, and anomaly data.
    """
    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary="AI Energy Recommendations",
        description="Returns prioritized, deduplicated energy-saving and reliability recommendations based on real database readings.",
        parameters=[
            OpenApiParameter('room_id', int, required=False, description='Filter recommendations to a room ID'),
            OpenApiParameter('days', int, required=False, default=7, description='Evaluation window in days (1..3650)'),
        ],
        responses={
            200: OpenApiResponse(description="AI recommendations payload"),
            400: OpenApiResponse(description="Invalid query parameter"),
            404: OpenApiResponse(description="Room not found"),
        },
    )
    def get(self, request):
        room_id, err_resp = _validate_room_id(request.query_params.get('room_id'))
        if err_resp is not None:
            return err_resp

        try:
            days = int(request.query_params.get('days', 7))
            if days < 1 or days > 3650:
                raise ValueError
        except (TypeError, ValueError):
            return Response(
                {"detail": "Invalid 'days' query parameter; must be an integer between 1 and 3650."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        payload = generate_recommendations(room_id=room_id, days=days)
        return Response(payload, status=status.HTTP_200_OK)


class AIFinancialSavingsView(APIView):
    """
    Calculates daily, weekly, monthly, and room-wise electricity costs in INR,
    potential wastage cost, and realized savings from measured data only.
    """
    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary="AI Financial Savings",
        description=(
            "Calculates electricity costs, room-wise costs, estimated monthly bill, "
            "measured wastage cost, and realized savings in INR using a configured tariff."
        ),
        parameters=[
            OpenApiParameter('room_id', int, required=False, description='Filter financial summary to a room ID'),
            OpenApiParameter('days', int, required=False, default=30, description='Evaluation window in days (1..3650)'),
            OpenApiParameter('start_date', str, required=False, description='Optional YYYY-MM-DD start date'),
            OpenApiParameter('end_date', str, required=False, description='Optional YYYY-MM-DD end date'),
            OpenApiParameter('tariff', float, required=False, description='Optional electricity tariff in INR per kWh'),
        ],
        responses={
            200: OpenApiResponse(description="AI financial savings payload"),
            400: OpenApiResponse(description="Invalid query parameter"),
            404: OpenApiResponse(description="Room not found"),
        },
    )
    def get(self, request):
        room_id, err_resp = _validate_room_id(request.query_params.get('room_id'))
        if err_resp is not None:
            return err_resp

        start_date_str = request.query_params.get('start_date')
        end_date_str = request.query_params.get('end_date')
        try:
            days = int(request.query_params.get('days', 30))
            if days < 1 or days > 3650:
                raise ValueError
        except (TypeError, ValueError):
            return Response(
                {"detail": "Invalid 'days' query parameter; must be an integer between 1 and 3650."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        tariff_raw = request.query_params.get('tariff')
        tariff_override = None
        if tariff_raw is not None and tariff_raw != '':
            try:
                tariff_override = float(tariff_raw)
            except (TypeError, ValueError):
                return Response(
                    {"detail": "Invalid 'tariff' query parameter; must be a positive number (INR/kWh)."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        try:
            start_dt = _parse_iso_date(start_date_str, 'start_date')
            end_dt = _parse_iso_date(end_date_str, 'end_date')
            payload = compute_financial_savings(
                room_id=room_id,
                days=days,
                tariff_inr_per_kwh=tariff_override,
                start_date=start_dt,
                end_date=end_dt,
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        return Response(payload, status=status.HTTP_200_OK)


class PDFRenderer(BaseRenderer):
    media_type = 'application/pdf'
    format = 'pdf'
    charset = None
    render_style = 'binary'

    def render(self, data, accepted_media_type=None, renderer_context=None):
        if isinstance(data, (bytes, bytearray)):
            return bytes(data)
        if data is None:
            return b''
        response = renderer_context.get('response') if renderer_context else None
        if response is not None:
            response['Content-Type'] = 'application/json'
        return json.dumps(data).encode('utf-8')


class AIReportPDFView(APIView):
    """
    Generates and returns an in-memory multi-page PDF energy & AI report.
    """
    permission_classes = [IsAuthenticated]
    renderer_classes = [PDFRenderer, JSONRenderer]

    @extend_schema(
        summary="AI PDF Energy Report",
        description="Generates an in-memory PDF report summarizing energy, peaks, telemetry, anomalies, recommendations, and INR financials.",
        parameters=[
            OpenApiParameter('period', str, required=False, default='weekly', description='daily, weekly, or monthly'),
            OpenApiParameter('room_id', int, required=False, description='Optional room ID filter'),
            OpenApiParameter('start_date', str, required=False, description='Optional YYYY-MM-DD start date'),
            OpenApiParameter('end_date', str, required=False, description='Optional YYYY-MM-DD end date'),
            OpenApiParameter('tariff', float, required=False, description='Optional electricity tariff in INR per kWh'),
        ],
        responses={
            200: OpenApiResponse(description="PDF binary attachment"),
            400: OpenApiResponse(description="Invalid query parameter"),
            404: OpenApiResponse(description="Room not found"),
        },
    )
    def get(self, request):
        period = (request.query_params.get('period') or 'weekly').strip().lower()
        start_date_str = request.query_params.get('start_date')
        end_date_str = request.query_params.get('end_date')
        tariff_raw = request.query_params.get('tariff')

        room_id, err_resp = _validate_room_id(request.query_params.get('room_id'))
        if err_resp is not None:
            return err_resp

        tariff_override = None
        if tariff_raw is not None and tariff_raw != '':
            try:
                tariff_override = float(tariff_raw)
            except (TypeError, ValueError):
                return Response(
                    {"detail": "Invalid 'tariff' query parameter; must be a positive number (INR/kWh)."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        try:
            pdf_bytes, filename = generate_ai_pdf_report(
                period=period,
                room_id=room_id,
                start_date_str=start_date_str,
                end_date_str=end_date_str,
                tariff_inr_per_kwh=tariff_override,
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        response = HttpResponse(pdf_bytes, content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response
