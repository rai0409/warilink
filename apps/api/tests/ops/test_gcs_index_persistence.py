import hashlib
import time
import uuid

import pytest

from app.ops.deletion_journal import Checkpoint, JournalConflict, JournalCorrupt, JournalUnavailable
from app.ops.gcs_checkpoint_index import IndexedCheckpoint, OperationIndex
from app.ops.gcs_index_persistence import GCSNodeStore, IndexedCheckpointPublisher
from app.ops.gcs_storage import GCSLocation
from tests.ops.gcs_fake import FakeObjects
from tests.ops.test_gcs_checkpoint_index import record

NODES = GCSLocation("records-bucket", "derived-index")
HEAD = GCSLocation("head-bucket", "derived-index")


def deadline():
    return time.monotonic() + 120


def setup():
    objects = FakeObjects()
    cp = IndexedCheckpoint()
    objects.write(HEAD, HEAD.prefix + "/HEAD", cp.encode(), 0, deadline())
    return objects, IndexedCheckpointPublisher(NODES, HEAD, objects=objects), cp


def advance(publisher, cp, kind, op):
    r = record(cp, kind, op)
    return publisher.publish(cp, r, Checkpoint(r["seq"], r["hash"]), deadline()), r


def test_publish_reopen_and_audit():
    objects, publisher, cp = setup()
    op = uuid.uuid4()
    one, first = advance(publisher, cp, "prepare", op)
    two, second = advance(publisher, one, "finalize", op)
    reopened = IndexedCheckpointPublisher(NODES, HEAD, objects=objects)
    assert reopened.read_pinned(two.digest, deadline()) == two
    assert OperationIndex(GCSNodeStore(NODES, objects, deadline())).lookup(two, str(op)).status == "finalized"
    writes = objects.writes
    reopened.audit(two, [first, second], deadline())
    assert objects.writes == writes
    with pytest.raises(JournalCorrupt):
        reopened.read_pinned(one.digest, deadline())


def test_head_ack_loss_and_idempotent_retry():
    objects, publisher, cp = setup()
    objects.fail_after = lambda loc, name: loc == HEAD
    next_cp, r = advance(publisher, cp, "prepare", uuid.uuid4())
    writes = objects.writes
    assert publisher.publish(cp, r, next_cp.checkpoint, deadline()) == next_cp
    assert objects.writes == writes


def test_node_ack_loss_and_head_failure_recovery():
    objects, publisher, cp = setup()
    objects.fail_after = lambda loc, name: loc.bucket == NODES.bucket
    objects.fail_before = lambda loc, name: loc == HEAD
    r = record(cp, "prepare", uuid.uuid4())
    proof = Checkpoint(r["seq"], r["hash"])
    with pytest.raises(JournalConflict):
        publisher.publish(cp, r, proof, deadline())
    assert publisher.read_pinned(cp.digest, deadline()) == cp
    objects.fail_before = None
    next_cp = publisher.publish(cp, r, proof, deadline())
    assert next_cp.checkpoint == proof


def test_node_failure_never_publishes_head():
    objects, publisher, cp = setup()
    objects.fail_before = lambda loc, name: loc.bucket == NODES.bucket
    with pytest.raises(JournalUnavailable):
        advance(publisher, cp, "prepare", uuid.uuid4())
    assert publisher.read_pinned(cp.digest, deadline()) == cp


def test_wrong_proof_and_stale_publisher():
    objects, publisher, cp = setup()
    one, first = advance(publisher, cp, "prepare", uuid.uuid4())
    two, _ = advance(publisher, one, "prepare", uuid.uuid4())
    writes = objects.writes
    with pytest.raises(JournalCorrupt):
        publisher.publish(cp, first, two.checkpoint, deadline())
    with pytest.raises(JournalConflict):
        publisher.publish(cp, first, one.checkpoint, deadline())
    assert objects.writes == writes


def test_missing_head_never_initializes():
    objects = FakeObjects()
    publisher = IndexedCheckpointPublisher(NODES, HEAD, objects=objects)
    with pytest.raises(JournalCorrupt):
        advance(publisher, IndexedCheckpoint(), "prepare", uuid.uuid4())
    assert objects.writes == 0


@pytest.mark.parametrize("damage", ["tamper", "old_generation", "soft", "noncurrent"])
def test_node_damage_never_recreates(damage):
    objects = FakeObjects()
    store = GCSNodeStore(NODES, objects, deadline())
    data = b'{"fixture":1}'
    digest = hashlib.sha256(data).hexdigest()
    store.put(digest, data)
    key = (NODES.bucket, f"{NODES.prefix}/nodes/{digest}/node")
    generation = objects.live[key]
    if damage == "tamper":
        objects.history[key, generation] = b"tampered"
    elif damage == "old_generation":
        objects.history[key, generation + 1] = data
    elif damage == "soft":
        objects.soft.add((key, generation))
    else:
        del objects.live[key]
    writes = objects.writes
    with pytest.raises(JournalCorrupt):
        store.put(digest, data)
    assert objects.writes == writes


def test_audit_detects_missing_historical_node():
    objects, publisher, cp = setup()
    op = uuid.uuid4()
    one, first = advance(publisher, cp, "prepare", op)
    two, second = advance(publisher, one, "abort", op)
    key = (NODES.bucket, f"{NODES.prefix}/nodes/{one.root}/node")
    del objects.history[key, objects.live[key]]
    del objects.live[key]
    with pytest.raises(JournalUnavailable):
        publisher.audit(two, [first, second], deadline())


def test_competing_publishers_same_verified_record():
    objects, publisher, cp = setup()
    r = record(cp, "prepare", uuid.uuid4())
    proof = Checkpoint(r["seq"], r["hash"])
    other = IndexedCheckpointPublisher(NODES, HEAD, objects=objects)
    published = []

    def before_write(loc, _name):
        if loc != HEAD:
            return False
        objects.fail_before = None
        published.append(other.publish(cp, r, proof, deadline()))
        return False

    objects.fail_before = before_write
    assert publisher.publish(cp, r, proof, deadline()) == published[0]
    assert len([key for key, _ in objects.history if key[0] == HEAD.bucket]) == 2


def test_divergent_root_is_not_accepted_as_ack():
    objects, publisher, cp = setup()
    r = record(cp, "prepare", uuid.uuid4())
    other = record(cp, "prepare", uuid.uuid4())
    proof = Checkpoint(r["seq"], r["hash"])

    def before_write(loc, _name):
        if loc != HEAD:
            return False
        objects.fail_before = None
        publisher.publish(cp, other, Checkpoint(other["seq"], other["hash"]), deadline())
        return False

    objects.fail_before = before_write
    with pytest.raises(JournalConflict):
        publisher.publish(cp, r, proof, deadline())
    assert publisher._read_head(deadline()).value.checkpoint.head == other["hash"]


def test_valid_old_root_rollback_rejected_against_latest_pin():
    objects, publisher, cp = setup()
    latest, _ = advance(publisher, cp, "prepare", uuid.uuid4())
    key = (HEAD.bucket, HEAD.prefix + "/HEAD")
    objects.write(HEAD, key[1], cp.encode(), objects.live[key], deadline())
    with pytest.raises(JournalCorrupt):
        publisher.read_pinned(latest.digest, deadline())
