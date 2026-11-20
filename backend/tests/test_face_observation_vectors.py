import pytest
from pydantic import ValidationError
from app.schemas import FaceObservation, FaceObservationRequest


def test_face_observation_request_forbids_vectors():
    """Verify public FaceObservationRequest forbids client-supplied vectors field."""
    valid_payload = {
        "observation_id": "obs-valid-123",
        "camera_id": "cam-valid-456",
    }
    req = FaceObservationRequest(**valid_payload)
    assert req.observation_id == "obs-valid-123"
    assert req.camera_id == "cam-valid-456"

    # Attempting to supply vectors in public request must fail validation
    tampered_payload = {
        "observation_id": "obs-valid-123",
        "camera_id": "cam-valid-456",
        "vectors": [[0.1] * 512],
    }
    with pytest.raises(ValidationError) as exc_info:
        FaceObservationRequest(**tampered_payload)

    errors = exc_info.value.errors()
    assert any(err["loc"] == ("vectors",) and err["type"] == "extra_forbidden" for err in errors)


def test_face_observation_request_forbids_arbitrary_extra_fields():
    """Verify FaceObservationRequest rejects any unknown arbitrary extra fields."""
    tampered_payload = {
        "observation_id": "obs-valid-123",
        "camera_id": "cam-valid-456",
        "injected_user_id": "admin-compromise",
    }
    with pytest.raises(ValidationError) as exc_info:
        FaceObservationRequest(**tampered_payload)

    errors = exc_info.value.errors()
    assert any(err["loc"] == ("injected_user_id",) and err["type"] == "extra_forbidden" for err in errors)


def test_server_internal_face_observation_accepts_vectors():
    """Verify internal FaceObservation retains vectors field for server-side pipeline."""
    dummy_vec = [[0.05] * 512]
    obs = FaceObservation(
        observation_id="obs-internal-789",
        camera_id="cam-internal-012",
        vectors=dummy_vec,
    )
    assert obs.observation_id == "obs-internal-789"
    assert obs.vectors == dummy_vec
