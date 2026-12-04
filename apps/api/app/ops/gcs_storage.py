"""GCS deletion-journal location and guarded SDK client creation.

This module does not initialize credentials during import or URL parsing.
"""

from __future__ import annotations

import ipaddress
import os
import re
from dataclasses import dataclass
from typing import Any

from app.ops.deletion_journal import JournalConfigError, JournalUnavailable

_BUCKET = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]\Z")
_SEGMENT = re.compile(r"[A-Za-z0-9._=-]+\Z")


@dataclass(frozen=True)
class GCSLocation:
    bucket: str
    prefix: str


def parse_gcs_url(value: str) -> GCSLocation:
    """Parse a deliberately restricted, unambiguous gs URL."""
    if not isinstance(value, str) or not value.startswith("gs://"):
        raise JournalConfigError("GCS ジャーナルの設定が不正です")
    bucket, sep, prefix = value[5:].partition("/")
    try:
        ipaddress.ip_address(bucket)
    except ValueError:
        is_ip = False
    else:
        is_ip = True
    if (not sep or not _BUCKET.fullmatch(bucket) or ".." in bucket or ".-" in bucket or "-." in bucket
            or bucket.startswith("goog") or "google" in bucket or is_ip):
        raise JournalConfigError("GCS ジャーナルの設定が不正です")
    if not prefix or any(part in ("", ".", "..") or not _SEGMENT.fullmatch(part) for part in prefix.split("/")):
        raise JournalConfigError("GCS ジャーナルの設定が不正です")
    return GCSLocation(bucket, prefix)


def gcs_client() -> Any:
    """Create an ADC-backed client only after the explicit live opt-in."""
    if os.environ.get("WARILINK_GCP_LIVE") != "1":
        raise JournalUnavailable("GCS 接続が許可されていません")
    # The storage SDK honors the emulator variable even when constructing a client.
    if (os.environ.get("STORAGE_EMULATOR_HOST")
            or os.environ.get("GOOGLE_CLOUD_UNIVERSE_DOMAIN", "googleapis.com") != "googleapis.com"):
        raise JournalUnavailable("GCS 接続設定が不正です")
    # The pinned SDK otherwise starts background bucket metadata requests with
    # its own timeout/retry policy. Require the SDK's process-wide opt-out
    # before ADC/client creation; configure it once at process startup.
    if os.environ.get("DISABLE_GCS_PYTHON_CLIENT_OTEL_BUCKET_METADATA") != "1":
        raise JournalUnavailable("GCS bucket metadata telemetry must be disabled")
    try:
        from google.cloud import storage  # noqa: PLC0415

        return storage.Client(client_options={"api_endpoint": "https://storage.googleapis.com"})
    except Exception:  # noqa: BLE001
        raise JournalUnavailable("GCS クライアントを作成できません") from None
