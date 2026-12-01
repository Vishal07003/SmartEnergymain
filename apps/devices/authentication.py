from rest_framework import authentication, permissions, exceptions
from apps.devices.models import Device


class DevicePrincipal:
    """
    Lightweight authenticated principal representing an authenticated ESP32/IoT device.
    """
    def __init__(self, device: Device):
        self.device = device
        self.id = device.id
        self.hardware_id = device.hardware_id
        self.username = device.hardware_id
        self.is_authenticated = True
        self.is_active = True
        self.is_staff = False
        self.is_superuser = False

    def get_username(self) -> str:
        return self.username

    def __str__(self):
        return f"Device({self.hardware_id})"


class DeviceTokenAuthentication(authentication.BaseAuthentication):
    """
    Authenticates hardware-facing ingestion and command-ACK requests using
    the device's hardware ID and raw device token verified against Device.auth_token_hash.

    Accepted headers:
    - X-Device-Token: <raw_token>  (or Authorization: Device <raw_token>)
    - X-Device-ID: <hardware_id>    (falls back to request.data['device_hardware_id'] if header omitted)

    User JWT tokens (Authorization: Bearer ...) are intentionally ignored so normal
    user sessions cannot substitute for hardware device credentials.
    """
    keyword = 'Device'

    def authenticate(self, request):
        raw_token = request.headers.get('X-Device-Token', '').strip()

        if not raw_token:
            auth_header = authentication.get_authorization_header(request).decode('utf-8', errors='ignore').strip()
            if auth_header:
                parts = auth_header.split(None, 1)
                if len(parts) == 2 and parts[0].lower() == self.keyword.lower():
                    raw_token = parts[1].strip()

        if not raw_token:
            return None

        hw_id = request.headers.get('X-Device-ID', '').strip()
        if not hw_id and isinstance(request.data, dict):
            hw_id = str(request.data.get('device_hardware_id') or '').strip()

        if not hw_id:
            raise exceptions.AuthenticationFailed('Device hardware ID is required for device authentication.')

        device = Device.objects.select_related('room').filter(hardware_id=hw_id).first()
        if not device or not device.verify_auth_token(raw_token):
            raise exceptions.AuthenticationFailed('Invalid or revoked device credentials.')

        request.device = device
        return (DevicePrincipal(device), device)

    def authenticate_header(self, request):
        return self.keyword


class IsAuthenticatedDevice(permissions.BasePermission):
    """
    Requires the request to be authenticated as a valid registered Device.
    Rejects anonymous users and normal user JWT sessions.
    """
    message = 'Valid device authentication credentials are required.'

    def has_permission(self, request, view):
        return bool(isinstance(getattr(request, 'auth', None), Device))
