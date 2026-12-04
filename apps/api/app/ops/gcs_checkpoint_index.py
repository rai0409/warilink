"""Candidate authenticated operation index; not wired to GCS or the journal factory.

The caller must anchor a checkpoint's digest independently before trusting it.
A content hash authenticates bytes relative to that root, not freshness or availability.
Nodes are immutable; a caller may publish a root only after all its nodes are durable.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

from app.ops.deletion_journal import EMPTY, KINDS, Checkpoint, JournalCorrupt, JournalUnavailable, record_hash
from app.ops.gcs_journal import MAX_BYTES, _decode, _encode, _hex, _record, _uuid

INDEX_FORMAT = "warilink-deletion-operation-index-1"
MAX_DEPTH = 32  # UUID is 32 hex digits; each radix step consumes one digit.


class NodeStore(Protocol):
    def get(self, digest: str) -> bytes: ...

    def put(self, digest: str, data: bytes) -> None:
        """Create immutable bytes or verify identical existing bytes; return only on durability."""
        ...


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _utc(value: object) -> bool:
    try:
        return isinstance(value, str) and datetime.fromisoformat(value).utcoffset() == timedelta(0)
    except (TypeError, ValueError, OverflowError):
        return False


@dataclass(frozen=True)
class IndexedCheckpoint:
    checkpoint: Checkpoint = EMPTY
    root: str | None = None
    pending: int = 0
    finalized: int = 0
    aborted: int = 0

    def encode(self) -> bytes:
        cp = self.checkpoint
        if (type(cp.seq) is not int or cp.seq < 0 or not _hex(cp.head)
                or any(type(n) is not int or n < 0 for n in (self.pending, self.finalized, self.aborted))
                or cp.seq != self.pending + 2 * (self.finalized + self.aborted)
                or (cp.seq == 0 and (cp != EMPTY or self.root is not None))
                or (cp.seq != 0 and not _hex(self.root))):
            raise JournalCorrupt("Indexed checkpoint invalid")
        return _encode({"format": INDEX_FORMAT, "checkpoint": cp.to_json(), "root": self.root,
                        "pending": self.pending, "finalized": self.finalized, "aborted": self.aborted})

    @classmethod
    def decode(cls, data: bytes, expected_digest: str) -> IndexedCheckpoint:
        if not _hex(expected_digest) or _digest(data) != expected_digest:
            raise JournalCorrupt("Indexed checkpoint digest mismatch")
        value = _decode(data)
        if set(value) != {"format", "checkpoint", "root", "pending", "finalized", "aborted"}:
            raise JournalCorrupt("Indexed checkpoint fields invalid")
        if value["format"] != INDEX_FORMAT:
            raise JournalCorrupt("Indexed checkpoint format invalid")
        cp = value["checkpoint"]
        if not isinstance(cp, dict) or set(cp) != {"format", "seq", "head"}:
            raise JournalCorrupt("Indexed checkpoint fields invalid")
        result = cls(Checkpoint.from_json(cp), value["root"], value["pending"],
                     value["finalized"], value["aborted"])
        if result.encode() != data:
            raise JournalCorrupt("Indexed checkpoint encoding invalid")
        return result

    @property
    def digest(self) -> str:
        return _digest(self.encode())


@dataclass(frozen=True)
class Operation:
    op_id: str
    status: str
    targets: tuple[tuple[str, str], ...]
    at: str
    closed_at: str | None = None

    def node(self) -> dict:
        return {"kind": "leaf", "op_id": self.op_id, "status": self.status,
                "targets": [list(t) for t in self.targets], "at": self.at, "closed_at": self.closed_at}

    @classmethod
    def from_node(cls, n: dict) -> Operation:
        if (set(n) != {"kind", "op_id", "status", "targets", "at", "closed_at"}
                or n["kind"] != "leaf" or not _uuid(n["op_id"])
                or n["status"] not in ("pending", "finalized", "aborted") or not _utc(n["at"])
                or (n["status"] == "pending" and n["closed_at"] is not None)
                or (n["status"] != "pending" and not _utc(n["closed_at"]))
                or not isinstance(n["targets"], list) or not n["targets"]
                or any(not isinstance(t, list) or len(t) != 2 or t[0] not in KINDS
                       or not _uuid(t[1]) for t in n["targets"])):
            raise JournalCorrupt("Operation index leaf invalid")
        return cls(n["op_id"], n["status"], tuple(tuple(t) for t in n["targets"]), n["at"], n["closed_at"])


class OperationIndex:
    """Persistent sparse radix tree. Each change copies only the touched path."""

    def __init__(self, store: NodeStore):
        self.store = store

    def _load(self, digest: str, prefix: str, memo: dict[str, dict]) -> dict:
        if not _hex(digest):
            raise JournalCorrupt("Operation index node reference invalid")
        if digest not in memo:
            data = self.store.get(digest)
            if not isinstance(data, bytes) or len(data) > MAX_BYTES or _digest(data) != digest:
                raise JournalCorrupt("Operation index node digest mismatch")
            node = _decode(data)
            if _encode(node) != data:
                raise JournalCorrupt("Operation index node encoding invalid")
            memo[digest] = node
        node = memo[digest]
        if node.get("kind") == "leaf":
            op = Operation.from_node(node)
            if not op.op_id.replace("-", "").startswith(prefix):
                raise JournalCorrupt("Operation index leaf path mismatch")
        else:
            children = node.get("children")
            if (set(node) != {"kind", "prefix", "children"} or node["kind"] != "branch"
                    or node["prefix"] != prefix or len(prefix) >= MAX_DEPTH
                    or not isinstance(children, dict) or not 1 <= len(children) <= 16
                    or any(len(k) != 1 or any(c not in "0123456789abcdef" for c in k)
                           or not _hex(v) for k, v in children.items())):
                raise JournalCorrupt("Operation index branch invalid")
        return node

    def _put(self, node: dict) -> str:
        data = _encode(node)
        if not 0 < len(data) <= MAX_BYTES:
            raise JournalUnavailable("Operation index node size exceeded")
        digest = _digest(data)
        self.store.put(digest, data)
        return digest

    @staticmethod
    def _key(op: str) -> str:
        if not _uuid(op):
            raise JournalCorrupt("Operation index ID invalid")
        return op.replace("-", "")

    def _lookup(self, root: str | None, op: str, memo: dict[str, dict]) -> Operation | None:
        key = self._key(op)
        prefix = ""
        while root is not None:
            node = self._load(root, prefix, memo)
            if node["kind"] == "leaf":
                found = Operation.from_node(node)
                return found if found.op_id == op else None
            edge = key[len(prefix):len(prefix) + 1]
            prefix += edge
            root = node["children"].get(edge)
        return None

    def lookup(self, cp: IndexedCheckpoint, op: str) -> Operation | None:
        cp.encode()
        return self._lookup(cp.root, op, {})

    def _branch(self, prefix: str, children: dict[str, str]) -> str:
        return self._put({"kind": "branch", "prefix": prefix, "children": children})

    def _split(self, prefix: str, old_key: str, old: str, new_key: str, new: str) -> str:
        if len(prefix) >= MAX_DEPTH:
            raise JournalCorrupt("Operation index duplicate leaf")
        a, b = old_key[len(prefix):len(prefix) + 1], new_key[len(prefix):len(prefix) + 1]
        if a != b:
            return self._branch(prefix, {a: old, b: new})
        return self._branch(prefix, {a: self._split(prefix + a, old_key, old, new_key, new)})

    def _replace(self, root: str | None, prefix: str, key: str, leaf: str, memo: dict[str, dict]) -> str:
        if root is None:
            return leaf
        node = self._load(root, prefix, memo)
        if node["kind"] == "leaf":
            old_key = self._key(node["op_id"])
            return leaf if old_key == key else self._split(prefix, old_key, root, key, leaf)
        edge = key[len(prefix):len(prefix) + 1]
        children = dict(node["children"])
        children[edge] = self._replace(children.get(edge), prefix + edge, key, leaf, memo)
        return self._branch(prefix, children)

    def advance(self, cp: IndexedCheckpoint, record: dict) -> IndexedCheckpoint:
        """Build a candidate root for exactly the next record; never publish the root."""
        cp.encode()
        if not isinstance(record, dict):
            raise JournalCorrupt("Operation index record invalid")
        if len(_encode(record)) > MAX_BYTES:
            raise JournalUnavailable("Operation index record size exceeded")
        _record(record)
        if (record["seq"] != cp.checkpoint.seq + 1 or record["prev"] != cp.checkpoint.head
                or record["hash"] != record_hash(record)):
            raise JournalCorrupt("Operation index record chain mismatch")
        op = record["op_id"]
        memo: dict[str, dict] = {}
        old = self._lookup(cp.root, op, memo)
        pending, finalized, aborted = cp.pending, cp.finalized, cp.aborted
        kind = record["type"]
        if kind == "prepare":
            if old is not None:
                raise JournalCorrupt("Operation index duplicate prepare")
            targets = tuple((t["kind"], t["target_id"]) for t in record["targets"])
            updated = Operation(op, "pending", targets, record["at"])
            pending += 1
        else:
            if old is None or old.status != "pending" or pending == 0:
                raise JournalCorrupt("Operation index close without prepare")
            status = "finalized" if kind == "finalize" else "aborted"
            updated = Operation(op, status, old.targets, old.at, record["at"])
            pending -= 1
            finalized += int(status == "finalized")
            aborted += int(status == "aborted")
        leaf = self._put(updated.node())
        root = self._replace(cp.root, "", self._key(op), leaf, memo)
        result = IndexedCheckpoint(Checkpoint(record["seq"], record["hash"]), root, pending, finalized, aborted)
        result.encode()
        return result
