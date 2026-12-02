from contextlib import AbstractContextManager
from typing import cast

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.devices.models import Device
from apps.rooms.models import Room
from apps.sensors.models import Sensor, SensorTypeChoices


DEFAULT_UNITS = {
    SensorTypeChoices.PIR_MOTION: 'motion',
    SensorTypeChoices.TEMPERATURE: '°C',
    SensorTypeChoices.HUMIDITY: '%',
    SensorTypeChoices.AMBIENT_LIGHT: 'lux',
    SensorTypeChoices.SOUND_ACOUSTIC: 'dB',
    SensorTypeChoices.CURRENT_POWER: 'W',
}
CONFIRMATION_PHRASE = 'PROVISION ROOM101 SENSORS'


class Command(BaseCommand):
    help = (
        'Safely inspect (--dry-run) or provision (--execute) approved Sensor records '
        'for ROOM101 and ROOM101-ESP32 without fabricating readings or assuming GPIO mappings.'
    )

    def add_arguments(self, parser):
        mode_group = parser.add_mutually_exclusive_group(required=True)
        mode_group.add_argument('--dry-run', action='store_true', help='Inspect sensor state without writing.')
        mode_group.add_argument('--execute', action='store_true', help='Create missing approved sensors atomically.')
        parser.add_argument(
            '--sensor-types',
            nargs='+',
            required=True,
            choices=[c[0] for c in SensorTypeChoices.choices],
            help='Explicitly approved SensorTypeChoices to provision for ROOM101-ESP32.',
        )
        parser.add_argument(
            '--sensor-model',
            default='Unassigned',
            help='Hardware sensor model label once finalized.',
        )

    def _inspect(self, sensor_types: list[str]):
        room = Room.objects.filter(room_number='ROOM101').first()
        device = Device.objects.select_related('room').filter(hardware_id='ROOM101-ESP32').first()
        conflicts: list[str] = []

        if room is None:
            conflicts.append("Room 'ROOM101' does not exist.")
        if device is None:
            conflicts.append("Device 'ROOM101-ESP32' does not exist.")
        elif room is not None and device.room_id != room.id:
            conflicts.append("Device 'ROOM101-ESP32' is not linked to 'ROOM101'.")

        existing = {}
        if room and device:
            for s in Sensor.objects.filter(room=room, device=device, sensor_type__in=sensor_types):
                existing[s.sensor_type] = s

        return room, device, existing, conflicts

    def handle(self, *args, **options):
        sensor_types = list(dict.fromkeys(options['sensor_types']))
        sensor_model = options['sensor_model']
        room, device, existing, conflicts = self._inspect(sensor_types)

        self.stdout.write('=== ROOM101 Sensor Provisioning Report ===')
        for st in sensor_types:
            status_label = 'EXISTS' if st in existing else ('CONFLICT' if conflicts else 'WOULD CREATE')
            self.stdout.write(f'Sensor ({st}): {status_label}')

        if conflicts:
            for c in conflicts:
                self.stdout.write(f'  - {c}')
            raise CommandError('Sensor provisioning blocked due to missing or conflicting ROOM101/device records.')

        if options['dry_run']:
            self.stdout.write('Final result: READY')
            return

        missing = [st for st in sensor_types if st not in existing]
        if not missing:
            self.stdout.write('All requested sensors already exist. No database writes needed.')
            return

        confirmation = input(f"Type '{CONFIRMATION_PHRASE}' to confirm sensor provisioning: ").strip()
        if confirmation != CONFIRMATION_PHRASE:
            raise CommandError('Sensor provisioning aborted by operator.')

        created: list[str] = []
        with cast(AbstractContextManager[None], transaction.atomic()):
            room, device, existing, conflicts = self._inspect(sensor_types)
            if conflicts or room is None or device is None:
                raise CommandError('Sensor provisioning aborted on pre-write recheck.')
            for st in sensor_types:
                if st not in existing:
                    s = Sensor.objects.create(
                        room=room,
                        device=device,
                        sensor_type=st,
                        sensor_model=sensor_model,
                        unit_of_measurement=DEFAULT_UNITS.get(st, ''),
                        is_active=True,
                    )
                    created.append(f'Sensor({s.sensor_type}, id={s.id})')

        self.stdout.write('Sensor provisioning completed successfully.')
        for item in created:
            self.stdout.write(f'  - {item}')
