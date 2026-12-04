"""Actual SDK against a loopback HTTP fixture, never an actual GCS service."""
import base64
import json
import socket
import threading
import time
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import google_crc32c
import pytest
import requests
from google.auth.credentials import AnonymousCredentials
from google.cloud import storage

from app.ops.deletion_journal import JournalConflict, JournalCorrupt, JournalUnavailable
from app.ops.gcs_journal import ObjectVersion, SDKObjects
from app.ops.gcs_storage import GCSLocation

LOC = GCSLocation("records-bucket", "journal")
KEY = "journal/records/000000000001.json"
DATA = b'{"value":1}'


def crc(data):
    return base64.b64encode(google_crc32c.Checksum(data).digest()).decode()


@pytest.fixture
def wire(monkeypatch):
    events = []
    options = {"status": 200, "delay": 0, "bad_data": False, "page_error": False, "metageneration": "1"}
    original = socket.socket.connect

    def local_only(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6) and address[0] != "127.0.0.1":
            raise AssertionError("non-loopback connection prohibited")
        return original(sock, address)

    monkeypatch.setattr(socket.socket, "connect", local_only)
    monkeypatch.delenv("STORAGE_EMULATOR_HOST", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_UNIVERSE_DOMAIN", raising=False)
    # SDK 3.17.2 checks this flag at each operation. Keep the exact wire counts
    # below: an unexpected bucket-metadata request is a test failure.
    monkeypatch.setenv("DISABLE_GCS_PYTHON_CLIENT_OTEL_BUCKET_METADATA", "1")

    def meta(name=KEY, data=DATA):
        return {"kind": "storage#object", "bucket": LOC.bucket, "name": name, "generation": "77",
                "metageneration": options["metageneration"], "size": str(len(data)), "crc32c": crc(data),
                "contentType": "application/json"}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send(self, code, data, *, media=False):
            body = data if media else json.dumps(data).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/octet-stream" if media else "application/json")
            self.send_header("Content-Length", str(len(body)))
            if media:
                self.send_header("x-goog-hash", "crc32c=" + crc(DATA))
                self.send_header("x-goog-generation", "77")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def dispatch(self):
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            events.append((self.command, url.path, query, body))
            if options["delay"]:
                time.sleep(options["delay"])
            code = options["status"]
            if options["page_error"] and query.get("pageToken"):
                code = 503
            if code != 200:
                self.send(code, {"error": {"code": code, "message": "secret-fixture-error"}})
                return
            if self.command == "POST":
                raw = ("Content-Type: " + self.headers["Content-Type"] + "\r\n\r\n").encode() + body
                parts = list(BytesParser(policy=policy.default).parsebytes(raw).iter_parts())
                metadata = json.loads(parts[0].get_payload(decode=True))
                content = parts[1].get_payload(decode=True)
                self.send(200, meta(metadata["name"], content))
            elif query.get("alt") == ["media"] or url.path.startswith("/download/"):
                self.send(200, b"X" * len(DATA) if options["bad_data"] else DATA, media=True)
            elif url.path.endswith("/o"):
                if query.get("pageToken"):
                    self.send(200, {"items": []})
                else:
                    self.send(200, {"items": [meta()], "nextPageToken": "next"})
            else:
                self.send(200, meta())

        do_GET = dispatch
        do_POST = dispatch

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    session = requests.Session()
    session.trust_env = False
    client = storage.Client(project="fixture", credentials=AnonymousCredentials(), _http=session,
                            client_options={"api_endpoint": f"http://127.0.0.1:{server.server_port}"})
    try:
        yield SDKObjects(client), events, options
    finally:
        session.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def deadline():
    return time.monotonic() + 10


def test_sdk_version():
    assert storage.__version__ == "3.17.2"


def test_list_generation_modes_and_pages(wire):
    adapter, events, _ = wire
    for mode in ("live", "versions", "soft"):
        assert adapter.listing(LOC, mode, deadline()) == (ObjectVersion(KEY, 77, 1),)
    assert len(events) == 6
    for index, flag in ((2, "versions"), (4, "softDeleted")):
        assert events[index][2][flag] == ["True"] or events[index][2][flag] == ["true"]
    assert all(e[2]["prefix"] == ["journal/"] for e in events)
    assert all(e[2]["maxResults"] == ["1000"] for e in events)
    assert all(events[i][2]["pageToken"] == ["next"] for i in (1, 3, 5))


def test_pinned_read_and_crc(wire):
    adapter, events, options = wire
    assert adapter.read(LOC, ObjectVersion(KEY, 77, 1), deadline()) == DATA
    assert len(events) == 2
    for event in events:
        assert event[2]["generation"] == ["77"]
        assert event[2]["ifGenerationMatch"] == ["77"]
        assert event[2]["ifMetagenerationMatch"] == ["1"]
    options["bad_data"] = True
    with pytest.raises(JournalCorrupt):
        adapter.read(LOC, ObjectVersion(KEY, 77, 1), deadline())


@pytest.mark.parametrize("generation", [0, 77])
def test_conditional_upload(wire, generation):
    adapter, events, _ = wire
    adapter.write(LOC, KEY, DATA, generation, deadline())
    assert len(events) == 1
    method, _, query, body = events[0]
    assert method == "POST"
    assert query["ifGenerationMatch"] == [str(generation)]
    assert query["uploadType"] == ["multipart"]
    assert DATA in body and crc(DATA).encode() in body


@pytest.mark.parametrize("code", [403, 404, 412, 429, 500, 503])
def test_errors_no_hidden_retry(wire, code):
    adapter, events, options = wire
    options["status"] = code
    with pytest.raises(JournalConflict if code == 412 else JournalUnavailable) as exc:
        adapter.write(LOC, KEY, DATA, 0, deadline())
    assert len(events) == 1
    assert "secret" not in str(exc.value)


def test_partial_page_failure(wire):
    adapter, events, options = wire
    options["page_error"] = True
    with pytest.raises(JournalUnavailable):
        adapter.listing(LOC, "versions", deadline())
    assert len(events) == 2


def test_timeout(wire):
    adapter, events, options = wire
    options["delay"] = 0.3
    with pytest.raises(JournalUnavailable):
        adapter.listing(LOC, "live", time.monotonic() + 0.05)
    assert len(events) <= 1


def test_production_client_requires_and_passes_opt_out(monkeypatch):
    from app.ops.gcs_storage import gcs_client

    monkeypatch.setenv("WARILINK_GCP_LIVE", "1")
    monkeypatch.delenv("STORAGE_EMULATOR_HOST", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_UNIVERSE_DOMAIN", raising=False)
    flag = "DISABLE_GCS_PYTHON_CLIENT_OTEL_BUCKET_METADATA"
    calls = []
    sentinel = object()

    def client_factory(**kwargs):
        calls.append(kwargs)
        return sentinel

    monkeypatch.setattr(storage, "Client", client_factory)
    monkeypatch.delenv(flag, raising=False)
    with pytest.raises(JournalUnavailable):
        gcs_client()
    assert calls == []
    monkeypatch.setenv(flag, "1")
    assert gcs_client() is sentinel
    assert calls == [{"client_options": {"api_endpoint": "https://storage.googleapis.com"}}]


def test_listing_rejects_invalid_metageneration(wire):
    adapter, events, options = wire
    options["metageneration"] = "0"
    with pytest.raises(JournalCorrupt, match="metageneration"):
        adapter.listing(LOC, "live", deadline())
    assert len(events) == 1


def test_read_rejects_changed_metageneration_before_media(wire):
    adapter, events, options = wire
    options["metageneration"] = "2"
    with pytest.raises(JournalCorrupt, match="metadata"):
        adapter.read(LOC, ObjectVersion(KEY, 77, 1), deadline())
    assert len(events) == 1
    assert events[0][2]["ifMetagenerationMatch"] == ["1"]


def test_audit_listing_uses_trusted_bound_without_weakening_legacy(wire, monkeypatch):
    adapter, events, _ = wire
    monkeypatch.setattr("app.ops.gcs_journal.MAX_OBJECTS", 0)
    monkeypatch.setattr("app.ops.gcs_journal.MAX_PAGES", 1)
    with pytest.raises(JournalUnavailable):
        adapter.listing(LOC, "live", deadline())
    events.clear()
    assert adapter.audit_listing(LOC, "live", deadline(), 1) == (ObjectVersion(KEY, 77, 1),)
    assert len(events) == 2
    with pytest.raises(JournalUnavailable):
        adapter.audit_listing(LOC, "live", deadline(), 0)
    with pytest.raises(JournalCorrupt):
        adapter.audit_listing(LOC, "live", deadline(), -1)
