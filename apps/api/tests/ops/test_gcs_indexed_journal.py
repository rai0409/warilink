"""Offline indexed journal integration; independent fake authority, not live IAM evidence."""
from __future__ import annotations

import copy
import hashlib
import json
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.ops.deletion_journal import (
    EMPTY,
    JournalConfigError,
    JournalCorrupt,
    JournalError,
    JournalUnavailable,
    record_hash,
    verify_checkpoint,
)
from app.ops.gcs_checkpoint_index import IndexedCheckpoint
from app.ops.gcs_indexed_journal import AnchorReceipt, IndexedGCSJournal, _AuditStore
from app.ops.gcs_journal import ObjectVersion
from app.ops.gcs_storage import GCSLocation
from tests.ops.gcs_fake import FakeObjects

RECORDS = GCSLocation("records-bucket", "indexed-journal")
NODES = GCSLocation("nodes-bucket", "indexed-journal")
ANCHOR = GCSLocation("anchor-bucket", "indexed-journal")
GENESIS_KEY = f"{ANCHOR.prefix}/anchors/0/receipt.json"


def new_journal(data, authority):
    return IndexedGCSJournal(RECORDS, NODES, ANCHOR, objects=data, anchor_objects=authority)


def setup(factory=FakeObjects):
    data, authority = factory(), factory()
    authority.write(ANCHOR, GENESIS_KEY, AnchorReceipt(IndexedCheckpoint(), None).encode(), 0, 0)
    return data, authority, new_journal(data, authority)


def target(op):
    return [("identity", op)]


def record_key(seq):
    return RECORDS.bucket, f"{RECORDS.prefix}/records/{seq}/record.json"


def anchor_key(seq):
    return ANCHOR.bucket, f"{ANCHOR.prefix}/anchors/{seq}/receipt.json"


def drop(backend, key):
    generation = backend.live.pop(key)
    del backend.history[key, generation]


def snapshot(backend):
    return copy.deepcopy((backend.live, backend.history, backend.soft, backend.metagenerations))


def rollback(backend, old):
    backend.live, backend.history, backend.soft, backend.metagenerations = copy.deepcopy(old)


def test_existing_contract_and_readonly_audit():
    data, authority, j = setup()
    a, b, c = (uuid.uuid4() for _ in range(3))
    j.prepare(a, target(a))
    j.prepare(a, target(a))
    with pytest.raises(JournalError):
        j.prepare(a, target(b))
    cp = j.state().checkpoint
    j.prepare(b, target(b))
    j.prepare(c, target(c))
    j.finalize(a)
    j.finalize(a)
    j.prepare(a, target(a))
    j.abort(b)
    j.abort(b)
    with pytest.raises(JournalError):
        j.prepare(b, target(b))
    with pytest.raises(JournalError):
        j.finalize(b)
    with pytest.raises(JournalError):
        j.abort(uuid.uuid4())
    writes = data.writes, authority.writes
    st = new_journal(data, authority).state()
    assert (data.writes, authority.writes) == writes
    assert st.checkpoint.seq == 5 and len(st.records) == 5
    assert st.finalized == {str(a): [("identity", str(a))]}
    assert set(st.pending) == {str(c)} and st.aborted == {str(b)}
    assert st.finalized_targets() == [("identity", str(a))]
    assert all(r["hash"] == record_hash(r) for r in st.records)
    verify_checkpoint(st, cp)


def test_explicit_genesis_and_separate_adapters():
    data, authority = FakeObjects(), FakeObjects()
    with pytest.raises(JournalConfigError):
        IndexedGCSJournal(RECORDS, RECORDS, ANCHOR, objects=data, anchor_objects=authority)
    with pytest.raises(JournalConfigError):
        new_journal(data, data)
    j = new_journal(data, authority)
    with pytest.raises(JournalCorrupt):
        j.prepare(uuid.uuid4(), target(uuid.uuid4()))
    assert data.writes == authority.writes == 0


@pytest.mark.parametrize("stage", ["records", "nodes", "anchor"])
@pytest.mark.parametrize("when", ["before", "after"])
def test_interrupted_prepare_and_ack_loss(stage, when):
    data, authority, j = setup()
    op = uuid.uuid4()
    backend, bucket = ((authority, ANCHOR.bucket) if stage == "anchor" else
                       (data, RECORDS.bucket if stage == "records" else NODES.bucket))
    setattr(backend, f"fail_{when}", lambda loc, name: loc.bucket == bucket)
    if when == "after":
        j.prepare(op, target(op))
        assert j.state().checkpoint.seq == 1
    else:
        with pytest.raises(JournalUnavailable):
            j.prepare(op, target(op))
        before = data.writes, authority.writes
        if stage == "records":
            assert j.state().checkpoint == EMPTY
        else:
            with pytest.raises(JournalUnavailable, match="Unanchored"):
                j.state()
        assert (data.writes, authority.writes) == before
    setattr(backend, f"fail_{when}", None)
    reopened = new_journal(data, authority)
    reopened.recover()
    reopened.prepare(op, target(op))
    reopened.finalize(op)
    assert reopened.state().checkpoint.seq == 2
    assert str(op) in reopened.state().finalized


@pytest.mark.parametrize("close", ["finalize", "abort"])
def test_close_requires_anchor_and_explicit_recovery(close):
    data, authority, j = setup()
    op = uuid.uuid4()
    j.prepare(op, target(op))
    authority.fail_before = lambda loc, name: True
    with pytest.raises(JournalUnavailable):
        getattr(j, close)(op)
    writes = data.writes, authority.writes
    with pytest.raises(JournalUnavailable, match="Unanchored"):
        new_journal(data, authority).state()
    assert (data.writes, authority.writes) == writes
    authority.fail_before = None
    j = new_journal(data, authority)
    j.recover()
    getattr(j, close)(op)
    st = j.state()
    assert len(st.records) == 2 and not st.pending
    assert str(op) in (st.finalized if close == "finalize" else st.aborted)


def test_cold_reader_rejects_coherent_data_rollback_with_intact_authority():
    data, authority, j = setup()
    op = uuid.uuid4()
    j.prepare(op, target(op))
    old = snapshot(data)
    j.finalize(op)
    rollback(data, old)
    cold = new_journal(data, authority)
    before = data.writes, authority.writes
    with pytest.raises(JournalCorrupt, match="Anchored record"):
        cold.state()
    with pytest.raises(JournalCorrupt, match="Anchored record"):
        cold.prepare(uuid.uuid4(), target(op))
    assert (data.writes, authority.writes) == before


def test_authority_rollback_trust_boundary_and_warm_high_water():
    data, authority, j = setup()
    old_data, old_authority = snapshot(data), snapshot(authority)
    op = uuid.uuid4()
    j.prepare(op, target(op))
    rollback(data, old_data)
    rollback(authority, old_authority)
    with pytest.raises(JournalCorrupt, match="anchor receipt missing"):
        j.state()
    # Explicit limitation: if the independent authority itself can be rolled
    # back, a fresh process cannot distinguish a genuine empty installation.
    assert new_journal(data, authority).state().checkpoint == EMPTY


@pytest.mark.parametrize("damage", ["historical_record", "tip_record", "soft", "generation", "node",
                                    "anchor_gap", "unknown_record", "unknown_anchor", "unknown_node"])
def test_full_audit_detects_corruption_without_repair(damage):
    data, authority, j = setup()
    op = uuid.uuid4()
    j.prepare(op, target(op))
    j.finalize(op)
    key = record_key(1)
    gen = data.live[key]
    if damage == "historical_record":
        drop(data, key)
    elif damage == "tip_record":
        drop(data, record_key(2))
    elif damage == "soft":
        data.soft.add((key, gen))
    elif damage == "generation":
        data.history[key, 42] = data.history[key, gen]
    elif damage == "node":
        node_key = next(k for k in data.live if k[0] == NODES.bucket)
        data.history[node_key, data.live[node_key]] = b"{}"
    elif damage == "anchor_gap":
        drop(authority, anchor_key(1))
    elif damage == "unknown_record":
        data.write(RECORDS, f"{RECORDS.prefix}/unknown", b"{}", 0, 0)
    elif damage == "unknown_anchor":
        authority.write(ANCHOR, f"{ANCHOR.prefix}/unknown", b"{}", 0, 0)
    else:
        data.write(NODES, f"{NODES.prefix}/unknown", b"{}", 0, 0)
    writes = data.writes, authority.writes
    with pytest.raises((JournalCorrupt, JournalUnavailable)):
        new_journal(data, authority).state()
    assert (data.writes, authority.writes) == writes


def test_rehashed_tip_cannot_replace_anchored_record():
    data, authority, j = setup()
    op = uuid.uuid4()
    j.prepare(op, target(op))
    key = record_key(1)
    generation = data.live[key]
    record = json.loads(data.history[key, generation])
    record["targets"][0]["target_id"] = str(uuid.uuid4())
    record["hash"] = record_hash(record)
    data.history[key, generation] = json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
    with pytest.raises(JournalCorrupt, match="Anchored record"):
        new_journal(data, authority).state()


def test_missing_current_index_node_blocks_mutation():
    data, authority, j = setup()
    op = uuid.uuid4()
    j.prepare(op, target(op))
    key = next(k for k in data.live if k[0] == NODES.bucket)
    drop(data, key)
    before = data.writes, authority.writes
    with pytest.raises(JournalUnavailable):
        new_journal(data, authority).finalize(op)
    assert (data.writes, authority.writes) == before


def test_no_multiple_unanchored_records_repair():
    data, authority, j = setup()
    op = uuid.uuid4()
    j.prepare(op, target(op))
    j.finalize(op)
    drop(authority, anchor_key(2))
    drop(authority, anchor_key(1))
    cold = new_journal(data, authority)
    before = data.writes, authority.writes
    with pytest.raises(JournalCorrupt, match="Multiple unanchored"):
        cold.recover()
    assert (data.writes, authority.writes) == before


def test_oversized_record_rejected_before_durable_write():
    data, authority, j = setup()
    op = uuid.uuid4()
    before = data.writes, authority.writes
    with pytest.raises(JournalUnavailable):
        j.prepare(op, [("identity", uuid.uuid4()) for _ in range(3000)])
    assert (data.writes, authority.writes) == before
    assert j.state().checkpoint == EMPTY


def test_representational_close_reserve(monkeypatch):
    data, authority, j = setup()
    monkeypatch.setattr("app.ops.gcs_indexed_journal.MAX_SEQUENCE", 3)
    a, b = uuid.uuid4(), uuid.uuid4()
    j.prepare(a, target(a))
    before = data.writes, authority.writes
    with pytest.raises(JournalUnavailable):
        j.prepare(b, target(b))
    assert (data.writes, authority.writes) == before
    j.finalize(a)
    assert j.state().checkpoint.seq == 2


def test_concurrent_record_cas_and_independent_writers(monkeypatch):
    data, authority, j = setup()
    original = data.write
    barrier = threading.Barrier(2, timeout=5)
    seen = set()
    guard = threading.Lock()

    def race(loc, name, content, generation, deadline):
        if (loc.bucket, name) == record_key(1):
            with guard:
                ident = threading.get_ident()
                first = ident not in seen
                seen.add(ident)
            if first:
                barrier.wait()
        return original(loc, name, content, generation, deadline)

    monkeypatch.setattr(data, "write", race)
    ops = [uuid.uuid4(), uuid.uuid4()]

    def worker(op):
        instance = new_journal(data, authority)
        for _ in range(8):
            try:
                instance.prepare(op, target(op))
                instance.finalize(op)
                return
            except JournalUnavailable:
                continue
        pytest.fail("writer did not complete")

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(worker, ops))
    st = j.state()
    assert len(seen) == 2 and st.checkpoint.seq == 4
    assert set(st.finalized) == set(map(str, ops)) and not st.pending
    assert len(authority.history) == 5  # genesis + four immutable receipts


class FastScopedObjects(FakeObjects):
    """Same generation model, indexed exact namespaces for a synthetic scale test.

    Broad audit listings still enumerate the complete fake history. This fixture
    is not latency, pagination, IAM, or actual GCS evidence.
    """

    def __init__(self):
        super().__init__()
        self.scopes = {}
        self.audit_calls = 0
        self.max_scoped_objects = 0

    def write(self, loc, name, data, generation, deadline):
        key = loc.bucket, name
        with self.lock:
            try:
                super().write(loc, name, data, generation, deadline)
            finally:
                current = self.live.get(key)
                if current is not None:
                    scope = loc.bucket, name.rsplit("/", 1)[0]
                    self.scopes.setdefault(scope, set()).add((key, current))

    def listing(self, loc, mode, deadline):
        with self.lock:
            self.listings += 1
            keys = self.scopes.get((loc.bucket, loc.prefix), ())
            result = tuple(sorted(ObjectVersion(k[1], g, self.metagenerations.get((k, g), 1))
                                  for k, g in keys
                                  if ((mode == "live" and self.live.get(k) == g)
                                      or (mode == "versions" and (k, g) in self.history)
                                      or (mode == "soft" and (k, g) in self.soft))))
            self.max_scoped_objects = max(self.max_scoped_objects, len(result))
            return result

    def audit_listing(self, loc, mode, deadline, max_objects):
        self.audit_calls += 1
        result = FakeObjects.listing(self, loc, mode, deadline)
        if len(result) > max_objects:
            raise JournalUnavailable("audit inventory limit exceeded")
        return result


def _counts(data, authority):
    return (data.listings + authority.listings, data.reads + authority.reads,
            data.writes + authority.writes, data.audit_calls + authority.audit_calls)


def _delta(before, after):
    listings, reads, writes, audits = (b - a for a, b in zip(before, after, strict=True))
    return {"list_calls": listings, "read_calls": reads, "write_calls": writes, "audit_list_calls": audits,
            "http_lower_bound": listings + 2 * reads + writes}


def capacity_benchmark(operations=520):
    assert type(operations) is int and operations > 0
    data, authority, j = setup(FastScopedObjects)
    started = time.monotonic()
    measured = {}
    for n in range(operations):
        # Disperse deterministic IDs through the radix tree.
        op = uuid.uuid5(uuid.NAMESPACE_URL, f"warilink-indexed-scale:{n}")
        before = _counts(data, authority)
        j.prepare(op, target(op))
        j.finalize(op)
        if n in (7, 127, 511, 519, 2047, 5119, operations - 1):
            measured[str(2 * (n + 1))] = _delta(before, _counts(data, authority))
    assert data.audit_calls == authority.audit_calls == 0
    cold = new_journal(data, authority)
    op = uuid.uuid5(uuid.NAMESPACE_URL, f"warilink-indexed-scale:{operations - 1}")
    before = _counts(data, authority)
    cold.finalize(op)  # cold, idempotent lookup; no append
    cold_lookup = _delta(before, _counts(data, authority))
    assert cold_lookup["write_calls"] == cold_lookup["audit_list_calls"] == 0
    before = _counts(data, authority)
    st = cold.state()
    audit = _delta(before, _counts(data, authority))
    assert st.checkpoint.seq == len(st.records) == 2 * operations
    assert len(st.finalized) == operations and not st.pending
    assert audit["write_calls"] == 0
    verify_checkpoint(st, st.checkpoint)
    assert max(data.max_scoped_objects, authority.max_scoped_objects) == 1
    return {"scope": "synthetic_indexed_journal_not_live_gcs", "records": len(st.records),
            "finalized": len(st.finalized), "warm_prepare_finalize": measured,
            "cold_idempotent_finalize": cold_lookup, "full_audit": audit,
            "max_scoped_objects": 1, "anchor_receipts": len(authority.history),
            "index_nodes": sum(k[0] == NODES.bucket for k in data.live),
            "elapsed_seconds": round(time.monotonic() - started, 3)}


def test_integrated_capacity_beyond_legacy_limit():
    report = capacity_benchmark()
    assert report["records"] == 1040 and report["finalized"] == 520
    assert report["anchor_receipts"] == 1041
    assert report["warm_prepare_finalize"]["1040"]["audit_list_calls"] == 0


def test_warm_anchor_unchanged_tip_uses_one_next_probe(monkeypatch):
    data, authority, j = setup()
    op = uuid.uuid4()
    j.prepare(op, target(op))
    j.finalize(op)
    probes = []
    original = j.anchor.slots.read

    def observed(seq, deadline):
        probes.append(seq)
        return original(seq, deadline)

    monkeypatch.setattr(j.anchor.slots, "read", observed)
    assert j.anchor.read(time.monotonic() + 5).checkpoint.seq == 2
    assert probes == [0, 2, 1, 3]
    # No cross-instance stale negative cache: the very next read sees an append.
    other = new_journal(data, authority)
    new = uuid.uuid4()
    other.prepare(new, target(new))
    assert j.anchor.read(time.monotonic() + 5).checkpoint.seq == 3


@pytest.mark.parametrize("seq", [0, 1, 2])
def test_warm_anchor_validates_genesis_predecessor_and_high_water(seq):
    data, authority, j = setup()
    op = uuid.uuid4()
    j.prepare(op, target(op))
    j.finalize(op)
    drop(authority, anchor_key(seq))
    before = data.writes, authority.writes
    with pytest.raises(JournalCorrupt):
        j.finalize(op)
    assert (data.writes, authority.writes) == before


def test_audit_lru_retains_recent_nodes_and_checks_evicted_bytes(monkeypatch):
    data = FakeObjects()
    values = [b"aaa", b"bbb", b"ccc"]
    digests = [hashlib.sha256(v).hexdigest() for v in values]
    inventory = {}
    for digest, value in zip(digests, values, strict=True):
        loc = GCSLocation(NODES.bucket, f"{NODES.prefix}/nodes/{digest}")
        data.write(loc, loc.prefix + "/node", value, 0, 0)
        inventory[digest] = data.listing(loc, "live", 0)[0]
    monkeypatch.setattr("app.ops.gcs_indexed_journal.AUDIT_CACHE_BYTES", 6)
    store = _AuditStore(NODES, data, inventory, time.monotonic() + 5)
    a, b, c = digests
    assert store.get(a) == values[0]
    assert store.get(b) == values[1]
    assert store.get(a) == values[0]
    assert store.get(c) == values[2]
    assert list(store.cache) == [a, c] and store.used == 6 and data.reads == 3
    assert store.seen == set(digests)
    obj = inventory[b]
    data.history[(NODES.bucket, obj.name), obj.generation] = b"bad"
    with pytest.raises(JournalCorrupt, match="digest differs"):
        store.get(b)
    assert store.used == 6


def test_audit_lru_oversize_node_is_verified_without_caching(monkeypatch):
    data = FakeObjects()
    value = b"abc"
    digest = hashlib.sha256(value).hexdigest()
    loc = GCSLocation(NODES.bucket, f"{NODES.prefix}/nodes/{digest}")
    data.write(loc, loc.prefix + "/node", value, 0, 0)
    monkeypatch.setattr("app.ops.gcs_indexed_journal.AUDIT_CACHE_BYTES", 2)
    store = _AuditStore(NODES, data, {digest: data.listing(loc, "live", 0)[0]}, time.monotonic() + 5)
    assert store.get(digest) == store.get(digest) == value
    assert not store.cache and store.used == 0 and data.reads == 2
    assert store.seen == {digest}
