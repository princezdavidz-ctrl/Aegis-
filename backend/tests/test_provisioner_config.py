"""Configuration tests for the separate tenant-provisioner database credential."""

from unittest.mock import patch

from app.config import Settings


def test_provisioner_database_url_is_loaded_as_a_secret() -> None:
    secret = "postgresql+asyncpg://aegis_provisioner:ci-placeholder@localhost/aegis"
    with patch.dict("os.environ", {"AEGIS_PROVISIONER_DATABASE_URL": secret}, clear=True):
        settings = Settings.from_environment()
    assert settings.provisioner_database_url is not None
    assert settings.provisioner_database_url.get_secret_value() == secret
    assert secret not in repr(settings)


def test_webhook_kms_key_reference_is_optional_and_loaded_without_logging() -> None:
    key_ref = "arn:aws:kms:us-east-1:123456789012:key/placeholder"
    with patch.dict("os.environ", {"AEGIS_WEBHOOK_KMS_KEY_ID": key_ref}, clear=True):
        settings = Settings.from_environment()
    assert settings.webhook_kms_key_id is not None
    assert settings.webhook_kms_key_id.get_secret_value() == key_ref
    assert key_ref not in repr(settings)


def test_webhook_kms_key_reference_rejects_blank_values() -> None:
    import pytest
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Settings(webhook_kms_key_id="")
