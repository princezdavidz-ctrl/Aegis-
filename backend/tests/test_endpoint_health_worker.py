"""Tests for bounded endpoint health-transition worker configuration."""
import pytest

from app.endpoint.health_worker import EndpointHealthTransitionConfig


@pytest.mark.parametrize("config", [
    EndpointHealthTransitionConfig(batch_size=0),
    EndpointHealthTransitionConfig(batch_size=101),
    EndpointHealthTransitionConfig(online_threshold_seconds=0),
    EndpointHealthTransitionConfig(online_threshold_seconds=3601),
    EndpointHealthTransitionConfig(online_threshold_seconds=900, stale_threshold_seconds=900),
    EndpointHealthTransitionConfig(stale_threshold_seconds=86401),
])
def test_rejects_unbounded_or_inconsistent_health_worker_config(config):
    with pytest.raises(ValueError):
        config.validate()


def test_accepts_bounded_health_worker_defaults():
    EndpointHealthTransitionConfig().validate()
