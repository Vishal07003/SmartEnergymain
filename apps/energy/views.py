from datetime import timedelta
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.db.models import Sum, Avg, Max, Count
from django.db.models.functions import TruncHour
from rest_framework import viewsets, status, filters
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.decorators import action
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import extend_schema, extend_schema_view, OpenApiParameter, OpenApiResponse

from apps.energy.models import EnergyReading, DailyEnergyAggregation
from apps.rooms.models import Room, Building
from apps.energy.serializers import (
    EnergyReadingSerializer,
    EnergyReadingIngestSerializer,
    DailyEnergyAggregationSerializer,
    CampusEnergySummarySerializer,
    BuildingComparisonResponseSerializer,
)
from apps.energy.permissions import IsAdminOrReadOnlyStaffEnergy, CanIngestEnergyReading
from apps.devices.authentication import DeviceTokenAuthentication, IsAuthenticatedDevice
from apps.energy.filters import EnergyReadingFilter, DailyEnergyAggregationFilter

@extend_schema_view(
    list=extend_schema(summary="List Energy Readings", description="Query telemetry energy measurements across rooms and buildings."),
    retrieve=extend_schema(summary="Get Energy Reading", description="Retrieve single energy measurement record."),
)
class EnergyReadingViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = EnergyReading.objects.select_related('room__floor__building', 'device').all()
    serializer_class = EnergyReadingSerializer
    permission_classes = [IsAdminOrReadOnlyStaffEnergy]
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter]
    filterset_class = EnergyReadingFilter
    ordering_fields = ['timestamp', 'active_power_watts', 'energy_kwh']
    ordering = ['-timestamp']

    @extend_schema(
        summary="Get Latest Room Energy Reading",
        description="Returns the single most recent energy measurement recorded for a specified room ID.",
        parameters=[OpenApiParameter('room_id', int, required=True, description='Room ID')],
        responses={200: EnergyReadingSerializer, 404: OpenApiResponse(description="No readings found for room")}
    )
    @action(detail=False, methods=['get'], url_path='latest-by-room')
    def latest_by_room(self, request):
        room_id = request.query_params.get('room_id')
        if not room_id:
            return Response({"detail": "room_id query parameter is required."}, status=status.HTTP_400_BAD_REQUEST)

        reading = EnergyReading.objects.filter(room_id=room_id).order_by('-timestamp', '-id').first()
        if not reading:
            return Response({"detail": f"No energy readings found for room ID {room_id}."}, status=status.HTTP_404_NOT_FOUND)

        serializer = EnergyReadingSerializer(reading)
        return Response(serializer.data, status=status.HTTP_200_OK)


@extend_schema_view(
    list=extend_schema(summary="List Daily Energy Aggregations", description="Query daily aggregated kWh and peak power by room."),
    retrieve=extend_schema(summary="Get Daily Aggregation", description="Retrieve daily summary record.")
)
class DailyEnergyAggregationViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = DailyEnergyAggregation.objects.select_related('room__floor__building').all()
    serializer_class = DailyEnergyAggregationSerializer
    permission_classes = [IsAdminOrReadOnlyStaffEnergy]
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter]
    filterset_class = DailyEnergyAggregationFilter
    ordering_fields = ['date', 'total_kwh', 'peak_power_watts']
    ordering = ['-date']


class EnergyIngestView(APIView):
    """
    Ingest verified instantaneous power and electrical measurements from authenticated ESP32 devices.
    """
    authentication_classes = [DeviceTokenAuthentication]
    permission_classes = [IsAuthenticatedDevice]

    @extend_schema(
        summary="Ingest Energy Reading",
        description="Record validated electrical power telemetry for an institutional room/device.",
        request=EnergyReadingIngestSerializer,
        responses={
            201: OpenApiResponse(description="Energy reading recorded"),
            400: OpenApiResponse(description="Validation error"),
            401: OpenApiResponse(description="Unauthorized"),
        }
    )
    def post(self, request):
        serializer = EnergyReadingIngestSerializer(
            data=request.data,
            context={'authenticated_device': request.auth}
        )
        serializer.is_valid(raise_exception=True)

        event_id = serializer.validated_data['event_id']
        room = serializer.validated_data['room_instance']
        device = serializer.validated_data['device_instance']
        voltage = serializer.validated_data['voltage_volts']
        current = serializer.validated_data['current_amps']
        active_power = serializer.validated_data['active_power_watts']
        pf = serializer.validated_data['power_factor']
        frequency = serializer.validated_data['frequency_hz']
        energy_kwh = serializer.validated_data['energy_kwh']

        with transaction.atomic():
            existing = EnergyReading.objects.filter(
                device=device,
                event_id=event_id,
            ).select_related('room').first()
            if existing:
                return Response({
                    "status": "DUPLICATE_EVENT_IGNORED",
                    "message": f"Energy reading event '{event_id}' was already recorded; daily aggregation unchanged.",
                    "reading_id": existing.id,
                    "event_id": existing.event_id,
                    "room_number": existing.room.room_number if existing.room else None,
                }, status=status.HTTP_200_OK)

            try:
                with transaction.atomic():
                    reading = EnergyReading.objects.create(
                        event_id=event_id,
                        room=room,
                        device=device,
                        voltage_volts=voltage,
                        current_amps=current,
                        active_power_watts=active_power,
                        power_factor=pf,
                        frequency_hz=frequency,
                        energy_kwh=energy_kwh
                    )
            except IntegrityError:
                existing = EnergyReading.objects.select_related('room').get(
                    device=device,
                    event_id=event_id,
                )
                return Response({
                    "status": "DUPLICATE_EVENT_IGNORED",
                    "message": f"Energy reading event '{event_id}' was already recorded; daily aggregation unchanged.",
                    "reading_id": existing.id,
                    "event_id": existing.event_id,
                    "room_number": existing.room.room_number if existing.room else None,
                }, status=status.HTTP_200_OK)

            local_date = timezone.localdate(reading.timestamp)
            try:
                agg = DailyEnergyAggregation.objects.select_for_update().get(
                    room=room,
                    date=local_date,
                )
            except DailyEnergyAggregation.DoesNotExist:
                try:
                    with transaction.atomic():
                        agg = DailyEnergyAggregation.objects.create(
                            room=room,
                            date=local_date,
                            total_kwh=0.0,
                            peak_power_watts=0.0,
                            wasted_kwh_estimate=0.0,
                            saved_kwh_estimate=0.0,
                        )
                except IntegrityError:
                    agg = DailyEnergyAggregation.objects.select_for_update().get(
                        room=room,
                        date=local_date,
                    )

            agg.total_kwh = round((agg.total_kwh or 0.0) + energy_kwh, 4)
            agg.peak_power_watts = max(agg.peak_power_watts or 0.0, active_power)
            if room.occupancy_state == 'EMPTY' and energy_kwh > 0:
                agg.wasted_kwh_estimate = round((agg.wasted_kwh_estimate or 0.0) + energy_kwh, 4)
            agg.save(update_fields=['total_kwh', 'peak_power_watts', 'wasted_kwh_estimate'])

        return Response({
            "status": "RECORDED",
            "reading_id": reading.id,
            "event_id": reading.event_id,
            "room_number": room.room_number,
            "active_power_watts": reading.active_power_watts,
            "timestamp": reading.timestamp.isoformat()
        }, status=status.HTTP_201_CREATED)


class EnergySummaryAnalyticsView(APIView):
    """
    Provides aggregated institutional energy metrics across custom horizons (day, week, month, range).
    """
    permission_classes = [IsAdminOrReadOnlyStaffEnergy]

    @extend_schema(
        summary="Campus Energy Analytics Summary",
        description="Returns total kWh consumption, average power, peak power, and room breakdowns for institutional audits.",
        parameters=[
            OpenApiParameter('building_id', int, required=False, description='Filter by building ID'),
            OpenApiParameter('room_id', int, required=False, description='Filter by room ID'),
            OpenApiParameter('days', int, required=False, default=7, description='Number of trailing days (default: 7)'),
        ],
        responses={200: CampusEnergySummarySerializer}
    )
    def get(self, request):
        building_id_raw = request.query_params.get('building_id')
        room_id_raw = request.query_params.get('room_id')
        building_id = None
        room_id = None
        if building_id_raw is not None and building_id_raw != '':
            try:
                building_id = int(building_id_raw)
                if building_id <= 0:
                    raise ValueError
            except (TypeError, ValueError):
                return Response({"detail": "Invalid 'building_id' query parameter; must be a positive integer."}, status=status.HTTP_400_BAD_REQUEST)
        if room_id_raw is not None and room_id_raw != '':
            try:
                room_id = int(room_id_raw)
                if room_id <= 0:
                    raise ValueError
            except (TypeError, ValueError):
                return Response({"detail": "Invalid 'room_id' query parameter; must be a positive integer."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            days = int(request.query_params.get('days', 7))
            if days < 1 or days > 3650:
                raise ValueError
        except (TypeError, ValueError):
            return Response({"detail": "Invalid 'days' query parameter; must be an integer between 1 and 3650."}, status=status.HTTP_400_BAD_REQUEST)

        today = timezone.localdate()
        start_date = today - timedelta(days=days - 1)
        queryset = DailyEnergyAggregation.objects.filter(date__gte=start_date)

        if building_id:
            queryset = queryset.filter(room__floor__building_id=building_id)
        if room_id:
            queryset = queryset.filter(room_id=room_id)

        aggregates = queryset.aggregate(
            total_kwh=Sum('total_kwh'),
            peak_watts=Max('peak_power_watts'),
            wasted_kwh=Sum('wasted_kwh_estimate'),
            saved_kwh=Sum('saved_kwh_estimate'),
            rooms_count=Count('room', distinct=True)
        )

        total_kwh = aggregates['total_kwh'] or 0.0
        peak_watts = aggregates['peak_watts'] or 0.0
        wasted_kwh = aggregates['wasted_kwh'] or 0.0
        saved_kwh = aggregates['saved_kwh'] or 0.0
        rooms_count = aggregates['rooms_count'] or 0

        # Compute average power across hours in horizon (kW * 1000 / total_hours)
        total_hours = max(1, days * 24)
        avg_watts = (total_kwh * 1000.0) / total_hours

        # Yesterday's total for day-over-day comparison
        yesterday = today - timedelta(days=1)
        yesterday_qs = DailyEnergyAggregation.objects.filter(date=yesterday)
        if building_id:
            yesterday_qs = yesterday_qs.filter(room__floor__building_id=building_id)
        if room_id:
            yesterday_qs = yesterday_qs.filter(room_id=room_id)
        yesterday_kwh = yesterday_qs.aggregate(total=Sum('total_kwh'))['total'] or 0.0

        # Live system power from active online devices' relay channels or latest readings
        from apps.devices.models import Device, RelayChannel
        from apps.devices.serializers import compute_live_device_status
        devices_qs = Device.objects.prefetch_related('channels', 'heartbeats').all()
        if room_id:
            devices_qs = devices_qs.filter(room_id=room_id)
        live_power_watts = 0.0
        for dev in devices_qs:
            if compute_live_device_status(dev) == 'ONLINE':
                live_power_watts += sum(ch.power_watts for ch in dev.channels.all() if ch.is_on)

        # Hourly trends for today from EnergyReading
        readings_qs = EnergyReading.objects.filter(timestamp__date=today)
        if building_id:
            readings_qs = readings_qs.filter(room__floor__building_id=building_id)
        if room_id:
            readings_qs = readings_qs.filter(room_id=room_id)

        hourly_rows = (
            readings_qs.annotate(hour=TruncHour('timestamp'))
            .values('hour')
            .annotate(
                consumption_kwh=Sum('energy_kwh'),
                average_power_watts=Avg('active_power_watts'),
            )
            .order_by('hour')
        )
        max_hourly_kwh = max((r['consumption_kwh'] or 0.0 for r in hourly_rows), default=0.0)
        hourly_trends = [
            {
                'hour': timezone.localtime(r['hour']).strftime('%H:00') if r['hour'] else '00:00',
                'consumption_kwh': round(r['consumption_kwh'] or 0.0, 2),
                'average_power_watts': round(r['average_power_watts'] or 0.0, 2),
                'is_peak': bool(max_hourly_kwh > 0 and (r['consumption_kwh'] or 0.0) >= max_hourly_kwh * 0.85),
            }
            for r in hourly_rows
        ]

        # Daily trends across the evaluated window
        daily_rows = (
            queryset.values('date')
            .annotate(
                total_kwh=Sum('total_kwh'),
                peak_power_watts=Max('peak_power_watts'),
            )
            .order_by('date')
        )
        max_daily_kwh = max((r['total_kwh'] or 0.0 for r in daily_rows), default=0.0)
        daily_trends = [
            {
                'date': str(r['date']),
                'label': r['date'].strftime('%b %d'),
                'total_kwh': round(r['total_kwh'] or 0.0, 2),
                'peak_power_watts': round(r['peak_power_watts'] or 0.0, 2),
                'is_peak': bool(max_daily_kwh > 0 and (r['total_kwh'] or 0.0) >= max_daily_kwh * 0.85),
            }
            for r in daily_rows
        ]

        # Room-level distribution
        room_distribution = []
        room_group = queryset.values('room_id', 'room__room_number', 'room__name').annotate(
            room_kwh=Sum('total_kwh')
        ).order_by('-room_kwh')[:10]

        for item in room_group:
            room_distribution.append({
                'room_id': item['room_id'],
                'room_number': item['room__room_number'] or 'Archived',
                'room_name': item['room__name'] or 'Archived Room',
                'total_kwh': round(item['room_kwh'] or 0.0, 2)
            })

        return Response({
            "start_date": str(start_date),
            "end_date": str(today),
            "days_evaluated": days,
            "total_consumption_kwh": round(total_kwh, 2),
            "yesterday_consumption_kwh": round(yesterday_kwh, 2),
            "live_power_watts": round(live_power_watts, 2),
            "average_power_watts": round(avg_watts, 2),
            "peak_power_watts": round(peak_watts, 2),
            "wasted_kwh_estimate": round(wasted_kwh, 2),
            "saved_kwh_estimate": round(saved_kwh, 2),
            "active_monitoring_rooms": rooms_count,
            "hourly_trends": hourly_trends,
            "daily_trends": daily_trends,
            "room_distribution": room_distribution,
            "waste_estimate_notice": "Estimates and savings are derived strictly from documented baseline threshold assumptions and confirmed idle room states."
        }, status=status.HTTP_200_OK)


class BuildingComparisonAnalyticsView(APIView):
    """
    Compares energy consumption and efficiency across all campus buildings.
    """
    permission_classes = [IsAdminOrReadOnlyStaffEnergy]

    @extend_schema(
        summary="Building Energy Comparison",
        description="Compares cumulative energy consumption across all campus buildings for the designated trailing period.",
        parameters=[
            OpenApiParameter('days', int, required=False, default=30, description='Trailing period in days (default: 30)'),
        ],
        responses={200: BuildingComparisonResponseSerializer}
    )
    def get(self, request):
        try:
            days = int(request.query_params.get('days', 30))
            if days < 1 or days > 3650:
                raise ValueError
        except (TypeError, ValueError):
            return Response({"detail": "Invalid 'days' query parameter; must be an integer between 1 and 3650."}, status=status.HTTP_400_BAD_REQUEST)
        start_date = timezone.now().date() - timedelta(days=days)

        buildings = Building.objects.all()
        comparison = []

        for bld in buildings:
            aggregates = DailyEnergyAggregation.objects.filter(
                room__floor__building=bld,
                date__gte=start_date
            ).aggregate(
                total_kwh=Sum('total_kwh'),
                peak_watts=Max('peak_power_watts')
            )
            comparison.append({
                'building_id': bld.id,
                'building_name': bld.name,
                'building_code': bld.code,
                'total_kwh': round(aggregates['total_kwh'] or 0.0, 2),
                'peak_power_watts': round(aggregates['peak_watts'] or 0.0, 2),
            })

        return Response({
            "period_days": days,
            "since_date": str(start_date),
            "buildings": comparison
        }, status=status.HTTP_200_OK)
