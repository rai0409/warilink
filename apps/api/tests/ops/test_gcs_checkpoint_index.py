import hashlib
import json
import uuid
from pathlib import Path

import pytest

from app.ops.deletion_journal import JournalCorrupt, JournalUnavailable, record_hash, replay, verify_checkpoint
from app.ops.gcs_checkpoint_index import IndexedCheckpoint, OperationIndex


class Store:
    def __init__(self):
        self.nodes = {}
        self.reads = self.writes = 0
        self.fail_at = None

    def get(self, digest):
        self.reads += 1
        if digest not in self.nodes:
            raise JournalUnavailable("missing node")
        return self.nodes[digest]

    def put(self, digest, data):
        self.writes += 1
        if self.fail_at == self.writes:
            raise JournalUnavailable("write failure")
        assert hashlib.sha256(data).hexdigest() == digest
        assert self.nodes.setdefault(digest, data) == data


class DiskStore:
    """Offline serialization/reopen fixture, not a GCS or fsync durability test."""

    def __init__(self, root: Path):
        self.root = root

    def get(self, digest):
        return (self.root / digest).read_bytes()

    def put(self, digest, data):
        p = self.root / digest
        try:
            with p.open("xb") as f:
                f.write(data)
        except FileExistsError:
            assert p.read_bytes() == data


def record(cp, kind, op, target=None):
    r = {"v": 1, "seq": cp.checkpoint.seq + 1, "prev": cp.checkpoint.head,
         "type": kind, "op_id": str(op), "at": "2026-11-29T00:00:00+00:00"}
    if kind == "prepare":
        r["targets"] = [{"kind": "identity", "target_id": str(target or op)}]
    r["hash"] = record_hash(r)
    return r


def test_replay_equivalence_beyond_old_limit():
    store = Store()
    index = OperationIndex(store)
    cp = IndexedCheckpoint()
    records = []
    checkpoints = [cp]
    ops = [uuid.uuid5(uuid.NAMESPACE_OID, str(i)) for i in range(1024)]
    for i, op in enumerate(ops):
        kinds = ["prepare"] if i % 11 == 0 else ["prepare", "abort" if i % 7 == 0 else "finalize"]
        for kind in kinds:
            r = record(cp, kind, op)
            store.reads = store.writes = 0
            cp = index.advance(cp, r)
            assert store.reads <= 33 and store.writes <= 33
            records.append(r)
            checkpoints.append(cp)
    assert cp.checkpoint.seq > 1023
    state = replay(records, cp.checkpoint)
    assert (cp.pending, cp.finalized, cp.aborted) == (len(state.pending), len(state.finalized), len(state.aborted))
    for op in ops:
        key = str(op)
        v = index.lookup(cp, key)
        assert v is not None
        if key in state.pending:
            assert v.status == "pending" and v.targets == tuple(state.pending[key][0])
        elif key in state.finalized:
            assert v.status == "finalized" and v.targets == tuple(state.finalized[key])
        else:
            assert key in state.aborted and v.status == "aborted"
    for old in (checkpoints[0], checkpoints[1], checkpoints[512]):
        verify_checkpoint(state, old.checkpoint)
    assert index.lookup(checkpoints[0], str(ops[0])) is None
    assert index.lookup(checkpoints[1], str(ops[0])).status == "pending"
    assert index.lookup(cp, str(uuid.uuid4())) is None


def test_reopen_and_external_root_pin(tmp_path):
    index = OperationIndex(DiskStore(tmp_path))
    old = IndexedCheckpoint()
    op = uuid.uuid4()
    cp = index.advance(old, record(old, "prepare", op))
    final = index.advance(cp, record(cp, "finalize", op))
    reopened = OperationIndex(DiskStore(tmp_path))
    pinned = IndexedCheckpoint.decode(final.encode(), final.digest)
    assert reopened.lookup(pinned, str(op)).status == "finalized"
    assert reopened.lookup(cp, str(op)).status == "pending"
    with pytest.raises(JournalCorrupt):
        IndexedCheckpoint.decode(cp.encode(), final.digest)
    # A stale but valid digest is not proof of freshness; the external pin is mandatory.
    assert IndexedCheckpoint.decode(cp.encode(), cp.digest) == cp


def test_worst_case_shared_prefix_and_immutable_old_root():
    store = Store()
    index = OperationIndex(store)
    cp = IndexedCheckpoint()
    a, b = uuid.UUID(int=1), uuid.UUID(int=2)
    one = index.advance(cp, record(cp, "prepare", a))
    store.reads = store.writes = 0
    two = index.advance(one, record(one, "prepare", b))
    assert store.reads <= 33 and store.writes == 33
    assert index.lookup(one, str(b)) is None
    assert index.lookup(two, str(a)).status == "pending"
    store.reads = store.writes = 0
    three = index.advance(two, record(two, "abort", a))
    assert store.reads == 33 and store.writes == 33
    assert index.lookup(three, str(a)).status == "aborted"
    assert index.lookup(two, str(a)).status == "pending"


@pytest.mark.parametrize("mode", ["duplicate", "close_missing", "bad_hash", "bad_seq"])
def test_invalid_record_rejected_without_writes(mode):
    store = Store()
    index = OperationIndex(store)
    cp = IndexedCheckpoint()
    op = uuid.uuid4()
    cp = index.advance(cp, record(cp, "prepare", op))
    r = record(cp, "prepare" if mode == "duplicate" else "finalize", uuid.uuid4() if mode == "close_missing" else op)
    if mode == "bad_hash":
        r["hash"] = "0" * 64
    if mode == "bad_seq":
        r["seq"] += 1
        r["hash"] = record_hash(r)
    old = store.writes
    with pytest.raises(JournalCorrupt):
        index.advance(cp, r)
    assert store.writes == old


@pytest.mark.parametrize("damage", ["missing", "tamper"])
def test_node_damage(damage):
    store = Store()
    index = OperationIndex(store)
    cp = IndexedCheckpoint()
    op = uuid.uuid4()
    cp = index.advance(cp, record(cp, "prepare", op))
    if damage == "missing":
        del store.nodes[cp.root]
        exc = JournalUnavailable
    else:
        store.nodes[cp.root] += b" "
        exc = JournalCorrupt
    with pytest.raises(exc):
        index.lookup(cp, str(op))


def test_partial_node_write_never_mutates_old_root():
    store = Store()
    index = OperationIndex(store)
    cp = IndexedCheckpoint()
    op = uuid.UUID(int=1)
    cp = index.advance(cp, record(cp, "prepare", op))
    r = record(cp, "prepare", uuid.UUID(int=2))
    store.fail_at = store.writes + 3
    with pytest.raises(JournalUnavailable):
        index.advance(cp, r)
    assert index.lookup(cp, str(op)).status == "pending"
    assert index.lookup(cp, r["op_id"]) is None
    store.fail_at = None
    assert index.lookup(index.advance(cp, r), r["op_id"]).status == "pending"


def test_unvisited_subtree_requires_full_audit():
    store = Store()
    index = OperationIndex(store)
    cp = IndexedCheckpoint()
    a, b = uuid.UUID(int=1), uuid.UUID(int=1 << 124)
    cp = index.advance(cp, record(cp, "prepare", a))
    cp = index.advance(cp, record(cp, "prepare", b))
    branch = json.loads(store.nodes[cp.root])
    del store.nodes[branch["children"]["1"]]
    # A point proof authenticates only the selected path, not availability of all nodes.
    assert index.lookup(cp, str(a)).status == "pending"
    with pytest.raises(JournalUnavailable):
        index.lookup(cp, str(b))
