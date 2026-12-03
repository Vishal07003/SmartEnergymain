from contextlib import AbstractContextManager
from datetime import timedelta
from typing import cast
import uuid
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework import viewsets, status, filters
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import extend_schema, extend_schema_view, OpenApiParameter, OpenApiResponse

from apps.devices.authentication import DeviceTokenAuthentication, IsAuthenticatedDevice
from apps.devices.models import Device, RelayChannel
from apps.telemetry.models import DeviceHeartbeat
from apps.rooms.models import Room
from apps.devices.serializers import (
    DeviceListSerializer,
    DeviceDetailSerializer,
    DeviceCreateSerializer,
    DeviceUpdateSerializer,
    RelayChannelSerializer,
    RelayChannelCreateUpdateSerializer,
    DeviceHeartbeatSerializer,
    AssignRoomSerializer,
    DeviceCommandSerializer,
    DeviceRotateTokenResponseSerializer,
    compute_live_device_status,
)
from apps.devices.permissions import IsAdminOrReadOnlyStaffDevice, CanDispatchDeviceCommand
from apps.devices.filters import DeviceFilter


def _is_device_admin(user) -> bool:
    """Return True only for active superusers or staff users with ADMIN StaffProfile role."""
    if not user or not user.is_authenticated or not user.is_active:
        return False
    if user.is_superuser:
        return True
    if not user.is_staff:
        return False
    profile = getattr(user, 'staff_profile', None)
    return bool(profile and profile.role == 'ADMIN')


@extend_schema_view(
    list=extend_schema(
        summary="List Campus Devices",
        description="Filter, search, and paginate through institutional ESP32 nodes and smart controllers.",
        parameters=[
            OpenApiParameter('building', int, description='Filter by building ID'),
            OpenApiParameter('building_code', str, description='Filter by building code (e.g. BLD-ST)'),
            OpenApiParameter('floor', int, description='Filter by floor ID'),
            OpenApiParameter('room', int, description='Filter by room ID'),
            OpenApiParameter('device_type', str, description='Filter by device type: ESP32_NODE, RELAY_MODULE, etc.'),
            OpenApiParameter('status', str, description='Filter by configured status: ONLINE, OFFLINE, DEGRADED'),
        ]
    ),
    retrieve=extend_schema(
        summary="Get Device Details",
        description="Retrieve full device telemetry metadata, relay channels, and calculated live heartbeat status."
    ),
    create=extend_schema(
        summary="Register Device",
        description="Register a new ESP32 device with hardware ID validation and optional channel initialization (Admin only)."
    ),
    update=extend_schema(
        summary="Update Device",
        description="Update device settings, firmware version, and Wi-Fi configurations (Admin only)."
    ),
    destroy=extend_schema(
        summary="Deregister Device",
        description="Remove a device from campus inventory (Admin only)."
    ),
)
class DeviceViewSet(viewsets.ModelViewSet):
    queryset = Device.objects.select_related('room__floor__building').prefetch_related('channels', 'heartbeats').all()
    permission_classes = [IsAdminOrReadOnlyStaffDevice]
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_class = DeviceFilter
    search_fields = ['name', 'hardware_id', 'mac_address', 'room__room_number', 'room__name']
    ordering_fields = ['name', 'hardware_id', 'status', 'uptime_hours', 'created_at']
    ordering = ['name']

    def get_serializer_class(self):
        if self.action == 'create':
            return DeviceCreateSerializer
        if self.action in ['update', 'partial_update']:
            return DeviceUpdateSerializer
        if self.action == 'retrieve':
            return DeviceDetailSerializer
        return DeviceListSerializer

    @extend_schema(
        summary="Get Device Heartbeat",
        description="Returns the most recent heartbeat record and connectivity metrics received from the ESP32 node.",
        responses={
            200: DeviceHeartbeatSerializer,
            404: OpenApiResponse(description="No heartbeat records received yet for this device")
        }
    )
    @action(detail=True, methods=['get'], url_path='heartbeat')
    def heartbeat(self, request, pk=None):
        device = self.get_object()
        latest = device.heartbeats.order_by('-timestamp').first()
        if not latest:
            return Response(
                {
                    "device_id": device.id,
                    "hardware_id": device.hardware_id,
                    "calculated_status": "UNKNOWN",
                    "detail": "No heartbeat received yet from physical hardware."
                },
                status=status.HTTP_200_OK
            )
        serializer = DeviceHeartbeatSerializer(latest)
        data = serializer.data
        data['calculated_status'] = compute_live_device_status(device)
        return Response(data, status=status.HTTP_200_OK)

    @extend_schema(
        summary="List Relay Channels",
        description="Returns all controllable and fixed relay channels configured for this device.",
        responses={200: RelayChannelSerializer(many=True)}
    )
    @action(detail=True, methods=['get', 'post'], url_path='channels')
    def channels(self, request, pk=None):
        device = self.get_object()
        if request.method == 'GET':
            serializer = RelayChannelSerializer(device.channels.all(), many=True)
            return Response(serializer.data, status=status.HTTP_200_OK)

        # POST - Add new relay channel to this device
        serializer = RelayChannelCreateUpdateSerializer(
            data=request.data,
            context={'device': device}
        )
        serializer.is_valid(raise_exception=True)
        channel = serializer.save(device=device)
        return Response(RelayChannelSerializer(channel).data, status=status.HTTP_201_CREATED)

    @extend_schema(
        summary="Update or Delete Relay Channel",
        description="Edit appliance label or channel index, or remove a configured relay channel.",
        request=RelayChannelCreateUpdateSerializer,
        responses={
            200: RelayChannelSerializer,
            204: OpenApiResponse(description="Relay channel deleted successfully"),
            400: OpenApiResponse(description="Invalid channel or safety locked"),
            404: OpenApiResponse(description="Channel not found"),
        }
    )
    @action(detail=True, methods=['patch', 'put', 'delete'], url_path=r'channels/(?P<channel_id>\d+)')
    def manage_channel(self, request, pk=None, channel_id=None):
        device = self.get_object()
        try:
            channel = device.channels.get(id=channel_id)
        except RelayChannel.DoesNotExist:
            return Response(
                {"detail": f"Relay channel with ID {channel_id} not found on this device."},
                status=status.HTTP_404_NOT_FOUND
            )

        if request.method == 'DELETE':
            if channel.safety_locked:
                return Response(
                    {"detail": f"Cannot delete '{channel.label}' because it is safety-locked."},
                    status=status.HTTP_400_BAD_REQUEST
                )
            channel.delete()
            return Response(status=status.HTTP_204_NO_CONTENT)

        # PATCH / PUT
        serializer = RelayChannelCreateUpdateSerializer(
            channel,
            data=request.data,
            partial=(request.method == 'PATCH'),
            context={'device': device}
        )
        serializer.is_valid(raise_exception=True)
        updated = serializer.save()
        return Response(RelayChannelSerializer(updated).data, status=status.HTTP_200_OK)


    @extend_schema(
        summary="Get Device Heartbeat History",
        description="Returns historical heartbeat transmissions (up to the last 50 entries) for diagnostics.",
        responses={200: DeviceHeartbeatSerializer(many=True)}
    )
    @action(detail=True, methods=['get'], url_path='history')
    def history(self, request, pk=None):
        device = self.get_object()
        heartbeats = device.heartbeats.order_by('-timestamp')[:50]
        serializer = DeviceHeartbeatSerializer(heartbeats, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        summary="Assign Device to Room",
        description="Change or set the room assignment for this device with strict validation (Admin only).",
        request=AssignRoomSerializer,
        responses={
            200: OpenApiResponse(description="Room assigned successfully"),
            400: OpenApiResponse(description="Invalid room ID or inactive room"),
        }
    )
    @action(detail=True, methods=['patch', 'post'], url_path='assign-room', permission_classes=[IsAdminOrReadOnlyStaffDevice])
    def assign_room(self, request, pk=None):
        device = self.get_object()
        serializer = AssignRoomSerializer(data=request.data, context={'device': device})
        serializer.is_valid(raise_exception=True)

        new_room_id = serializer.validated_data['room_id']
        with cast(AbstractContextManager[None], transaction.atomic()):
            new_room = Room.objects.select_for_update().get(id=new_room_id)
            if Device.objects.filter(room=new_room).exclude(id=device.id).exists():
                raise ValidationError({
                    'room_id': f"Room '{new_room.room_number}' already has an assigned controller. Only one controller per room is permitted."
                })
            old_room = device.room
            device.room = new_room
            device.save(update_fields=['room'])

        return Response({
            "detail": f"Device '{device.name}' successfully reassigned to Room {new_room.room_number}.",
            "previous_room": old_room.room_number if old_room else None,
            "new_room": new_room.room_number,
            "new_room_id": new_room.id
        }, status=status.HTTP_200_OK)

    @extend_schema(
        summary="Issue Relay Command",
        description="Validate and queue a relay ON/OFF command. Does NOT return premature execution success without real hardware acknowledgment.",
        request=DeviceCommandSerializer,
        responses={
            202: OpenApiResponse(description="Command accepted and queued; awaiting ESP32 hardware execution"),
            400: OpenApiResponse(description="Invalid channel or safety locked"),
        }
    )
    @action(detail=True, methods=['post'], url_path='commands', permission_classes=[CanDispatchDeviceCommand])
    def commands(self, request, pk=None):
        from apps.automation.services import AutomationExecutionEngine

        device = self.get_object()
        serializer = DeviceCommandSerializer(data=request.data, context={'device': device})
        serializer.is_valid(raise_exception=True)

        channel = serializer.validated_data['channel_instance']
        target_state = serializer.validated_data['target_state']
        reason = serializer.validated_data.get('reason', '')

        result = AutomationExecutionEngine.dispatch_manual_command(
            device=device,
            channel=channel,
            target_state=target_state,
            user=request.user,
            reason=reason,
        )
        return Response(result, status=status.HTTP_202_ACCEPTED)

    @extend_schema(
        summary="Rotate Device Auth Token",
        description="Generates, hashes and stores a new unique secret token for this device. Returns the raw secret once for device flashing/configuration (Admin only).",
        responses={
            200: DeviceRotateTokenResponseSerializer,
            403: OpenApiResponse(description="Admin permission required"),
        }
    )
    @action(detail=True, methods=['post'], url_path='rotate-token')
    def rotate_token(self, request, pk=None):
        if not _is_device_admin(request.user):
            return Response({"detail": "Admin privileges required to rotate device credentials."}, status=status.HTTP_403_FORBIDDEN)
        device = self.get_object()
        raw_token = device.rotate_auth_token()
        return Response({
            "hardware_id": device.hardware_id,
            "auth_token": raw_token,
            "message": "Store this auth_token in device secure storage (NVS/Flash). It will not be shown again."
        }, status=status.HTTP_200_OK)

    @extend_schema(
        summary="Revoke Device Auth Token",
        description="Revokes device authentication credentials immediately blocking device HTTP ingestion (Admin only).",
        responses={
            200: OpenApiResponse(description="Credentials revoked"),
            403: OpenApiResponse(description="Admin permission required"),
        }
    )
    @action(detail=True, methods=['post'], url_path='revoke-token')
    def revoke_token(self, request, pk=None):
        if not _is_device_admin(request.user):
            return Response({"detail": "Admin privileges required to revoke device credentials."}, status=status.HTTP_403_FORBIDDEN)
        device = self.get_object()
        device.revoke_auth_token()
        return Response({
            "hardware_id": device.hardware_id,
            "message": "Device authentication credentials revoked successfully."
        }, status=status.HTTP_200_OK)

    @extend_schema(
        summary="Synchronize Device Relay State (ESP32 Reboot Sync)",
        description=(
            "Device-authenticated read-only state synchronization endpoint for ESP32 boot/reconnect. "
            "Expires stale commands and returns reported_state, desired_state, and pending_command_id "
            "per relay channel without acknowledging commands."
        ),
        responses={
            200: OpenApiResponse(description="Device relay state synchronization payload"),
            401: OpenApiResponse(description="Missing or invalid device credentials"),
        }
    )
    @action(
        detail=False,
        methods=['get'],
        url_path='sync',
        authentication_classes=[DeviceTokenAuthentication],
        permission_classes=[IsAuthenticatedDevice],
    )
    def sync(self, request):
        from apps.automation.models import DeviceCommand, CommandStatusChoices

        device = request.auth
        now = timezone.now()
        expiry_seconds = max(1, int(getattr(settings, 'DEVICE_COMMAND_EXPIRY_SECONDS', 300)))
        expiry_cutoff = now - timedelta(seconds=expiry_seconds)

        with cast(AbstractContextManager[None], transaction.atomic()):
            # Expire stale unacknowledged commands so rebooting devices never execute stale commands
            DeviceCommand.objects.filter(
                device_id=device.id,
                status__in=[CommandStatusChoices.QUEUED, CommandStatusChoices.SENT],
                created_at__lte=expiry_cutoff,
            ).update(
                status=CommandStatusChoices.EXPIRED,
                failure_reason='Command expired before hardware acknowledgement.',
                updated_at=now,
            )

            channels = list(RelayChannel.objects.filter(device=device).order_by('channel_index'))
            active_commands = list(
                DeviceCommand.objects.filter(
                    device_id=device.id,
                    status__in=[CommandStatusChoices.QUEUED, CommandStatusChoices.SENT],
                    created_at__gt=expiry_cutoff,
                ).order_by('created_at', 'id')
            )
            acked_channel_ids = set(
                DeviceCommand.objects.filter(
                    device_id=device.id,
                    hardware_ack_at__isnull=False,
                ).values_list('channel_id', flat=True)
            )

        # Deterministic: if multiple non-expired pending commands exist for a channel,
        # the latest queued/sent command determines desired_state and pending_command_id.
        latest_pending_by_channel: dict[int, DeviceCommand] = {}
        for cmd in active_commands:
            latest_pending_by_channel[cmd.channel_id] = cmd

        channel_items = []
        for ch in channels:
            reported_known = ch.id in acked_channel_ids
            reported_state = ch.is_on if reported_known else None
            pending_cmd = latest_pending_by_channel.get(ch.id)

            if pending_cmd is not None:
                desired_state = pending_cmd.target_state
                has_pending = True
                pending_command_id = str(pending_cmd.command_id)
            else:
                desired_state = ch.is_on if reported_known else None
                has_pending = False
                pending_command_id = None

            channel_items.append({
                "channel_index": ch.channel_index,
                "label": ch.label,
                "reported_state": reported_state,
                "desired_state": desired_state,
                "has_pending_command": has_pending,
                "pending_command_id": pending_command_id,
                "is_controllable": ch.is_controllable,
                "safety_locked": ch.safety_locked,
            })

        return Response({
            "device_hardware_id": device.hardware_id,
            "room_number": device.room.room_number if device.room else None,
            "server_timestamp": now.isoformat(),
            "channels": channel_items,
        }, status=status.HTTP_200_OK)

