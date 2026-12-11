"""Tests for tenant-scoped webhook destination API contracts."""
import pytest
from pydantic import ValidationError

from app.api.webhooks import WebhookDestinationInput


def test_destination_input_accepts_public_https_and_bounded_events():
    payload = WebhookDestinationInput(
        name=" SOC alerts ",
        target_url="https://alerts.example.org/aegis",
        event_types=["endpoint.health", "endpoint.offline"],
    )
    assert payload.name == "SOC alerts"
    assert payload.event_types == ["endpoint.health", "endpoint.offline"]


@pytest.mark.parametrize("url", [
    "http://alerts.example.org/hook",
    "https://localhost/hook",
    "https://127.0.0.1/hook",
    "https://alerts.example.org:8443/hook",
    "https://user:pass@alerts.example.org/hook",
    "https://alerts.example.org/hook?secret=x",
])
def test_destination_input_rejects_unsafe_urls(url):
    with pytest.raises(ValidationError):
        WebhookDestinationInput(
            name="SOC alerts", target_url=url, event_types=["endpoint.health"]
        )


@pytest.mark.parametrize("events", [
    [], ["Endpoint.Health"], ["bad event"], ["endpoint.health", "endpoint.health"],
    ["x" * 65], ["endpoint.health", ""],
])
def test_destination_input_rejects_invalid_or_duplicate_events(events):
    with pytest.raises(ValidationError):
        WebhookDestinationInput(
            name="SOC alerts", target_url="https://alerts.example.org/hook",
            event_types=events,
        )


def test_destination_input_rejects_extra_tenant_override():
    with pytest.raises(ValidationError):
        WebhookDestinationInput(
            name="SOC alerts", target_url="https://alerts.example.org/hook",
            event_types=["endpoint.health"], tenant_id="attacker-controlled",
        )
