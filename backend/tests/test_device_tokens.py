from datetime import datetime, timezone
import jwt
import pytest
from app.config import get_settings
from app.models import AttendanceDevice
from app.security import create_device_access_token, decode_token


def test_device_token_default_lifetime():
    """Verify device access token lifetime defaults to 365 days (31,536,000 seconds)."""
    settings = get_settings()
    assert settings.device_token_days == 365

    dev = AttendanceDevice(
        id="dev-test-12345",
        organization_id="org-test-uuid",
        name="Test Kiosk",
    )
    token = create_device_access_token(dev)
    assert isinstance(token, str)

    # Decode without verification to inspect raw claims
    unverified = jwt.decode(token, options={"verify_signature": False})
    assert unverified["sub"] == "dev-test-12345"
    assert unverified["org"] == "org-test-uuid"
    assert unverified["role"] == "ATTENDANCE_DEVICE"
    assert unverified["type"] == "device_access"

    issued_at = unverified["iat"]
    expires_at = unverified["exp"]
    lifetime_seconds = expires_at - issued_at

    expected_seconds = 365 * 24 * 3600
    # Allow 5 seconds jitter for clock skew during token creation
    assert abs(lifetime_seconds - expected_seconds) < 5


def test_device_token_signature_verification():
    """Verify device access token validates against system signing secret."""
    dev = AttendanceDevice(
        id="dev-test-5678",
        organization_id="org-test-uuid-2",
        name="Test Kiosk 2",
    )
    token = create_device_access_token(dev)
    payload = decode_token(token, "device_access")
    assert payload is not None
    assert payload["sub"] == "dev-test-5678"
    assert payload["org"] == "org-test-uuid-2"
    assert payload["role"] == "ATTENDANCE_DEVICE"
