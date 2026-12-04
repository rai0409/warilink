import json
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import pytest

from app.ops.deletion_journal import (
    EMPTY,
    JournalConfigError,
    JournalCorrupt,
    JournalError,
    JournalUnavailable,
    LocalDirJournal,
    record_hash,
    verify_checkpoint,
)
from app.ops.gcs_journal import GCSJournal
from app.ops.gcs_storage import GCSLocation
from tests.ops.gcs_fake import FakeObjects

RECORDS = GCSLocation("records-bucket", "journal")
HEAD = GCSLocation("heads-bucket", "journal")
HK = (HEAD.bucket, "journal/HEAD")
RK = (RECORDS.bucket, "journal/records/000000000001.json")


@pytest.fixture
def backend():
    f = FakeObjects()
    f.write(HEAD, HK[1], json.dumps(EMPTY.to_json()).encode(), 0, 0)
    return f


def journal(backend):
    return GCSJournal(RECORDS, HEAD, objects=backend)


def target():
    return [("identity", uuid.uuid4())]


def test_genesis_and_idempotence(backend):
    j = journal(backend)
    assert j.state().checkpoint == EMPTY
    op, t = uuid.uuid4(), target()
    j.prepare(op, t)
    j.prepare(op, t)
    with pytest.raises(JournalError):
        j.prepare(op, target())
    j.finalize(op)
    j.finalize(op)
    j.prepare(op, t)
    assert len(j.state().records) == 2
    assert j.state().finalized[str(op)] == [(t[0][0], str(t[0][1]))]
    other = uuid.uuid4()
    j.prepare(other, target())
    j.abort(other)
    j.abort(other)
    with pytest.raises(JournalError):
        j.finalize(other)
    assert j.state().aborted == {str(other)}


def test_separate_buckets_and_explicit_genesis():
    with pytest.raises(JournalConfigError):
        GCSJournal(RECORDS, RECORDS)
    with pytest.raises(JournalCorrupt):
        journal(FakeObjects()).state()


def test_crash_repair_and_read_only_state(backend):
    j = journal(backend)
    op = uuid.uuid4()
    t = target()
    backend.fail_before = lambda loc, _: loc == HEAD
    with pytest.raises(JournalUnavailable):
        j.prepare(op, t)
    before = backend.writes
    assert str(op) in j.state().pending
    assert backend.writes == before
    with pytest.raises(JournalUnavailable):
        j.prepare(uuid.uuid4(), target())
    assert backend.writes == before
    backend.fail_before = None
    j.prepare(op, t)
    j.finalize(op)
    assert len(j.state().records) == 2


@pytest.mark.parametrize("where", [RECORDS, HEAD])
def test_lost_ack(backend, where):
    op, t = uuid.uuid4(), target()
    backend.fail_after = lambda loc, _: loc == where
    journal(backend).prepare(op, t)
    assert len(journal(backend).state().records) == 1
    assert len(backend.history) == 3


@pytest.mark.parametrize("shared", [False, True])
def test_concurrent_writers(backend, shared):
    j = journal(backend)
    ops = [(uuid.uuid4(), target()) for _ in range(8)]

    def worker(pair):
        op, t = pair
        local = j if shared else journal(backend)
        # Caller may safely retry bounded transient conflicts.
        for _ in range(8):
            try:
                local.prepare(op, t)
                local.finalize(op)
                return
            except JournalUnavailable:
                continue
        pytest.fail("writer did not complete")

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(worker, ops))
    state = j.state()
    assert len(state.records) == 16
    assert len(state.finalized) == 8
    assert not state.pending
    assert [r["seq"] for r in state.records] == list(range(1, 17))
    assert [r["hash"] for r in state.records] == [record_hash(r) for r in state.records]


@pytest.mark.parametrize("damage", ["missing", "duplicate", "soft", "tamper", "head_missing", "head_rollback",
                                    "head_history", "noncurrent", "unknown", "duplicate_json", "timezone", "uuid"])
def test_corruption(backend, damage):
    j = journal(backend)
    j.prepare(uuid.uuid4(), target())
    g = backend.live[RK]
    h = backend.live[HK]
    if damage == "missing":
        del backend.live[RK]
        del backend.history[RK, g]
    elif damage == "duplicate":
        backend.history[RK, 42] = backend.history[RK, g]
    elif damage == "soft":
        backend.soft.add((RK, g))
    elif damage == "tamper":
        backend.history[RK, g] = b"{}"
    elif damage == "head_missing":
        del backend.live[HK]
    elif damage == "head_rollback":
        backend.live[HK] = 100000
    elif damage == "head_history":
        del backend.history[HK, 100000]
    elif damage == "noncurrent":
        del backend.live[RK]
    elif damage == "unknown":
        backend.write(RECORDS, "journal/unknown", b"{}", 0, 0)
    elif damage == "duplicate_json":
        backend.history[RK, g] = b'{"v":1,"v":1}'
    else:
        rec = json.loads(backend.history[RK, g])
        rec["at" if damage == "timezone" else "op_id"] = (
            datetime.now(UTC).replace(tzinfo=None).isoformat() if damage == "timezone" else "invalid"
        )
        rec["hash"] = record_hash(rec)
        backend.history[RK, g] = json.dumps(rec).encode()
        cp = {**EMPTY.to_json(), "seq": 1, "head": rec["hash"]}
        backend.history[HK, h] = json.dumps(cp).encode()
    with pytest.raises(JournalCorrupt):
        j.state()


def test_local_format_compatibility(backend, tmp_path):
    j = journal(backend)
    op, t = uuid.uuid4(), target()
    j.prepare(op, t)
    j.finalize(op)
    local = LocalDirJournal(tmp_path / "journal")
    local.prepare(op, t)
    local.finalize(op)
    a, b = j.state(), local.state()
    assert a.finalized == b.finalized
    assert set(a.records[0]) == set(b.records[0])
    assert set(a.checkpoint.to_json()) == set(b.checkpoint.to_json())
    verify_checkpoint(a, a.checkpoint)


def test_forced_record_cas_race(backend, monkeypatch):
    barrier = threading.Barrier(2, timeout=5)
    original = backend.write
    observed = set()
    guard = threading.Lock()

    def race(loc, name, data, generation, deadline):
        if loc == RECORDS and name == RK[1]:
            with guard:
                ident = threading.get_ident()
                first = ident not in observed
                observed.add(ident)
            if first:
                barrier.wait()
        return original(loc, name, data, generation, deadline)

    monkeypatch.setattr(backend, "write", race)
    ops = [uuid.uuid4(), uuid.uuid4()]
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda op: journal(backend).prepare(op, target()), ops))
    assert len(observed) == 2
    assert set(journal(backend).state().pending) == {str(op) for op in ops}


def test_reserved_close_capacity(backend, monkeypatch):
    monkeypatch.setattr("app.ops.gcs_journal.MAX_OBJECTS", 3)
    j = journal(backend)
    op = uuid.uuid4()
    j.prepare(op, target())
    with pytest.raises(JournalError, match="capacity"):
        j.prepare(uuid.uuid4(), target())
    j.finalize(op)
    assert len(j.state().records) == 2


def test_warm_append_reads_only_new_generations(backend):
    j = journal(backend)
    for _ in range(32):
        op = uuid.uuid4()
        j.prepare(op, target())
        j.finalize(op)
    before = backend.reads, backend.listings, backend.writes
    op = uuid.uuid4()
    j.prepare(op, target())
    j.finalize(op)
    delta = tuple(a - b for a, b in zip((backend.reads, backend.listings, backend.writes), before, strict=True))
    assert delta == (4, 48, 4)
    before = backend.reads
    st = j.state()
    assert len(st.records) == 66
    assert backend.reads - before == 133  # full restore/monitor read
    assert len(st.finalized) == 33


def test_warm_cache_detects_metadata_change(backend):
    j = journal(backend)
    op, t = uuid.uuid4(), target()
    j.prepare(op, t)
    key = (RK, backend.live[RK])
    backend.metagenerations[key] = 2
    backend.history[key] = b"{}"
    with pytest.raises(JournalCorrupt):
        j.prepare(op, t)


def test_warm_cache_detects_coherent_truncation(backend):
    j = journal(backend)
    j.prepare(uuid.uuid4(), target())
    del backend.history[RK, backend.live.pop(RK)]
    del backend.history[HK, backend.live[HK]]
    backend.live[HK] = 100000
    # A fresh reader sees valid genesis; the already verified instance must not.
    assert journal(backend).state().checkpoint == EMPTY
    with pytest.raises(JournalCorrupt, match="disappeared"):
        j.state()


def test_state_full_read_detects_same_version_test_corruption(backend):
    j = journal(backend)
    j.prepare(uuid.uuid4(), target())
    backend.history[RK, backend.live[RK]] = b"{}"
    with pytest.raises(JournalCorrupt):
        j.state()


def test_cache_budget_falls_back_to_full_reads(backend, monkeypatch):
    monkeypatch.setattr("app.ops.gcs_journal.MAX_CACHE_BYTES", 1)
    j = journal(backend)
    op, t = uuid.uuid4(), target()
    j.prepare(op, t)
    before = backend.reads
    j.prepare(op, t)
    assert backend.reads - before == 3
    assert not j._cache


def test_periodic_full_read(backend, monkeypatch):
    j = journal(backend)
    op, t = uuid.uuid4(), target()
    j.prepare(op, t)
    monkeypatch.setattr("app.ops.gcs_journal.FULL_SCAN_SECONDS", 0)
    before = backend.reads
    j.prepare(op, t)
    assert backend.reads - before == 3


def test_state_return_cannot_poison_cache(backend):
    j = journal(backend)
    op, t = uuid.uuid4(), target()
    j.prepare(op, t)
    st = j.state()
    st.records.clear()
    st.pending.clear()
    j.finalize(op)
    assert str(op) in j.state().finalized
