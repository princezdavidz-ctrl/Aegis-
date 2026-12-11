"""Endpoint response approval API schema tests."""
import pytest
from pydantic import ValidationError

from app.api.endpoints import EndpointIsolationRequestInput


def test_isolation_request_requires_a_meaningful_reason():
    assert EndpointIsolationRequestInput(
        reason="Investigate active credential exposure"
    ).reason == "Investigate active credential exposure"
    with pytest.raises(ValidationError):
        EndpointIsolationRequestInput(reason="too short")
    with pytest.raises(ValidationError):
        EndpointIsolationRequestInput(reason="   ")
    with pytest.raises(ValidationError):
        EndpointIsolationRequestInput(
            reason="Investigate active credential exposure", unexpected=True
        )
