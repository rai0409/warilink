"""Derived index persistence candidate; never a deletion authority.

The caller supplies an independently trusted prior indexed checkpoint and a
verified durable record checkpoint. Neither is obtained from this HEAD.
The legacy journal remains authoritative; no factory or capacity changes.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any

from app.ops.deletion_journal import Checkpoint, JournalConflict, JournalCorrupt, JournalUnavailable
from app.ops.gcs_checkpoint_index import IndexedCheckpoint, OperationIndex
from app.ops.gcs_journal import MAX_BYTES, ObjectVersion, SDKObjects, _hex, _timeout
from app.ops.gcs_storage import GCSLocation, parse_gcs_url


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _scope(location: GCSLocation, suffix: str) -> GCSLocation:
    return GCSLocation(location.bucket, f"{location.prefix}/{suffix}")


class GCSNodeStore:
    """Immutable, content-addressed nodes; scoped inventories never scan all nodes."""

    def __init__(self, location: GCSLocation, objects: Any, deadline: float):
        self.location = parse_gcs_url(f"gs://{location.bucket}/{location.prefix}")
        self.objects = objects
        self.deadline = deadline

    def _location(self, digest: str) -> GCSLocation:
        if not _hex(digest):
            raise JournalCorrupt("Index node digest invalid")
        return _scope(self.location, f"nodes/{digest}")

    def _inventory(self, loc: GCSLocation) -> tuple:
        return tuple(self.objects.listing(loc, mode, self.deadline) for mode in ("live", "versions", "soft"))

    def _read(self, loc: GCSLocation, digest: str) -> bytes | None:
        # Repeat the inventory even on absence: no claim of an atomic listing.
        _timeout(self.deadline)
        first = self._inventory(loc)
        live, versions, soft = first
        invalid = bool(soft or live != versions or len(live) > 1
                       or any(obj.name != loc.prefix + "/node" for obj in live))
        data = None
        if live and not invalid:
            data = self.objects.read(loc, live[0], self.deadline)
        if first != self._inventory(loc):
            raise JournalConflict("Index node inventory changed")
        if invalid or (data is not None and _digest(data) != digest):
            raise JournalCorrupt("Index node history or content invalid")
        return data

    def get(self, digest: str) -> bytes:
        data = self._read(self._location(digest), digest)
        if data is None:
            raise JournalUnavailable("Index node missing")
        return data

    def put(self, digest: str, data: bytes) -> None:
        if not isinstance(data, bytes) or not 0 < len(data) <= MAX_BYTES or _digest(data) != digest:
            raise JournalCorrupt("Index node bytes invalid")
        loc = self._location(digest)
        current = self._read(loc, digest)
        if current is not None:
            if current != data:
                raise JournalCorrupt("Index node content differs")
            return
        try:
            self.objects.write(loc, loc.prefix + "/node", data, 0, self.deadline)
        except JournalUnavailable:
            # Conditional create or ambiguous acknowledgement: readback decides.
            pass
        if self.get(digest) != data:
            raise JournalCorrupt("Index node readback differs")


@dataclass(frozen=True)
class _Head:
    value: IndexedCheckpoint
    object: ObjectVersion


class IndexedCheckpointPublisher:
    """CAS a *derived* index HEAD after durable node writes.

    The caller must independently pin expected and verified_record; a stale
    caller or lost acknowledgement never silently publishes a different root.
    A separate dedicated HEAD prefix must be initialized by the operator with
    IndexedCheckpoint().encode(). No automatic genesis, no deletes.
    """

    def __init__(self, nodes: GCSLocation, head: GCSLocation, *, objects: Any = None):
        self.nodes = parse_gcs_url(f"gs://{nodes.bucket}/{nodes.prefix}")
        self.head = parse_gcs_url(f"gs://{head.bucket}/{head.prefix}")
        if self.nodes.bucket == self.head.bucket:
            raise JournalCorrupt("Index nodes and HEAD require separate buckets")
        self.objects = objects if objects is not None else SDKObjects()

    def _read_head(self, deadline: float) -> _Head:
        _timeout(deadline)
        live = self.objects.listing(self.head, "live", deadline)
        if len(live) != 1 or live[0].name != self.head.prefix + "/HEAD":
            raise JournalCorrupt("Index HEAD missing or invalid")
        obj = live[0]
        data = self.objects.read(self.head, obj, deadline)
        if live != self.objects.listing(self.head, "live", deadline):
            raise JournalConflict("Index HEAD changed")
        # This only verifies canonical encoding, NOT authenticity/freshness.
        return _Head(IndexedCheckpoint.decode(data, _digest(data)), obj)

    def read_pinned(self, expected_digest: str, deadline: float) -> IndexedCheckpoint:
        value = self._read_head(deadline).value
        if value.digest != expected_digest:
            raise JournalCorrupt("Index HEAD differs from independent pin")
        return value

    def publish(self, expected: IndexedCheckpoint, record: dict, verified_record: Checkpoint,
                deadline: float) -> IndexedCheckpoint:
        """Advance exactly one already durable, independently verified record."""
        expected.encode()
        if (verified_record.seq != expected.checkpoint.seq + 1
                or record.get("seq") != verified_record.seq or record.get("hash") != verified_record.head):
            raise JournalCorrupt("Index record differs from verified checkpoint")
        current = self._read_head(deadline)
        # Allow retry of the immediately preceding successful CAS only.
        if current.value != expected and current.value.checkpoint != verified_record:
            raise JournalConflict("Index HEAD does not match expected checkpoint")
        candidate = OperationIndex(GCSNodeStore(self.nodes, self.objects, deadline)).advance(expected, record)
        if current.value != expected:
            if current.value != candidate:
                raise JournalCorrupt("Index HEAD root differs from derived root")
        else:
            try:
                self.objects.write(self.head, current.object.name, candidate.encode(),
                                   current.object.generation, deadline)
            except JournalUnavailable:
                # Do not retry blindly. Only an exact readback can confirm publication.
                pass
        if self._read_head(deadline).value != candidate:
            raise JournalConflict("Index HEAD publication not confirmed")
        return candidate

    def audit(self, trusted: IndexedCheckpoint, records: list[dict], deadline: float) -> None:
        """Verify the entire derived history against externally audited records.

        Every would-be immutable node must already exist; never repairs or writes.
        """
        store = GCSNodeStore(self.nodes, self.objects, deadline)

        class ReadOnlyStore:
            def get(self, digest: str) -> bytes:
                return store.get(digest)

            def put(self, digest: str, data: bytes) -> None:
                if store.get(digest) != data:
                    raise JournalCorrupt("Index audit node differs")

        index = OperationIndex(ReadOnlyStore())
        self.read_pinned(trusted.digest, deadline)
        cp = IndexedCheckpoint()
        for record in records:
            cp = index.advance(cp, record)
        if cp != trusted:
            raise JournalCorrupt("Index audit checkpoint differs")
        self.read_pinned(trusted.digest, deadline)
