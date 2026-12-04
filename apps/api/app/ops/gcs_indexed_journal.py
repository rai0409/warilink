"""Indexed deletion journal candidate; not wired to the factory.

Three independently configured buckets: immutable records, immutable Merkle
nodes, and an independently protected, create-only anchor log. The anchor is
NOT a mutable HEAD. Its trust boundary requires that acknowledged receipts
cannot be overwritten, deleted, hidden, or restored to an earlier snapshot.
This module does not configure or attest IAM/retention. Never enable it in a
production factory until that boundary has been established independently.

This layout is new (the earlier GCSJournal candidate has never been deployed).
Record and JournalState/checkpoint formats are unchanged. No migration or
implicit genesis. Normal mutation only reads the anchor tip, its last record,
the next slot and the affected Merkle path. state() is read-only full audit;
recover() explicitly completes an interrupted append, never invents a record.
"""
from __future__ import annotations

import hashlib
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from app.ops.deletion_journal import (
    VERSION,
    JournalConfigError,
    JournalConflict,
    JournalCorrupt,
    JournalError,
    JournalState,
    JournalUnavailable,
    _norm_targets,
    _utc_now,
    record_hash,
    replay,
)
from app.ops.gcs_checkpoint_index import MAX_DEPTH, IndexedCheckpoint, OperationIndex
from app.ops.gcs_index_persistence import GCSNodeStore
from app.ops.gcs_journal import (
    ATTEMPTS,
    MAX_BYTES,
    OP_SECONDS,
    ObjectVersion,
    _decode,
    _encode,
    _hex,
    _record,
    _timeout,
    _uuid,
)
from app.ops.gcs_storage import GCSLocation, parse_gcs_url

ANCHOR_FORMAT = "warilink-deletion-anchor-1"
MAX_SEQUENCE = (1 << 63) - 1
AUDIT_CACHE_BYTES = 16 * 1024 * 1024


def _location(location: GCSLocation) -> GCSLocation:
    return parse_gcs_url(f"gs://{location.bucket}/{location.prefix}")


class ImmutableSlots:
    """One immutable object per exact, slash-delimited sequence namespace."""

    def __init__(self, location: GCSLocation, namespace: str, filename: str, objects: Any):
        self.location = _location(location)
        self.namespace = namespace
        self.filename = filename
        self.objects = objects

    def _slot(self, seq: int) -> GCSLocation:
        if type(seq) is not int or not 0 <= seq <= MAX_SEQUENCE:
            raise JournalCorrupt("Journal sequence outside encoding range")
        return GCSLocation(self.location.bucket, f"{self.location.prefix}/{self.namespace}/{seq}")

    def _inventory(self, loc: GCSLocation, deadline: float) -> tuple:
        return tuple(self.objects.listing(loc, mode, deadline) for mode in ("live", "versions", "soft"))

    def read(self, seq: int, deadline: float) -> bytes | None:
        _timeout(deadline)
        loc = self._slot(seq)
        first = self._inventory(loc, deadline)
        live, versions, soft = first
        invalid = bool(soft or live != versions or len(live) > 1
                       or any(obj.name != f"{loc.prefix}/{self.filename}" for obj in live))
        data = self.objects.read(loc, live[0], deadline) if live and not invalid else None
        if first != self._inventory(loc, deadline):
            raise JournalConflict("Immutable slot changed during read")
        if invalid:
            raise JournalCorrupt("Immutable slot history invalid")
        if live and (not isinstance(data, bytes) or not 0 < len(data) <= MAX_BYTES):
            raise JournalCorrupt("Immutable slot bytes invalid")
        _timeout(deadline)
        return data

    def read_pinned(self, seq: int, obj: ObjectVersion, deadline: float) -> bytes:
        """Read a member of an already validated full audit inventory."""
        loc = self._slot(seq)
        if obj.name != f"{loc.prefix}/{self.filename}":
            raise JournalCorrupt("Pinned slot name differs")
        _timeout(deadline)
        data = self.objects.read(loc, obj, deadline)
        if not isinstance(data, bytes) or not 0 < len(data) <= MAX_BYTES:
            raise JournalCorrupt("Pinned slot bytes invalid")
        return data

    def create(self, seq: int, data: bytes, deadline: float) -> None:
        if not isinstance(data, bytes) or not 0 < len(data) <= MAX_BYTES:
            raise JournalUnavailable("Immutable slot size exceeded")
        current = self.read(seq, deadline)
        if current is None:
            loc = self._slot(seq)
            try:
                self.objects.write(loc, f"{loc.prefix}/{self.filename}", data, 0, deadline)
            except JournalUnavailable:
                # Ambiguous acknowledgement or another writer: readback decides.
                pass
            current = self.read(seq, deadline)
        if current is None:
            raise JournalUnavailable("Immutable slot creation unconfirmed")
        if current != data:
            raise JournalConflict("Immutable slot already contains another value")
        _timeout(deadline)


@dataclass(frozen=True)
class AnchorReceipt:
    value: IndexedCheckpoint
    previous: str | None

    def encode(self) -> bytes:
        seq = self.value.checkpoint.seq
        if not 0 <= seq <= MAX_SEQUENCE or (seq == 0 and self.previous is not None) or (
            seq > 0 and not _hex(self.previous)
        ):
            raise JournalCorrupt("Anchor receipt link invalid")
        return _encode({"format": ANCHOR_FORMAT, "previous": self.previous, "value": _decode(self.value.encode())})

    @classmethod
    def decode(cls, data: bytes, seq: int) -> AnchorReceipt:
        raw = _decode(data)
        if set(raw) != {"format", "previous", "value"} or raw["format"] != ANCHOR_FORMAT:
            raise JournalCorrupt("Anchor receipt format invalid")
        if not isinstance(raw["value"], dict):
            raise JournalCorrupt("Anchor checkpoint invalid")
        cp_bytes = _encode(raw["value"])
        cp = IndexedCheckpoint.decode(cp_bytes, hashlib.sha256(cp_bytes).hexdigest())
        receipt = cls(cp, raw["previous"])
        if cp.checkpoint.seq != seq or receipt.encode() != data:
            raise JournalCorrupt("Anchor receipt sequence or encoding invalid")
        return receipt


class GCSAppendOnlyAnchor:
    """Immutable consecutive receipts, in a separately protected trust domain.

    Finding the tip uses exact slot probes, not a mutable pointer or full list.
    Consecutiveness relies on conditional append and the external protection of
    *all* receipts. Cold discovery cannot prove freshness if this trust domain
    itself is rolled back. A warm reader also refuses loss of its known receipt.
    """

    def __init__(self, location: GCSLocation, *, objects: Any):
        self.slots = ImmutableSlots(location, "anchors", "receipt.json", objects)
        self._seen: AnchorReceipt | None = None
        self._lock = threading.Lock()

    def at(self, seq: int, deadline: float) -> AnchorReceipt | None:
        data = self.slots.read(seq, deadline)
        return None if data is None else AnchorReceipt.decode(data, seq)

    def _required(self, seq: int, deadline: float) -> AnchorReceipt:
        receipt = self.at(seq, deadline)
        if receipt is None:
            raise JournalCorrupt("Required anchor receipt missing")
        return receipt

    def _latest(self, deadline: float) -> AnchorReceipt:
        # Genesis must be explicitly created by an operator; never write it here.
        genesis = self._required(0, deadline)
        if genesis != AnchorReceipt(IndexedCheckpoint(), None):
            raise JournalCorrupt("Anchor genesis invalid")
        seen = self._seen
        low = genesis if seen is None or seen.value.checkpoint.seq == 0 else self._required(
            seen.value.checkpoint.seq, deadline)
        if seen is not None and low != seen:
            raise JournalCorrupt("Previously observed anchor changed")
        for _ in range(ATTEMPTS):
            base = low.value.checkpoint.seq
            # Check the predecessor BEFORE probing the next slot. On the common
            # unchanged-tip path, the stable absence observation is already the
            # final check; a second probe of the same empty slot adds no guarantee.
            if base and low.previous != self._required(base - 1, deadline).value.digest:
                raise JournalCorrupt("Anchor tip predecessor differs")
            if base == MAX_SEQUENCE:
                return low
            found = self.at(base + 1, deadline)
            if found is None:
                return low
            low = found
            if low.value.checkpoint.seq == MAX_SEQUENCE:
                # The predecessor at base was verified above; the new receipt
                # still must link to it before this boundary is returned.
                if low.previous != self._required(base, deadline).value.digest:
                    raise JournalCorrupt("Anchor tip predecessor differs")
                return low
            step = 2
            # Exponential search only after observing an actual advance.
            for _ in range(63):
                probe = min(base + step, MAX_SEQUENCE)
                found = self.at(probe, deadline)
                if found is None:
                    high = probe
                    break
                low = found
                if probe == MAX_SEQUENCE:
                    high = MAX_SEQUENCE + 1
                    break
                step *= 2
            else:
                raise JournalUnavailable("Anchor search bound exceeded")
            # Positive slots never disappear under the authority's trust contract.
            for _ in range(64):
                if high - low.value.checkpoint.seq <= 1:
                    break
                mid = (high + low.value.checkpoint.seq) // 2
                found = self.at(mid, deadline)
                if found is None:
                    high = mid
                else:
                    low = found
            else:
                raise JournalUnavailable("Anchor binary search bound exceeded")
            seq = low.value.checkpoint.seq
            if seq and low.previous != self._required(seq - 1, deadline).value.digest:
                raise JournalCorrupt("Anchor tip predecessor differs")
            # A concurrent append may have filled the previously absent upper bound.
            if seq == MAX_SEQUENCE or self.at(seq + 1, deadline) is None:
                return low
        raise JournalUnavailable("Anchor tip did not stabilize")

    def read(self, deadline: float) -> IndexedCheckpoint:
        if not self._lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            raise JournalUnavailable("Anchor busy")
        try:
            for _ in range(ATTEMPTS):
                try:
                    receipt = self._latest(deadline)
                    self._seen = receipt
                    return receipt.value
                except JournalConflict:
                    _timeout(deadline)
            raise JournalUnavailable("Anchor read did not stabilize")
        finally:
            self._lock.release()

    def publish(self, expected: IndexedCheckpoint, candidate: IndexedCheckpoint, deadline: float) -> None:
        expected.encode()
        candidate.encode()
        seq = candidate.checkpoint.seq
        if seq != expected.checkpoint.seq + 1:
            raise JournalCorrupt("Anchor publication is not consecutive")
        if not self._lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            raise JournalUnavailable("Anchor busy")
        try:
            if self._required(seq - 1, deadline).value != expected:
                raise JournalCorrupt("Anchor publication predecessor differs")
            # Slot creation, not mutable HEAD CAS, linearizes this publication.
            receipt = AnchorReceipt(candidate, expected.digest)
            self.slots.create(seq, receipt.encode(), deadline)
            if self._seen is not None and self._seen.value.checkpoint.seq == seq and self._seen != receipt:
                raise JournalCorrupt("Previously observed anchor differs from publication")
            if self._seen is None or self._seen.value.checkpoint.seq < seq:
                self._seen = receipt
        finally:
            self._lock.release()


class _PlanStore:
    """Preflight an index transition before committing a record; no writes yet."""

    def __init__(self, backing: GCSNodeStore):
        self.backing = backing
        self.planned: dict[str, bytes] = {}
        self.verified: dict[str, bytes] = {}

    def get(self, digest: str) -> bytes:
        if digest in self.planned:
            return self.planned[digest]
        if digest not in self.verified:
            self.verified[digest] = self.backing.get(digest)
        return self.verified[digest]

    def put(self, digest: str, data: bytes) -> None:
        if self.planned.setdefault(digest, data) != data:
            raise JournalCorrupt("Planned node hash collision")

    def persist(self) -> None:
        for digest, data in self.planned.items():
            self.backing.put(digest, data)


class _AuditStore:
    """Full historical node verification; no writes and bounded caching."""

    def __init__(self, location: GCSLocation, objects: Any, inventory: dict[str, ObjectVersion], deadline: float):
        self.location = location
        self.objects = objects
        self.inventory = inventory
        self.deadline = deadline
        self.cache: OrderedDict[str, bytes] = OrderedDict()
        self.seen: set[str] = set()
        self.used = 0

    def get(self, digest: str) -> bytes:
        _timeout(self.deadline)
        if digest not in self.inventory:
            raise JournalCorrupt("Historical index node missing from inventory")
        if digest not in self.cache:
            loc = GCSLocation(self.location.bucket, f"{self.location.prefix}/nodes/{digest}")
            data = self.objects.read(loc, self.inventory[digest], self.deadline)
            if (not isinstance(data, bytes) or not 0 < len(data) <= MAX_BYTES
                    or hashlib.sha256(data).hexdigest() != digest):
                raise JournalCorrupt("Historical index node digest differs")
            # Keep recently used paths, not the entire previous history. Cache
            # lifetime is one audit and is tied to its pinned full inventory.
            if len(data) <= AUDIT_CACHE_BYTES:
                while self.cache and self.used + len(data) > AUDIT_CACHE_BYTES:
                    _, evicted = self.cache.popitem(last=False)
                    self.used -= len(evicted)
                self.cache[digest] = data
                self.used += len(data)
        else:
            self.cache.move_to_end(digest)
            data = self.cache[digest]
        self.seen.add(digest)
        return data

    def put(self, digest: str, data: bytes) -> None:
        if self.get(digest) != data:
            raise JournalCorrupt("Historical index node differs")


class IndexedGCSJournal:
    """DeletionJournal-compatible candidate with a distinct storage layout.

    Callers must explicitly provide separate object adapters for data and anchor
    authority. Their IAM separation is a deployment prerequisite, not inferred
    from bucket names. No live client, credentials, or genesis created here.
    """

    name = "gcs-indexed"

    def __init__(self, records: GCSLocation, nodes: GCSLocation, anchor: GCSLocation, *,
                 objects: Any, anchor_objects: Any, audit_seconds: float = OP_SECONDS):
        records, nodes, anchor = map(_location, (records, nodes, anchor))
        if len({records.bucket, nodes.bucket, anchor.bucket}) != 3 or objects is anchor_objects:
            raise JournalConfigError("Indexed journal requires distinct record, node and anchor buckets/adapters")
        if not 0 < audit_seconds <= 3600:
            raise JournalConfigError("Indexed journal audit deadline invalid")
        self.records = ImmutableSlots(records, "records", "record.json", objects)
        self.nodes = nodes
        self.objects = objects
        self.anchor = GCSAppendOnlyAnchor(anchor, objects=anchor_objects)
        self.audit_seconds = audit_seconds
        self._lock = threading.Lock()

    @staticmethod
    def _decode_record(seq: int, data: bytes) -> dict:
        record = _record(_decode(data))
        if record["seq"] != seq or record["hash"] != record_hash(record) or _encode(record) != data:
            raise JournalCorrupt("Indexed journal record invalid")
        return record

    def _read_record(self, seq: int, deadline: float) -> dict | None:
        data = self.records.read(seq, deadline)
        return None if data is None else self._decode_record(seq, data)

    def _tip(self, deadline: float) -> IndexedCheckpoint:
        cp = self.anchor.read(deadline)
        if cp.checkpoint.seq:
            record = self._read_record(cp.checkpoint.seq, deadline)
            if record is None or record["hash"] != cp.checkpoint.head:
                raise JournalCorrupt("Anchored record missing or differs")
        return cp

    def _store(self, deadline: float) -> GCSNodeStore:
        return GCSNodeStore(self.nodes, self.objects, deadline)

    def _plan(self, cp: IndexedCheckpoint, record: dict, deadline: float,
              store: _PlanStore | None = None) -> tuple[IndexedCheckpoint, _PlanStore]:
        if store is None:
            store = _PlanStore(self._store(deadline))
        candidate = OperationIndex(store).advance(cp, record)
        # Reserve representational space for every admitted pending operation.
        if candidate.checkpoint.seq + candidate.pending > MAX_SEQUENCE:
            raise JournalUnavailable("Indexed journal sequence exhausted")
        return candidate, store

    def _complete(self, cp: IndexedCheckpoint, record: dict, deadline: float) -> None:
        candidate, store = self._plan(cp, record, deadline)
        store.persist()
        # Check durable record again before publishing its immutable witness.
        if self._read_record(record["seq"], deadline) != record:
            raise JournalCorrupt("Staged record disappeared or changed")
        self.anchor.publish(cp, candidate, deadline)

    def _tail(self, cp: IndexedCheckpoint, deadline: float) -> dict | None:
        seq = cp.checkpoint.seq
        if seq == MAX_SEQUENCE:
            return None
        tail = self._read_record(seq + 1, deadline)
        if tail is not None and seq + 1 < MAX_SEQUENCE and self._read_record(seq + 2, deadline) is not None:
            if self.anchor.read(deadline) != cp:
                raise JournalConflict("Anchor advanced during tail inspection")
            raise JournalCorrupt("Multiple unanchored records")
        return tail

    def _audit_inventory(self, tip: IndexedCheckpoint, deadline: float) -> tuple:
        bound = tip.checkpoint.seq + 2  # one staged record or concurrent publication
        modes = ("live", "versions", "soft")
        return tuple(
            slots.objects.audit_listing(slots.location, mode, deadline, bound)
            for slots in (self.records, self.anchor.slots)
            for mode in modes
        ) + tuple(self.objects.audit_listing(self.nodes, mode, deadline, (tip.checkpoint.seq + 1) * (MAX_DEPTH + 1))
                  for mode in modes)

    def _inventory_maps(self, inv: tuple, tip: IndexedCheckpoint) -> tuple[dict, dict, dict] | None:
        seq = tip.checkpoint.seq
        maps = []
        for slots, first, offset in ((self.records, 1, 0), (self.anchor.slots, 0, 3)):
            live, versions, soft = inv[offset:offset + 3]
            if soft or live != versions or len(live) != seq - first + 1:
                return None
            prefix = f"{slots.location.prefix}/{slots.namespace}/"
            mapped = {}
            for obj in live:
                suffix = obj.name[len(prefix):].split("/") if obj.name.startswith(prefix) else []
                if len(suffix) != 2 or suffix[1] != slots.filename or not suffix[0].isascii():
                    return None
                if not suffix[0].isdigit() or len(suffix[0]) > 19:
                    return None
                n = int(suffix[0])
                if str(n) != suffix[0] or not first <= n <= seq or n in mapped:
                    return None
                mapped[n] = obj
            maps.append(mapped)
        live, versions, soft = inv[6:9]
        if soft or live != versions:
            return None
        prefix = f"{self.nodes.prefix}/nodes/"
        nodes = {}
        for obj in live:
            suffix = obj.name[len(prefix):].split("/") if obj.name.startswith(prefix) else []
            if len(suffix) != 2 or suffix[1] != "node" or not _hex(suffix[0]) or suffix[0] in nodes:
                return None
            nodes[suffix[0]] = obj
        return maps[0], maps[1], nodes

    def prepare(self, op_id: uuid.UUID, targets: Iterable[tuple[str, uuid.UUID | str]]) -> None:
        self._change("prepare", op_id, _norm_targets(targets))

    def finalize(self, op_id: uuid.UUID) -> None:
        self._change("finalize", op_id)

    def abort(self, op_id: uuid.UUID) -> None:
        self._change("abort", op_id)

    def _change(self, kind: str, op_id: uuid.UUID, targets: list[dict] | None = None) -> None:
        op = str(op_id)
        if not _uuid(op):
            raise JournalError("Invalid operation ID")
        deadline = time.monotonic() + OP_SECONDS
        if not self._lock.acquire(timeout=OP_SECONDS):
            raise JournalUnavailable("Indexed journal busy")
        try:
            for _ in range(ATTEMPTS):
                try:
                    cp = self._tip(deadline)
                    tail = self._tail(cp, deadline)
                    if tail is not None:
                        self._complete(cp, tail, deadline)
                        continue
                    store = _PlanStore(self._store(deadline))
                    old = OperationIndex(store).lookup(cp, op)
                    if kind == "prepare":
                        if old is not None:
                            if old.status == "aborted":
                                raise JournalError("Aborted operation cannot restart")
                            if old.targets != tuple((t["kind"], t["target_id"]) for t in targets or []):
                                raise JournalError("Operation targets differ")
                            return
                    else:
                        wanted = "finalized" if kind == "finalize" else "aborted"
                        if old is not None and old.status == wanted:
                            return
                        if old is None or old.status != "pending":
                            raise JournalError("Operation is not pending")
                    if cp.checkpoint.seq == MAX_SEQUENCE:
                        raise JournalUnavailable("Indexed journal sequence exhausted")
                    rec = {"v": VERSION, "seq": cp.checkpoint.seq + 1, "type": kind, "op_id": op,
                           "at": _utc_now(), "prev": cp.checkpoint.head}
                    if kind == "prepare":
                        rec["targets"] = targets
                    rec["hash"] = record_hash(rec)
                    candidate, store = self._plan(cp, rec, deadline, store)
                    self.records.create(rec["seq"], _encode(rec), deadline)
                    store.persist()
                    if self._read_record(rec["seq"], deadline) != rec:
                        raise JournalCorrupt("Staged record disappeared or changed")
                    self.anchor.publish(cp, candidate, deadline)
                    return  # publication has independently confirmed the exact receipt
                except JournalUnavailable:
                    _timeout(deadline)
            raise JournalUnavailable("Indexed journal write not confirmed")
        finally:
            self._lock.release()

    def recover(self) -> None:
        """Explicitly finish a durable but unanchored record; never change its meaning."""
        deadline = time.monotonic() + OP_SECONDS
        if not self._lock.acquire(timeout=OP_SECONDS):
            raise JournalUnavailable("Indexed journal busy")
        try:
            for _ in range(ATTEMPTS):
                try:
                    cp = self._tip(deadline)
                    tail = self._tail(cp, deadline)
                    if tail is None:
                        return
                    self._complete(cp, tail, deadline)
                    return
                except JournalUnavailable:
                    _timeout(deadline)
            raise JournalUnavailable("Indexed journal recovery not confirmed")
        finally:
            self._lock.release()

    def state(self) -> JournalState:
        """Full read-only audit against the independent anchor, including historical nodes."""
        deadline = time.monotonic() + self.audit_seconds
        if not self._lock.acquire(timeout=self.audit_seconds):
            raise JournalUnavailable("Indexed journal busy")
        try:
            for _ in range(ATTEMPTS):
                try:
                    tip = self._tip(deadline)
                    if self._tail(tip, deadline) is not None:
                        raise JournalUnavailable("Unanchored record requires explicit recovery")
                    inventory = self._audit_inventory(tip, deadline)
                    maps = self._inventory_maps(inventory, tip)
                    if maps is None:
                        if self.anchor.read(deadline) != tip or self._audit_inventory(tip, deadline) != inventory:
                            continue
                        if self._tail(tip, deadline) is not None:
                            raise JournalUnavailable("Unanchored record requires explicit recovery")
                        raise JournalCorrupt("Indexed journal full inventory differs from anchor")
                    record_objects, anchor_objects, node_objects = maps
                    records = []
                    cp = IndexedCheckpoint()
                    genesis = self.anchor.slots.read_pinned(0, anchor_objects[0], deadline)
                    if AnchorReceipt.decode(genesis, 0) != AnchorReceipt(cp, None):
                        raise JournalCorrupt("Audited anchor genesis differs")
                    store = _AuditStore(self.nodes, self.objects, node_objects, deadline)
                    index = OperationIndex(store)
                    for seq in range(1, tip.checkpoint.seq + 1):
                        _timeout(deadline)
                        record = self._decode_record(seq, self.records.read_pinned(seq, record_objects[seq], deadline))
                        previous = cp.digest
                        cp = index.advance(cp, record)
                        anchor_data = self.anchor.slots.read_pinned(seq, anchor_objects[seq], deadline)
                        if AnchorReceipt.decode(anchor_data, seq) != AnchorReceipt(cp, previous):
                            raise JournalCorrupt("Historical anchor receipt differs")
                        records.append(record)
                    if cp != tip or store.seen != set(node_objects):
                        raise JournalCorrupt("Audited checkpoint or index inventory differs from anchor")
                    if (self._audit_inventory(tip, deadline) != inventory or self.anchor.read(deadline) != tip
                            or self._tail(tip, deadline) is not None):
                        continue
                    state = replay(records, tip.checkpoint)
                    _timeout(deadline)
                    return state
                except JournalConflict:
                    _timeout(deadline)
            raise JournalUnavailable("Indexed journal audit did not stabilize")
        finally:
            self._lock.release()
