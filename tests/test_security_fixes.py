import pytest
from django.contrib.auth.models import User
from rest_framework.test import APIClient

from apps.accounts.models import RoleChoices, StaffProfile
from apps.devices.models import Device, DeviceStatusChoices, DeviceTypeChoices
from apps.rooms.models import Room
from apps.sensors.models import Sensor, SensorTypeChoices


@pytest.fixture
def api_client():
    return APIClient()


@pytest.mark.django_db
class TestSecurityRegressionFixes:

    def test_rotate_and_revoke_token_require_admin_staff_profile_or_superuser(self, api_client):
        room = Room.objects.create(name='Sec Room', room_number='SEC-101', is_active=True)
        device = Device.objects.create(
            room=room,
            name='Sec Node',
            hardware_id='ESP32-SEC-01',
            device_type=DeviceTypeChoices.ESP32_NODE,
            status=DeviceStatusChoices.ONLINE,
        )

        # Regular staff user -> 403
        staff_user = User.objects.create_user(username='sec_staff', password='Password123!', is_staff=True)
        StaffProfile.objects.create(user=staff_user, employee_id='EMP-SEC-1', role=RoleChoices.STAFF)
        api_client.force_authenticate(user=staff_user)
        assert api_client.post(f'/api/v1/devices/{device.id}/rotate-token/').status_code == 403
        assert api_client.post(f'/api/v1/devices/{device.id}/revoke-token/').status_code == 403

        # Admin user with StaffProfile.role == ADMIN -> 200
        admin_user = User.objects.create_user(username='sec_admin', password='Password123!', is_staff=True)
        StaffProfile.objects.create(user=admin_user, employee_id='EMP-SEC-2', role=RoleChoices.ADMIN)
        api_client.force_authenticate(user=admin_user)
        rot_resp = api_client.post(f'/api/v1/devices/{device.id}/rotate-token/')
        assert rot_resp.status_code == 200
        assert 'auth_token' in rot_resp.data and len(rot_resp.data['auth_token']) == 64

        rev_resp = api_client.post(f'/api/v1/devices/{device.id}/revoke-token/')
        assert rev_resp.status_code == 200

        # Superuser -> 200
        su = User.objects.create_superuser(username='sec_su', email='su@example.com', password='Password123!')
        api_client.force_authenticate(user=su)
        assert api_client.post(f'/api/v1/devices/{device.id}/rotate-token/').status_code == 200

    def test_sensor_history_invalid_datetime_params_return_400(self, api_client):
        user = User.objects.create_user(username='hist_user', password='Password123!')
        api_client.force_authenticate(user=user)
        room = Room.objects.create(name='Hist Room', room_number='SEC-102', is_active=True)
        device = Device.objects.create(room=room, name='Hist Node', hardware_id='ESP32-SEC-02')
        sensor = Sensor.objects.create(room=room, device=device, sensor_type=SensorTypeChoices.TEMPERATURE, unit_of_measurement='°C')

        assert api_client.get(f'/api/v1/sensors/{sensor.id}/history/?start_time=not-a-date').status_code == 400
        assert api_client.get(f'/api/v1/sensors/{sensor.id}/history/?end_time=bad-iso').status_code == 400
        assert api_client.get(
            f'/api/v1/sensors/{sensor.id}/history/?start_time=2026-12-02T12:00:00Z&end_time=2026-12-01T12:00:00Z'
        ).status_code == 400
        assert api_client.get(
            f'/api/v1/sensors/{sensor.id}/history/?start_time=2026-12-01T00:00:00Z&end_time=2026-12-02T00:00:00Z'
        ).status_code == 200

    def test_energy_analytics_invalid_query_params_return_400(self, api_client):
        user = User.objects.create_user(username='ana_user', password='Password123!')
        api_client.force_authenticate(user=user)

        assert api_client.get('/api/v1/energy/analytics/summary/?building_id=abc').status_code == 400
        assert api_client.get('/api/v1/energy/analytics/summary/?room_id=0').status_code == 400
        assert api_client.get('/api/v1/energy/analytics/summary/?days=0').status_code == 400
        assert api_client.get('/api/v1/energy/analytics/summary/?days=999999').status_code == 400
        assert api_client.get('/api/v1/energy/analytics/buildings/?days=abc').status_code == 400
        assert api_client.get('/api/v1/energy/analytics/buildings/?days=999999').status_code == 400
