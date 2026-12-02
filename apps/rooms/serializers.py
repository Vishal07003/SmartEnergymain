from datetime import timedelta
from django.utils import timezone
from rest_framework import serializers
from apps.rooms.models import Building, Floor, Room, RoomTypeChoices, OccupancyStateChoices


def compute_room_live_power_watts(room):
    """
    Compute room live power (W) across online devices using the freshest single
    measurement (DeviceHeartbeat.power_watts or EnergyReading.active_power_watts)
    within the online freshness window, avoiding double-counting.
    Returns None when no valid, fresh measurement exists.
    """
    from apps.devices.serializers import (
        compute_live_device_status,
        HEARTBEAT_OFFLINE_THRESHOLD_SECONDS,
    )

    cutoff = timezone.now() - timedelta(seconds=HEARTBEAT_OFFLINE_THRESHOLD_SECONDS)
    total = 0.0
    has_valid_measurement = False

    for dev in room.devices.prefetch_related('heartbeats', 'energy_readings').all():
        if compute_live_device_status(dev) != 'ONLINE':
            continue

        latest_hb = dev.heartbeats.filter(timestamp__gte=cutoff).order_by('-timestamp', '-id').first()
        latest_energy = dev.energy_readings.filter(timestamp__gte=cutoff).order_by('-timestamp', '-id').first()

        candidates = []
        if latest_hb is not None and latest_hb.power_watts is not None:
            candidates.append((latest_hb.timestamp, float(latest_hb.power_watts)))
        if latest_energy is not None and latest_energy.active_power_watts is not None:
            candidates.append((latest_energy.timestamp, float(latest_energy.active_power_watts)))

        if candidates:
            candidates.sort(key=lambda item: item[0], reverse=True)
            total += candidates[0][1]
            has_valid_measurement = True

    return round(total, 1) if has_valid_measurement else None

class BuildingSerializer(serializers.ModelSerializer):
    floors_count = serializers.IntegerField(source='floors.count', read_only=True)
    rooms_count = serializers.SerializerMethodField()

    class Meta:
        model = Building
        fields = [
            'id',
            'name',
            'code',
            'description',
            'total_floors',
            'floors_count',
            'rooms_count',
            'created_at',
        ]
        read_only_fields = ['id', 'created_at']

    def get_rooms_count(self, obj):
        return Room.objects.filter(floor__building=obj).count()


class FloorSerializer(serializers.ModelSerializer):
    building_name = serializers.CharField(source='building.name', read_only=True)
    building_code = serializers.CharField(source='building.code', read_only=True)
    rooms_count = serializers.IntegerField(source='rooms.count', read_only=True)

    class Meta:
        model = Floor
        fields = [
            'id',
            'building',
            'building_name',
            'building_code',
            'level',
            'name',
            'rooms_count',
        ]
        read_only_fields = ['id']


class RoomListSerializer(serializers.ModelSerializer):
    building_id = serializers.IntegerField(source='floor.building.id', read_only=True, default=None)
    building_name = serializers.CharField(source='floor.building.name', read_only=True, default=None)
    building_code = serializers.CharField(source='floor.building.code', read_only=True, default=None)
    floor_level = serializers.IntegerField(source='floor.level', read_only=True, default=None)
    floor_name = serializers.CharField(source='floor.name', read_only=True, default=None)
    devices_count = serializers.IntegerField(source='devices.count', read_only=True)
    sensors_count = serializers.IntegerField(source='sensors.count', read_only=True)
    live_power_watts = serializers.SerializerMethodField()
    today_energy_kwh = serializers.SerializerMethodField()
    active_appliances_count = serializers.SerializerMethodField()

    class Meta:
        model = Room
        fields = [
            'id',
            'floor',
            'floor_level',
            'floor_name',
            'building_id',
            'building_name',
            'building_code',
            'name',
            'room_number',
            'room_type',
            'occupancy_state',
            'ml_confidence_score',
            'idle_timer_minutes',
            'is_active',
            'devices_count',
            'sensors_count',
            'live_power_watts',
            'today_energy_kwh',
            'active_appliances_count',
            'last_state_change',
            'created_at',
        ]
        read_only_fields = ['id', 'created_at', 'last_state_change']
        extra_kwargs = {
            'floor': {'required': False, 'allow_null': True},
        }

    def validate_room_number(self, value):
        val = value.strip().upper()
        instance = getattr(self, 'instance', None)
        qs = Room.objects.filter(room_number__iexact=val)
        if instance:
            qs = qs.exclude(pk=instance.pk)
        if qs.exists():
            raise serializers.ValidationError(f"Room with number '{val}' already exists.")
        return val

    def get_live_power_watts(self, obj):
        return compute_room_live_power_watts(obj)

    def get_today_energy_kwh(self, obj):
        today = timezone.now().date()
        agg = obj.daily_aggregations.filter(date=today).first()
        return round(agg.total_kwh, 2) if agg else 0.0

    def get_active_appliances_count(self, obj):
        from apps.devices.serializers import compute_live_device_status
        count = 0
        for dev in obj.devices.prefetch_related('channels', 'heartbeats').all():
            if compute_live_device_status(dev) == 'ONLINE':
                count += sum(1 for ch in dev.channels.all() if ch.is_on)
        return count


class RoomDetailSerializer(serializers.ModelSerializer):
    building_id = serializers.IntegerField(source='floor.building.id', read_only=True, default=None)
    building_name = serializers.CharField(source='floor.building.name', read_only=True, default=None)
    building_code = serializers.CharField(source='floor.building.code', read_only=True, default=None)
    floor_level = serializers.IntegerField(source='floor.level', read_only=True, default=None)
    floor_name = serializers.CharField(source='floor.name', read_only=True, default=None)
    devices = serializers.SerializerMethodField()
    sensors = serializers.SerializerMethodField()
    live_power_watts = serializers.SerializerMethodField()
    today_energy_kwh = serializers.SerializerMethodField()
    active_appliances_count = serializers.SerializerMethodField()

    class Meta:
        model = Room
        fields = [
            'id',
            'floor',
            'floor_level',
            'floor_name',
            'building_id',
            'building_name',
            'building_code',
            'name',
            'room_number',
            'room_type',
            'occupancy_state',
            'ml_confidence_score',
            'idle_timer_minutes',
            'is_active',
            'devices',
            'sensors',
            'live_power_watts',
            'today_energy_kwh',
            'active_appliances_count',
            'last_state_change',
            'created_at',
        ]
        read_only_fields = ['id', 'created_at', 'last_state_change']
        extra_kwargs = {
            'floor': {'required': False, 'allow_null': True},
        }

    def validate_room_number(self, value):
        val = value.strip().upper()
        instance = getattr(self, 'instance', None)
        qs = Room.objects.filter(room_number__iexact=val)
        if instance:
            qs = qs.exclude(pk=instance.pk)
        if qs.exists():
            raise serializers.ValidationError(f"Room with number '{val}' already exists.")
        return val

    def get_devices(self, obj):
        return [
            {
                'id': device.id,
                'name': device.name,
                'hardware_id': device.hardware_id,
                'device_type': device.device_type,
                'status': device.status,
                'wifi_rssi': device.wifi_rssi,
                'uptime_hours': device.uptime_hours,
            }
            for device in obj.devices.all()
        ]

    def get_sensors(self, obj):
        return [
            {
                'id': sensor.id,
                'sensor_type': sensor.sensor_type,
                'sensor_model': sensor.sensor_model,
                'unit_of_measurement': sensor.unit_of_measurement,
                'is_active': sensor.is_active,
            }
            for sensor in obj.sensors.all()
        ]

    def get_live_power_watts(self, obj):
        return compute_room_live_power_watts(obj)

    def get_today_energy_kwh(self, obj):
        today = timezone.now().date()
        agg = obj.daily_aggregations.filter(date=today).first()
        return round(agg.total_kwh, 2) if agg else 0.0

    def get_active_appliances_count(self, obj):
        from apps.devices.serializers import compute_live_device_status
        count = 0
        for dev in obj.devices.prefetch_related('channels', 'heartbeats').all():
            if compute_live_device_status(dev) == 'ONLINE':
                count += sum(1 for ch in dev.channels.all() if ch.is_on)
        return count

