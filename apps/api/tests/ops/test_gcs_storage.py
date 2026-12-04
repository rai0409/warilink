import pytest

from app.ops.deletion_journal import JournalConfigError, JournalUnavailable
from app.ops.gcs_storage import GCSLocation, gcs_client, parse_gcs_url


def test_parse_location():
    assert parse_gcs_url("gs://test-bucket/a/b_1") == GCSLocation("test-bucket", "a/b_1")


@pytest.mark.parametrize("value", [
    "gs://test-bucket", "gs://test-bucket/", "gs://test-bucket/a//b", "gs://test-bucket/../a",
    "gs://test-bucket/a/./b", "gs://test-bucket/a/", "gs://test-bucket/a?x=1", "gs://test-bucket/a#x",
    "gs://user@test-bucket/a", "gs://test-bucket/a\n", "gs://Bad_Bucket/a", "gs://127.0.0.1/a",
])
def test_invalid_location_does_not_echo_value(value):
    with pytest.raises(JournalConfigError) as exc:
        parse_gcs_url(value)
    assert value not in str(exc.value)


def test_client_requires_live_opt_in(monkeypatch):
    monkeypatch.delenv("WARILINK_GCP_LIVE", raising=False)
    with pytest.raises(JournalUnavailable):
        gcs_client()


def test_emulator_is_rejected_before_client_creation(monkeypatch):
    monkeypatch.setenv("WARILINK_GCP_LIVE", "1")
    monkeypatch.setenv("STORAGE_EMULATOR_HOST", "http://secret.invalid")
    with pytest.raises(JournalUnavailable) as exc:
        gcs_client()
    assert "secret" not in str(exc.value)


def test_nonstandard_universe_rejected(monkeypatch):
    monkeypatch.setenv("WARILINK_GCP_LIVE", "1")
    monkeypatch.delenv("STORAGE_EMULATOR_HOST", raising=False)
    monkeypatch.setenv("GOOGLE_CLOUD_UNIVERSE_DOMAIN", "secret.invalid")
    with pytest.raises(JournalUnavailable) as exc:
        gcs_client()
    assert "secret" not in str(exc.value)


@pytest.mark.parametrize("value", [None, "0"])
def test_metadata_probe_opt_out_required(monkeypatch, value):
    monkeypatch.setenv("WARILINK_GCP_LIVE", "1")
    monkeypatch.delenv("STORAGE_EMULATOR_HOST", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_UNIVERSE_DOMAIN", raising=False)
    name = "DISABLE_GCS_PYTHON_CLIENT_OTEL_BUCKET_METADATA"
    if value is None:
        monkeypatch.delenv(name, raising=False)
    else:
        monkeypatch.setenv(name, value)
    with pytest.raises(JournalUnavailable, match="metadata telemetry must be disabled"):
        gcs_client()
