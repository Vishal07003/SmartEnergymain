from contextlib import AbstractContextManager
from datetime import timedelta
from typing import cast
import uuid
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import viewsets, status, filters
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.decorators import action
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import extend_schema, extend_schema_view, OpenApiResponse

from apps.automation.models import (
    AutomationRule,
    AutomationLog,
    DeviceCommand,
    CommandStatusChoices,
    CommandSourceChoices,
)
from apps.devices.models import Device, RelayChannel
from apps.automation.serializers import (
    AutomationRuleSerializer,
    DeviceCommandSerializer,
    ManualControlSerializer,
    CommandAcknowledgeSerializer,
    AutomationLogSerializer,
    AutomationEvaluateResponseSerializer,
    PendingDeviceCommandListSerializer,
)
from apps.automation.permissions import (
    IsAdminOrStaffAutomationAccess,
    CanDispatchManualControl,
)
from apps.devices.authentication import DeviceTokenAuthentication, IsAuthenticatedDevice
from apps.automation.filters import (
    AutomationRuleFilter,
    DeviceCommandFilter,
    AutomationLogFilter,
)
from apps.automation.services import AutomationExecutionEngine

@extend_schema_view(
    list=extend_schema(summary="List Automation Rules", description="View all institutional automation rules across campus rooms and devices."),
    retrieve=extend_schema(summary="Get Automation Rule", description="Retrieve specific automation rule details and configuration."),
    create=extend_schema(summary="Create Automation Rule", description="Create an automated vacancy or energy threshold rule (Admin only)."),
    update=extend_schema(summary="Update Automation Rule", description="Modify condition, threshold, or target device (Admin only)."),
    destroy=extend_schema(summary="Delete Automation Rule", description="Remove an automation rule (Admin only)."),
)
class AutomationRuleViewSet(viewsets.ModelViewSet):
    queryset = AutomationRule.objects.select_related('room__floor__building', 'device', 'channel').all()
    serializer_class = AutomationRuleSerializer
    permission_classes = [IsAdminOrStaffAutomationAccess]
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_class = AutomationRuleFilter
    search_fields = ['name', 'description', 'room__room_number', 'device__hardware_id']
    ordering_fields = ['name', 'condition_type', 'threshold_value', 'created_at']
    ordering = ['room', 'name']


@extend_schema_view(
    list=extend_schema(summary="List Device Commands", description="Audit history and queue status of dispatched device control commands."),
    retrieve=extend_schema(summary="Get Command Details", description="View specific command execution state and hardware acknowledgment."),
)
class DeviceCommandViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = DeviceCommand.objects.select_related('device', 'channel', 'issued_by', 'rule').all()
    serializer_class = DeviceCommandSerializer
    permission_classes = [IsAdminOrStaffAutomationAccess]
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter]
    filterset_class = DeviceCommandFilter
    ordering_fields = ['created_at', 'status']
    ordering = ['-created_at']

    @extend_schema(
        summary="Poll Pending Device Commands (ESP32)",
        description=(
            "Device-authenticated polling endpoint for ESP32 nodes. Returns QUEUED commands "
            "owned by the authenticated device in FIFO order and atomically transitions them to SENT "
            "to prevent duplicate execution on retries or concurrent polls."
        ),
        responses={
            200: PendingDeviceCommandListSerializer,
            401: OpenApiResponse(description="Missing or invalid device credentials"),
        }
    )
    @action(
        detail=False,
        methods=['get'],
        url_path='pending',
        authentication_classes=[DeviceTokenAuthentication],
        permission_classes=[IsAuthenticatedDevice],
    )
    def pending(self, request):
        raw_limit = request.query_params.get('limit')
        if raw_limit is None or raw_limit == '':
            limit = 20
        else:
            try:
                limit = int(raw_limit)
            except (TypeError, ValueError):
                return Response(
                    {"detail": "Invalid 'limit' parameter. Must be an integer between 1 and 50."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if limit < 1 or limit > 50:
                return Response(
                    {"detail": "Invalid 'limit' parameter. Must be between 1 and 50."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        device = request.auth
        now = timezone.now()
        lease_seconds = max(1, int(getattr(settings, 'DEVICE_COMMAND_DELIVERY_LEASE_SECONDS', 30)))
        expiry_seconds = max(lease_seconds, int(getattr(settings, 'DEVICE_COMMAND_EXPIRY_SECONDS', 300)))
        lease_cutoff = now - timedelta(seconds=lease_seconds)
        expiry_cutoff = now - timedelta(seconds=expiry_seconds)

        with cast(AbstractContextManager[None], transaction.atomic()):
            # Expire stale unacknowledged commands so old commands are never silently executed
            DeviceCommand.objects.filter(
                device_id=device.id,
                status__in=[CommandStatusChoices.QUEUED, CommandStatusChoices.SENT],
                created_at__lte=expiry_cutoff,
            ).update(
                status=CommandStatusChoices.EXPIRED,
                failure_reason='Command expired before hardware acknowledgement.',
                updated_at=now,
            )

            eligible_commands = list(
                DeviceCommand.objects.select_for_update(skip_locked=True)
                .select_related('channel')
                .filter(
                    device_id=device.id,
                    created_at__gt=expiry_cutoff,
                )
                .filter(
                    Q(status=CommandStatusChoices.QUEUED)
                    | Q(status=CommandStatusChoices.SENT, updated_at__lte=lease_cutoff)
                )
                .order_by('created_at', 'id')[:limit]
            )

            if eligible_commands:
                command_pks = [cmd.pk for cmd in eligible_commands]
                DeviceCommand.objects.filter(pk__in=command_pks).update(
                    status=CommandStatusChoices.SENT,
                    updated_at=now,
                )

        items = [
            {
                "command_id": cmd.command_id,
                "channel_index": cmd.channel.channel_index,
                "channel_label": cmd.channel.label,
                "target_state": cmd.target_state,
                "action": "ON" if cmd.target_state else "OFF",
                "source": cmd.source,
                "status": CommandStatusChoices.SENT,
                "created_at": cmd.created_at,
            }
            for cmd in eligible_commands
        ]

        serializer = PendingDeviceCommandListSerializer({
            "device_hardware_id": device.hardware_id,
            "count": len(items),
            "commands": items,
        })
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        summary="Acknowledge Device Command Execution",
        description="Records incoming hardware acknowledgment packet from ESP32 node. Updates physical channel reported state.",
        request=CommandAcknowledgeSerializer,
        responses={
            200: OpenApiResponse(description="Hardware acknowledgment recorded"),
            404: OpenApiResponse(description="Command not found"),
        }
    )
    @action(
        detail=False,
        methods=['post'],
        url_path='acknowledge',
        authentication_classes=[DeviceTokenAuthentication],
        permission_classes=[IsAuthenticatedDevice],
    )
    def acknowledge(self, request):
        serializer = CommandAcknowledgeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        cmd_id = serializer.validated_data['command_id']
        reported_state = serializer.validated_data['reported_state']
        notes = serializer.validated_data.get('hardware_notes', '')

        terminal_statuses = {
            CommandStatusChoices.ACKNOWLEDGED,
            CommandStatusChoices.FAILED,
            CommandStatusChoices.EXPIRED,
        }

        with cast(AbstractContextManager[None], transaction.atomic()):
            try:
                command = (
                    DeviceCommand.objects.select_for_update()
                    .select_related('device', 'channel')
                    .get(command_id=cmd_id)
                )
            except DeviceCommand.DoesNotExist:
                return Response({"detail": f"Command '{cmd_id}' not found."}, status=status.HTTP_404_NOT_FOUND)

            if command.device_id != request.auth.id:
                return Response(
                    {"detail": "Authenticated device is not authorized to acknowledge commands for another device."},
                    status=status.HTTP_403_FORBIDDEN,
                )

            if command.status in terminal_statuses:
                return Response(
                    {
                        "detail": f"Command '{cmd_id}' is already in terminal state '{command.status}' and cannot be re-acknowledged.",
                        "command_id": command.command_id,
                        "status": command.status,
                    },
                    status=status.HTTP_409_CONFLICT,
                )

            now = timezone.now()
            expiry_seconds = max(1, int(getattr(settings, 'DEVICE_COMMAND_EXPIRY_SECONDS', 300)))
            if command.created_at <= now - timedelta(seconds=expiry_seconds):
                command.status = CommandStatusChoices.EXPIRED
                command.failure_reason = 'Command expired before hardware acknowledgement.'
                command.save(update_fields=['status', 'failure_reason', 'updated_at'])
                return Response(
                    {
                        "detail": f"Command '{cmd_id}' has expired and cannot be acknowledged.",
                        "command_id": command.command_id,
                        "status": command.status,
                    },
                    status=status.HTTP_409_CONFLICT,
                )

            channel = RelayChannel.objects.select_for_update().get(id=command.channel_id)

            command.hardware_ack_at = now
            payload = dict(command.payload or {})
            payload['hardware_ack_notes'] = notes
            payload['reported_state'] = 'ON' if reported_state else 'OFF'
            command.payload = payload

            # Update channel's reported state to match what hardware actually reported
            channel.is_on = reported_state
            channel.save(update_fields=['is_on', 'updated_at'])

            if reported_state == command.target_state:
                command.status = CommandStatusChoices.ACKNOWLEDGED
                command.save(update_fields=['status', 'hardware_ack_at', 'payload', 'updated_at'])
                return Response({
                    "status": "ACKNOWLEDGED",
                    "command_id": command.command_id,
                    "device_hardware_id": command.device.hardware_id,
                    "channel_index": channel.channel_index,
                    "confirmed_relay_state": "ON" if channel.is_on else "OFF",
                    "ack_timestamp": command.hardware_ack_at.isoformat()
                }, status=status.HTTP_200_OK)

            # Hardware reported a state that differs from requested target_state
            expected_str = 'ON' if command.target_state else 'OFF'
            reported_str = 'ON' if reported_state else 'OFF'
            command.status = CommandStatusChoices.FAILED
            command.failure_reason = (
                f"Hardware reported state {reported_str} does not match requested target state {expected_str}."
                + (f" {notes}" if notes else "")
            )
            command.save(update_fields=['status', 'failure_reason', 'hardware_ack_at', 'payload', 'updated_at'])
            return Response({
                "status": "FAILED",
                "command_id": command.command_id,
                "device_hardware_id": command.device.hardware_id,
                "channel_index": channel.channel_index,
                "confirmed_relay_state": reported_str,
                "failure_reason": command.failure_reason,
                "ack_timestamp": command.hardware_ack_at.isoformat()
            }, status=status.HTTP_200_OK)


class ManualDeviceControlView(APIView):
    """
    Issue validated manual ON/OFF command to an appliance or relay channel.
    """
    permission_classes = [CanDispatchManualControl]
    serializer_class = ManualControlSerializer

    @extend_schema(
        summary="Manual Device Control",
        description="Dispatch manual ON/OFF request for a device relay channel. Queues command and awaits hardware ACK.",
        request=ManualControlSerializer,
        responses={
            202: OpenApiResponse(description="Command queued for device"),
            400: OpenApiResponse(description="Validation error or safety locked"),
        }
    )
    def post(self, request):
        serializer = self.serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)

        device = serializer.validated_data['device_instance']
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


@extend_schema_view(
    list=extend_schema(summary="List Automation Logs", description="Audit trail of rule evaluations, skipped triggers, and queued actions."),
    retrieve=extend_schema(summary="Get Automation Log Details", description="View specific automation execution record.")
)
class AutomationLogViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = AutomationLog.objects.select_related('rule', 'device', 'room', 'command').all()
    serializer_class = AutomationLogSerializer
    permission_classes = [IsAdminOrStaffAutomationAccess]
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter]
    filterset_class = AutomationLogFilter
    ordering_fields = ['timestamp', 'execution_result']
    ordering = ['-timestamp']


class AutomationEvaluateTriggerView(APIView):
    """
    On-demand evaluation trigger for testing and periodic workers.
    """
    permission_classes = [CanDispatchManualControl]
    serializer_class = AutomationEvaluateResponseSerializer

    @extend_schema(
        summary="Evaluate Automation Rules",
        description="Executes rule-based automation engine cycle across all campus rooms and active devices.",
        responses={200: AutomationEvaluateResponseSerializer}
    )
    def post(self, request):
        logs = AutomationExecutionEngine.evaluate_all_rules()
        commands_count = sum(1 for log in logs if log.execution_result == 'COMMAND_QUEUED')

        return Response({
            "status": "CYCLE_COMPLETED",
            "rules_evaluated": AutomationRule.objects.filter(is_enabled=True).count(),
            "commands_generated": commands_count,
            "logs_created": len(logs)
        }, status=status.HTTP_200_OK)
