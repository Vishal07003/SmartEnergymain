from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from typing import cast

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.devices.models import (
    Device,
    DeviceStatusChoices,
    DeviceTypeChoices,
    RelayChannel,
)
from apps.rooms.models import Room, RoomTypeChoices


EXPECTED_ROOM_NUMBER = 'ROOM101'
EXPECTED_ROOM_NAME = 'Room 101'
EXPECTED_HARDWARE_ID = 'ROOM101-ESP32'
EXPECTED_DEVICE_NAME = 'Room 101 ESP32'
EXPECTED_CHANNELS = {
    1: 'Light',
    2: 'Fan',
}
CONFIRMATION_PHRASE = 'PROVISION ROOM101'


@dataclass
class ProvisionInspection:
    room: Room | None = None
    device: Device | None = None
    channels: dict[int, RelayChannel] = field(default_factory=dict)
    extra_channels: list[RelayChannel] = field(default_factory=list)
    room_status: str = 'WOULD CREATE'
    device_status: str = 'WOULD CREATE'
    channel_statuses: dict[int, str] = field(default_factory=lambda: {1: 'WOULD CREATE', 2: 'WOULD CREATE'})
    token_status: str = 'ABSENT'
    conflicts: list[str] = field(default_factory=list)

    @property
    def is_blocked(self) -> bool:
        return bool(self.conflicts)

    @property
    def needs_creation(self) -> bool:
        return (
            self.room_status == 'WOULD CREATE'
            or self.device_status == 'WOULD CREATE'
            or any(status == 'WOULD CREATE' for status in self.channel_statuses.values())
        )


def inspect_room101_state() -> ProvisionInspection:
    """
    Inspect current database state for standalone ROOM101, ROOM101-ESP32, and
    RelayChannels 1 (Light) & 2 (Fan) without performing any writes.
    """
    result = ProvisionInspection()

    room = Room.objects.filter(room_number=EXPECTED_ROOM_NUMBER).first()
    result.room = room
    if room is None:
        result.room_status = 'WOULD CREATE'
    else:
        room_conflicts = []
        if room.floor_id is not None:
            room_conflicts.append(
                f"Room '{EXPECTED_ROOM_NUMBER}' has floor_id={room.floor_id}; expected NULL (standalone)."
            )
        if room.room_type != RoomTypeChoices.CLASSROOM:
            room_conflicts.append(
                f"Room '{EXPECTED_ROOM_NUMBER}' has room_type='{room.room_type}'; expected '{RoomTypeChoices.CLASSROOM}'."
            )
        if not room.is_active:
            room_conflicts.append(
                f"Room '{EXPECTED_ROOM_NUMBER}' has is_active=False; expected True."
            )
        if room_conflicts:
            result.room_status = 'CONFLICT'
            result.conflicts.extend(room_conflicts)
        else:
            result.room_status = 'EXISTS'

    device = Device.objects.select_related('room').filter(hardware_id=EXPECTED_HARDWARE_ID).first()
    result.device = device
    if device is None:
        result.device_status = 'WOULD CREATE'
        result.token_status = 'ABSENT'
        result.channel_statuses = {1: 'WOULD CREATE', 2: 'WOULD CREATE'}
        return result

    result.token_status = 'PRESENT' if device.auth_token_hash else 'ABSENT'

    device_conflicts = []
    if room is None or device.room_id != room.id:
        actual_room = device.room.room_number if device.room else 'None'
        device_conflicts.append(
            f"Device '{EXPECTED_HARDWARE_ID}' belongs to room '{actual_room}'; expected '{EXPECTED_ROOM_NUMBER}'."
        )
    if device.device_type != DeviceTypeChoices.ESP32_NODE:
        device_conflicts.append(
            f"Device '{EXPECTED_HARDWARE_ID}' has device_type='{device.device_type}'; expected '{DeviceTypeChoices.ESP32_NODE}'."
        )
    if not device.automation_enabled:
        device_conflicts.append(
            f"Device '{EXPECTED_HARDWARE_ID}' has automation_enabled=False; expected True."
        )

    if device_conflicts:
        result.device_status = 'CONFLICT'
        result.conflicts.extend(device_conflicts)
    else:
        result.device_status = 'EXISTS'

    existing_channels = list(RelayChannel.objects.filter(device=device).order_by('channel_index'))
    for ch in existing_channels:
        if ch.channel_index in EXPECTED_CHANNELS:
            result.channels[ch.channel_index] = ch
        else:
            result.extra_channels.append(ch)
            result.conflicts.append(
                f"Unexpected extra relay channel #{ch.channel_index} ('{ch.label}') on '{EXPECTED_HARDWARE_ID}'."
            )

    for idx, expected_label in EXPECTED_CHANNELS.items():
        ch = result.channels.get(idx)
        if ch is None:
            result.channel_statuses[idx] = 'WOULD CREATE'
            continue

        ch_conflicts = []
        if ch.label != expected_label:
            ch_conflicts.append(
                f"Channel {idx} has label='{ch.label}'; expected '{expected_label}'."
            )
        if not ch.is_controllable:
            ch_conflicts.append(
                f"Channel {idx} ('{ch.label}') has is_controllable=False; expected True."
            )
        if ch.safety_locked:
            ch_conflicts.append(
                f"Channel {idx} ('{ch.label}') has safety_locked=True; expected False."
            )

        if ch_conflicts:
            result.channel_statuses[idx] = 'CONFLICT'
            result.conflicts.extend(ch_conflicts)
        else:
            result.channel_statuses[idx] = 'EXISTS'

    return result


class Command(BaseCommand):
    help = (
        'Safely inspect (--dry-run) or execute (--execute) idempotent provisioning for '
        'standalone ROOM101, ROOM101-ESP32, and RelayChannels 1 (Light) & 2 (Fan). '
        'Never generates, rotates, or revokes device tokens.'
    )

    def add_arguments(self, parser):
        mode_group = parser.add_mutually_exclusive_group(required=True)
        mode_group.add_argument(
            '--dry-run',
            action='store_true',
            help='Inspect database state and report planned actions without writing anything.',
        )
        mode_group.add_argument(
            '--execute',
            action='store_true',
            help='Provision missing ROOM101 records atomically after explicit interactive confirmation.',
        )

    def _print_report(self, inspection: ProvisionInspection) -> None:
        self.stdout.write('=== ROOM101 Provisioning Report ===')
        self.stdout.write(f'Room ({EXPECTED_ROOM_NUMBER}): {inspection.room_status}')
        self.stdout.write(f'Device ({EXPECTED_HARDWARE_ID}): {inspection.device_status}')
        self.stdout.write(f'Channel 1 (Light): {inspection.channel_statuses[1]}')
        self.stdout.write(f'Channel 2 (Fan): {inspection.channel_statuses[2]}')
        self.stdout.write(f'Existing token: {inspection.token_status}')

        if inspection.conflicts:
            self.stdout.write('Conflicts detected:')
            for conflict in inspection.conflicts:
                self.stdout.write(f'  - {conflict}')

        final_result = 'BLOCKED' if inspection.is_blocked else 'READY'
        self.stdout.write(f'Final result: {final_result}')

    def handle(self, *args, **options):
        dry_run = options['dry_run']
        execute = options['execute']

        inspection = inspect_room101_state()
        self._print_report(inspection)

        if dry_run:
            if inspection.is_blocked:
                raise CommandError('Dry-run blocked due to configuration conflicts. No changes made.')
            return

        if execute:
            if inspection.is_blocked:
                raise CommandError('Provisioning aborted: configuration conflicts detected. No changes made.')

            if not inspection.needs_creation:
                self.stdout.write('All target records already exist. No database writes needed.')
                return

            confirmation = input(f"Type '{CONFIRMATION_PHRASE}' to confirm provisioning: ").strip()
            if confirmation != CONFIRMATION_PHRASE:
                raise CommandError('Provisioning aborted by operator. No database changes made.')

            created_records: list[str] = []
            with cast(AbstractContextManager[None], transaction.atomic()):
                rechecked = inspect_room101_state()
                if rechecked.is_blocked:
                    raise CommandError('Provisioning aborted on pre-write recheck: conflicts detected.')

                room = rechecked.room
                if room is None:
                    room = Room.objects.create(
                        room_number=EXPECTED_ROOM_NUMBER,
                        name=EXPECTED_ROOM_NAME,
                        floor=None,
                        room_type=RoomTypeChoices.CLASSROOM,
                        is_active=True,
                    )
                    created_records.append(f'Room({room.room_number}, id={room.id})')

                device = rechecked.device
                if device is None:
                    device = Device.objects.create(
                        room=room,
                        hardware_id=EXPECTED_HARDWARE_ID,
                        name=EXPECTED_DEVICE_NAME,
                        device_type=DeviceTypeChoices.ESP32_NODE,
                        status=DeviceStatusChoices.OFFLINE,
                        automation_enabled=True,
                    )
                    created_records.append(f'Device({device.hardware_id}, id={device.id})')

                for idx, label in EXPECTED_CHANNELS.items():
                    if idx not in rechecked.channels:
                        ch = RelayChannel.objects.create(
                            device=device,
                            channel_index=idx,
                            label=label,
                            is_on=False,
                            power_watts=0.0,
                            is_controllable=True,
                            safety_locked=False,
                        )
                        created_records.append(f'RelayChannel({idx}:{label}, id={ch.id})')

            self.stdout.write('Provisioning completed successfully.')
            if created_records:
                self.stdout.write('Created records:')
                for rec in created_records:
                    self.stdout.write(f'  - {rec}')
            else:
                self.stdout.write('Created records: none (idempotent no-op).')
