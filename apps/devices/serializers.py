from datetime import timedelta
from django.db import transaction
from django.utils import timezone
from rest_framework import serializers
from apps.devices.models import Device, RelayChannel, DeviceTypeChoices, DeviceStatusChoices
from apps.telemetry.models import DeviceHeartbeat
from apps.rooms.models import Room

# Configurable timeout for live device status determination (e.g., 3 minutes)
HEARTBEAT_OFFLINE_THRESHOLD_SECONDS = 180

def compute_live_device_status(device: Device) -> str:
    """
    Computes device status strictly based on real heartbeat timestamps.
    Returns:
    - 'UNKNOWN' if no heartbeat has ever been received.
    - 'ONLINE' if the latest heartbeat was within HEARTBEAT_OFFLINE_THRESHOLD_SECONDS.
    - 'OFFLINE' if the latest heartbeat exceeds the threshold.
    """
    latest_heartbeat = device.heartbeats.order_by('-timestamp').first()
    if not latest_heartbeat:
        return 'UNKNOWN'

    elapsed = (timezone.now() - latest_heartbeat.timestamp).total_seconds()
    if elapsed <= HEARTBEAT_OFFLINE_THRESHOLD_SECONDS:
        return 'ONLINE'
    return 'OFFLINE'


class RelayChannelSerializer(serializers.ModelSerializer):
    class Meta:
        model = RelayChannel
        fields = [
            'id',
            'channel_index',
            'label',
            'is_on',
            'power_watts',
            'is_controllable',
            'safety_locked',
            'updated_at',
        ]
        read_only_fields = ['id', 'updated_at']


class DeviceHeartbeatSerializer(serializers.ModelSerializer):
    class Meta:
        model = DeviceHeartbeat
        fields = [
            'id',
            'voltage',
            'current',
            'power_watts',
            'wifi_rssi',
            'uptime_seconds',
            'timestamp',
        ]
        read_only_fields = ['id', 'timestamp']


class DeviceListSerializer(serializers.ModelSerializer):
    room_number = serializers.CharField(source='room.room_number', read_only=True)
    room_name = serializers.CharField(source='room.name', read_only=True)
    floor_level = serializers.IntegerField(source='room.floor.level', read_only=True)
    building_code = serializers.CharField(source='room.floor.building.code', read_only=True)
    building_name = serializers.CharField(source='room.floor.building.name', read_only=True)
    channels_count = serializers.IntegerField(source='channels.count', read_only=True)
    channels = RelayChannelSerializer(many=True, read_only=True)
    calculated_status = serializers.SerializerMethodField()
    last_heartbeat_timestamp = serializers.SerializerMethodField()

    class Meta:
        model = Device
        fields = [
            'id',
            'name',
            'hardware_id',
            'device_type',
            'status',
            'calculated_status',
            'mac_address',
            'ip_address',
            'firmware_version',
            'automation_enabled',
            'uptime_hours',
            'wifi_rssi',
            'room',
            'room_number',
            'room_name',
            'floor_level',
            'building_code',
            'building_name',
            'channels_count',
            'channels',
            'last_heartbeat_timestamp',
            'last_communication_time',
            'created_at',
        ]
        read_only_fields = ['id', 'created_at', 'last_communication_time']

    def get_calculated_status(self, obj):
        return compute_live_device_status(obj)

    def get_last_heartbeat_timestamp(self, obj):
        latest = obj.heartbeats.order_by('-timestamp').first()
        return latest.timestamp if latest else None


class DeviceDetailSerializer(serializers.ModelSerializer):
    room_number = serializers.CharField(source='room.room_number', read_only=True)
    room_name = serializers.CharField(source='room.name', read_only=True)
    floor_level = serializers.IntegerField(source='room.floor.level', read_only=True)
    building_code = serializers.CharField(source='room.floor.building.code', read_only=True)
    building_name = serializers.CharField(source='room.floor.building.name', read_only=True)
    channels = RelayChannelSerializer(many=True, read_only=True)
    latest_heartbeat = serializers.SerializerMethodField()
    calculated_status = serializers.SerializerMethodField()

    class Meta:
        model = Device
        fields = [
            'id',
            'name',
            'hardware_id',
            'device_type',
            'status',
            'calculated_status',
            'mac_address',
            'ip_address',
            'firmware_version',
            'automation_enabled',
            'uptime_hours',
            'wifi_rssi',
            'room',
            'room_number',
            'room_name',
            'floor_level',
            'building_code',
            'building_name',
            'channels',
            'latest_heartbeat',
            'last_communication_time',
            'created_at',
        ]
        read_only_fields = ['id', 'created_at', 'last_communication_time']

    def get_calculated_status(self, obj):
        return compute_live_device_status(obj)

    def get_latest_heartbeat(self, obj):
        latest = obj.heartbeats.order_by('-timestamp').first()
        if not latest:
            return None
        return DeviceHeartbeatSerializer(latest).data


def validate_room_assignment(room: Room, exclude_device: Device = None, field_name: str = 'room') -> Room:
    """
    Shared validator enforcing active-room and one-controller-per-room rules.
    """
    if not room.is_active:
        raise serializers.ValidationError("Cannot assign device to an inactive room.")
    qs = Device.objects.filter(room=room)
    if exclude_device is not None:
        qs = qs.exclude(id=exclude_device.id)
    if qs.exists():
        raise serializers.ValidationError(
            f"Room '{room.room_number}' already has an assigned controller. Only one controller per room is permitted."
        )
    return room


class DeviceUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        model = Device
        fields = [
            'id',
            'name',
            'hardware_id',
            'device_type',
            'status',
            'mac_address',
            'ip_address',
            'firmware_version',
            'automation_enabled',
            'uptime_hours',
            'wifi_rssi',
            'room',
            'last_communication_time',
            'created_at',
        ]
        read_only_fields = ['id', 'created_at', 'last_communication_time']

    def validate_hardware_id(self, value):
        qs = Device.objects.filter(hardware_id__iexact=value)
        if self.instance is not None:
            qs = qs.exclude(id=self.instance.id)
        if qs.exists():
            raise serializers.ValidationError(f"Device with Hardware ID '{value}' is already registered.")
        return value

    def validate_room(self, value):
        return validate_room_assignment(value, exclude_device=self.instance)

    def update(self, instance, validated_data):
        new_room = validated_data.get('room')
        if new_room is not None and new_room.id != instance.room_id:
            with transaction.atomic():
                locked_room = Room.objects.select_for_update().get(id=new_room.id)
                try:
                    validate_room_assignment(locked_room, exclude_device=instance)
                except serializers.ValidationError as exc:
                    raise serializers.ValidationError({'room': exc.detail})
                return super().update(instance, validated_data)
        return super().update(instance, validated_data)


class DeviceCreateSerializer(serializers.ModelSerializer):
    channels = serializers.ListField(
        child=serializers.DictField(),
        required=False,
        write_only=True,
        help_text="Optional list of relay channel definitions, e.g. [{'channel_index': 1, 'label': 'Ceiling Lights'}]"
    )

    class Meta:
        model = Device
        fields = [
            'id',
            'name',
            'hardware_id',
            'device_type',
            'room',
            'mac_address',
            'ip_address',
            'firmware_version',
            'automation_enabled',
            'channels',
            'created_at',
        ]
        read_only_fields = ['id', 'created_at']

    def validate_hardware_id(self, value):
        if Device.objects.filter(hardware_id__iexact=value).exists():
            raise serializers.ValidationError(f"Device with Hardware ID '{value}' is already registered.")
        return value

    def validate_room(self, value):
        return validate_room_assignment(value)

    def validate_channels(self, value):
        seen_indices = set()
        for idx, ch in enumerate(value):
            if not isinstance(ch, dict):
                raise serializers.ValidationError(f"Channel definition at index {idx} must be an object.")
            raw_ch_idx = ch.get('channel_index', 1)
            try:
                ch_idx = int(raw_ch_idx)
            except (TypeError, ValueError):
                raise serializers.ValidationError(f"Invalid channel_index '{raw_ch_idx}'. Must be a positive integer.")
            if ch_idx < 1:
                raise serializers.ValidationError(f"channel_index must be >= 1 (got {ch_idx}).")
            if ch_idx in seen_indices:
                raise serializers.ValidationError(f"Duplicate channel_index {ch_idx} in channels payload.")
            seen_indices.add(ch_idx)
        return value

    def create(self, validated_data):
        channels_data = validated_data.pop('channels', [])
        room = validated_data['room']

        with transaction.atomic():
            locked_room = Room.objects.select_for_update().get(id=room.id)
            if Device.objects.filter(room=locked_room).exists():
                raise serializers.ValidationError({
                    'room': f"Room '{locked_room.room_number}' already has an assigned controller. Only one controller per room is permitted."
                })

            device = Device.objects.create(**validated_data)
            for ch in channels_data:
                ch_idx = int(ch.get('channel_index', 1))
                label = str(ch.get('label') or f"Channel {ch_idx}").strip() or f"Channel {ch_idx}"
                RelayChannel.objects.create(
                    device=device,
                    channel_index=ch_idx,
                    label=label,
                    is_on=bool(ch.get('is_on', False)),
                    is_controllable=bool(ch.get('is_controllable', True)),
                    safety_locked=bool(ch.get('safety_locked', False)),
                )
        return device


class AssignRoomSerializer(serializers.Serializer):
    room_id = serializers.IntegerField(required=True)

    def validate_room_id(self, value):
        try:
            room = Room.objects.get(id=value)
        except Room.DoesNotExist:
            raise serializers.ValidationError(f"Room with ID {value} does not exist.")
        device = self.context.get('device')
        return validate_room_assignment(room, exclude_device=device).id


class DeviceCommandSerializer(serializers.Serializer):
    channel_index = serializers.IntegerField(required=True, min_value=1)
    target_state = serializers.BooleanField(required=True)
    reason = serializers.CharField(required=False, allow_blank=True, default='')

    def validate(self, attrs):
        device = self.context.get('device')
        channel_index = attrs['channel_index']
        try:
            channel = device.channels.get(channel_index=channel_index)
        except RelayChannel.DoesNotExist:
            raise serializers.ValidationError({'channel_index': f"Channel #{channel_index} does not exist on device {device.hardware_id}."})

        if not channel.is_controllable:
            raise serializers.ValidationError({'channel_index': f"Channel #{channel_index} is flagged as non-controllable."})

        if channel.safety_locked:
            raise serializers.ValidationError({'channel_index': f"Channel #{channel_index} is safety-locked. Command rejected for physical safety."})

        attrs['channel_instance'] = channel
        return attrs


class DeviceRotateTokenResponseSerializer(serializers.Serializer):
    hardware_id = serializers.CharField()
    auth_token = serializers.CharField(help_text="One-time plaintext secret token for device HTTP authentication.")
    message = serializers.CharField()


class RelayChannelCreateUpdateSerializer(serializers.ModelSerializer):
    channel_index = serializers.IntegerField(required=True, min_value=1)
    label = serializers.CharField(required=True, max_length=128)

    class Meta:
        model = RelayChannel
        fields = [
            'id',
            'channel_index',
            'label',
            'is_on',
            'power_watts',
            'is_controllable',
            'safety_locked',
            'updated_at',
        ]
        read_only_fields = ['id', 'is_on', 'power_watts', 'updated_at']

    def validate_channel_index(self, value):
        device = self.context.get('device')
        if not device:
            return value

        query = device.channels.filter(channel_index=value)
        if self.instance:
            query = query.exclude(id=self.instance.id)

        if query.exists():
            raise serializers.ValidationError(
                f"Relay channel #{value} is already configured on this controller ({device.name})."
            )
        return value


