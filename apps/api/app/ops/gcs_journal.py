"""GCS append-only deletion records and a separate versioned HEAD.

Requires operator-created genesis and protected history in both buckets.
No factory integration or live bucket setup is performed here.
"""
from __future__ import annotations

import base64
import json
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from app.ops.deletion_journal import (
    EMPTY,
    KINDS,
    TYPES,
    VERSION,
    Checkpoint,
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
from app.ops.gcs_storage import GCSLocation, gcs_client, parse_gcs_url

MAX_BYTES = 128 * 1024
MAX_OBJECTS = 1024
MAX_PAGES = 128
PAGE_SIZE = 1000
MAX_CACHE_BYTES = 16 * 1024 * 1024
FULL_SCAN_SECONDS = 300.0
ATTEMPTS = 5
OP_SECONDS = 120.0


def _timeout(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise JournalUnavailable("GCS operation deadline exceeded")
    return min(5.0, remaining)


def _translate(exc: Exception) -> JournalUnavailable:
    if getattr(exc, "code", None) == 412:
        return JournalConflict("GCS generation conflict")
    return JournalUnavailable("GCS request failed")


def _crc(data: bytes) -> str:
    import google_crc32c

    return base64.b64encode(google_crc32c.Checksum(data).digest()).decode("ascii")


@dataclass(frozen=True, order=True)
class ObjectVersion:
    name: str
    generation: int
    metageneration: int


class SDKObjects:
    """Narrow SDK adapter. No unconditional writes, deletes or retries."""

    def __init__(self, client: Any = None):
        self._client = client

    @property
    def client(self) -> Any:
        if self._client is None:
            self._client = gcs_client()
        return self._client

    def listing(self, loc: GCSLocation, mode: str, deadline: float) -> tuple[ObjectVersion, ...]:
        return self._listing(loc, mode, deadline, MAX_OBJECTS, MAX_PAGES)

    def audit_listing(self, loc: GCSLocation, mode: str, deadline: float,
                      max_objects: int) -> tuple[ObjectVersion, ...]:
        """Full audit inventory bounded by a trusted expected cardinality and deadline.

        The legacy listing guard remains unchanged. The caller may tolerate a
        small concurrent tail but must validate the exact final inventory.
        """
        if type(max_objects) is not int or max_objects < 0:
            raise JournalCorrupt("GCS audit listing bound invalid")
        return self._listing(loc, mode, deadline, max_objects, max(MAX_PAGES, max_objects + 2))

    def _listing(self, loc: GCSLocation, mode: str, deadline: float,
                 max_objects: int, max_pages: int) -> tuple[ObjectVersion, ...]:
        flags = {"versions": True} if mode == "versions" else {"soft_deleted": True} if mode == "soft" else {}
        result = []
        try:
            iterator = self.client.list_blobs(
                loc.bucket, prefix=loc.prefix + "/", page_size=PAGE_SIZE,
                timeout=_timeout(deadline), retry=None, **flags,
            )
            pages = iter(iterator.pages)
            for _ in range(max_pages):
                _timeout(deadline)
                try:
                    page = next(pages)
                except StopIteration:
                    return tuple(sorted(result))
                for blob in page:
                    if type(blob.generation) is not int or blob.generation <= 0:
                        raise JournalCorrupt("GCS generation invalid")
                    if type(blob.metageneration) is not int or blob.metageneration <= 0:
                        raise JournalCorrupt("GCS metageneration invalid")
                    result.append(ObjectVersion(blob.name, blob.generation, blob.metageneration))
                    if len(result) > max_objects:
                        raise JournalUnavailable("GCS history limit exceeded")
            raise JournalUnavailable("GCS pagination limit exceeded")
        except JournalError:
            raise
        except Exception as exc:
            raise _translate(exc) from None

    def read(self, loc: GCSLocation, obj: ObjectVersion, deadline: float) -> bytes:
        from google.cloud.storage.exceptions import DataCorruption

        try:
            blob = self.client.bucket(loc.bucket).blob(obj.name, generation=obj.generation)
            blob.reload(if_generation_match=obj.generation, if_metageneration_match=obj.metageneration,
                        timeout=_timeout(deadline), retry=None)
            if (blob.generation != obj.generation or blob.metageneration != obj.metageneration
                    or type(blob.size) is not int or not 0 < blob.size <= MAX_BYTES):
                raise JournalCorrupt("GCS object metadata invalid")
            if blob.content_encoding not in (None, "identity") or not blob.crc32c:
                raise JournalCorrupt("GCS object encoding/checksum invalid")
            data = blob.download_as_bytes(
                if_generation_match=obj.generation, if_metageneration_match=obj.metageneration,
                raw_download=True, checksum="crc32c",
                single_shot_download=True, timeout=_timeout(deadline), retry=None,
            )
            if len(data) != blob.size or _crc(data) != blob.crc32c:
                raise JournalCorrupt("GCS object checksum mismatch")
            return data
        except DataCorruption:
            raise JournalCorrupt("GCS media checksum mismatch") from None
        except JournalError:
            raise
        except Exception as exc:
            raise _translate(exc) from None

    def write(self, loc: GCSLocation, name: str, data: bytes, generation: int, deadline: float) -> None:
        if not 0 < len(data) <= MAX_BYTES:
            raise JournalUnavailable("GCS object size limit exceeded")
        try:
            blob = self.client.bucket(loc.bucket).blob(name)
            blob.upload_from_string(
                data, content_type="application/json", if_generation_match=generation,
                checksum="crc32c", timeout=_timeout(deadline), retry=None,
            )
            if type(blob.generation) is not int or blob.generation <= 0 or blob.crc32c != _crc(data):
                raise JournalUnavailable("GCS write receipt not verified")
        except JournalError:
            raise
        except Exception as exc:
            raise _translate(exc) from None


def _decode(data: bytes) -> dict:
    def unique(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate key")
            result[key] = value
        return result

    def reject_constant(_):
        raise ValueError("invalid constant")

    try:
        if not 0 < len(data) <= MAX_BYTES:
            raise ValueError("size")
        value = json.loads(data.decode("utf-8"), object_pairs_hook=unique, parse_constant=reject_constant)
        if not isinstance(value, dict):
            raise ValueError("not object")
        return value
    except (ValueError, UnicodeError, RecursionError):
        raise JournalCorrupt("GCS JSON invalid") from None


def _encode(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def _hex(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _uuid(value: Any) -> bool:
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value
    except ValueError:
        return False


def _checkpoint(value: dict) -> Checkpoint:
    if set(value) != {"format", "seq", "head"} or type(value.get("seq")) is not int or not _hex(value.get("head")):
        raise JournalCorrupt("GCS checkpoint invalid")
    return Checkpoint.from_json(value)


def _record(value: dict) -> dict:
    kind = value.get("type")
    keys = {"v", "seq", "type", "op_id", "at", "prev", "hash"}
    if kind == "prepare":
        keys.add("targets")
    if (set(value) != keys or kind not in TYPES or type(value.get("v")) is not int
            or value["v"] != VERSION or type(value.get("seq")) is not int or value["seq"] <= 0
            or not _uuid(value.get("op_id")) or not _hex(value.get("prev")) or not _hex(value.get("hash"))):
        raise JournalCorrupt("GCS record fields invalid")
    try:
        if datetime.fromisoformat(value["at"]).utcoffset() != timedelta(0):
            raise ValueError("not UTC")
    except (ValueError, TypeError):
        raise JournalCorrupt("GCS timestamp invalid") from None
    if kind == "prepare":
        targets = value["targets"]
        if not isinstance(targets, list) or not targets or any(
            not isinstance(t, dict) or set(t) != {"kind", "target_id"}
            or t["kind"] not in KINDS or not _uuid(t["target_id"]) for t in targets
        ):
            raise JournalCorrupt("GCS record targets invalid")
    return value


@dataclass(frozen=True)
class Snapshot:
    state: JournalState
    head: Checkpoint
    generation: int


class GCSJournal:
    name = "gcs"

    def __init__(self, location: GCSLocation, head_location: GCSLocation, *, client: Any = None,
                 objects: Any = None):
        for loc in (location, head_location):
            if parse_gcs_url(f"gs://{loc.bucket}/{loc.prefix}") != loc:
                raise JournalConfigError("GCS location invalid")
        if location.bucket == head_location.bucket:
            raise JournalConfigError("GCS journal requires separate buckets")
        self.location = location
        self.head_location = head_location
        self._objects = objects if objects is not None else SDKObjects(client)
        self._lock = threading.Lock()
        # Cache only bytes from a fully validated, stable inventory. Never share
        # mutable JournalState with callers or use cached bytes across locations.
        self._cache: dict[tuple[GCSLocation, ObjectVersion], bytes] = {}
        self._last_full = float("-inf")
        self._anchor: tuple[frozenset, frozenset] | None = None

    def _inventory(self, deadline: float) -> tuple:
        return tuple(
            self._objects.listing(loc, mode, deadline)
            for loc in (self.location, self.head_location)
            for mode in ("live", "versions", "soft")
        )

    def _rkey(self, seq: int) -> str:
        return f"{self.location.prefix}/records/{seq:012d}.json"

    @property
    def _hkey(self) -> str:
        return f"{self.head_location.prefix}/HEAD"

    def _interpret(self, inv: tuple, read: Callable[[GCSLocation, ObjectVersion], bytes]) -> Snapshot:
        live, versions, soft, heads, history, head_soft = inv
        if soft or head_soft or live != versions or len(set(live)) != len(live):
            raise JournalCorrupt("GCS record history inconsistent")
        if len(heads) != 1 or heads[0] not in history or len(set(history)) != len(history):
            raise JournalCorrupt("GCS HEAD history missing or inconsistent")
        records = []
        for seq, obj in enumerate(live, 1):
            if obj.name != self._rkey(seq):
                raise JournalCorrupt("GCS record sequence invalid")
            records.append(_record(_decode(read(self.location, obj))))
        cp_by_seq = {}
        current = None
        for obj in history:
            if obj.name != self._hkey:
                raise JournalCorrupt("GCS HEAD namespace invalid")
            cp = _checkpoint(_decode(read(self.head_location, obj)))
            if cp.seq in cp_by_seq:
                raise JournalCorrupt("GCS HEAD sequence duplicated")
            cp_by_seq[cp.seq] = cp
            if obj == heads[0]:
                current = cp
        if current is None or current.seq > len(records) or set(cp_by_seq) != set(range(current.seq + 1)):
            raise JournalCorrupt("GCS HEAD sequence invalid")
        for seq, cp in cp_by_seq.items():
            expected = EMPTY if seq == 0 else Checkpoint(seq, records[seq - 1]["hash"])
            if cp != expected:
                raise JournalCorrupt("GCS HEAD hash mismatch")
        return Snapshot(replay(records, current), current, heads[0].generation)

    @staticmethod
    def _identities(inv: tuple) -> tuple[frozenset, frozenset]:
        # Metadata updates cause a cache miss, but are not generation replacement.
        return tuple(frozenset((o.name, o.generation) for o in inv[i]) for i in (0, 4))

    def _snapshot_reader(
        self, deadline: float, full: bool, candidate: dict[tuple[GCSLocation, ObjectVersion], bytes]
    ) -> Callable[[GCSLocation, ObjectVersion], bytes]:
        used = 0
        fits = True

        def read(loc: GCSLocation, obj: ObjectVersion) -> bytes:
            nonlocal used, fits
            _timeout(deadline)
            key = (loc, obj)
            data = None if full else self._cache.get(key)
            if data is None:
                data = self._objects.read(loc, obj, deadline)
            if fits and used + len(data) <= MAX_CACHE_BYTES:
                candidate[key] = data
                used += len(data)
            else:
                candidate.clear()
                fits = False
            return data
        return read

    def _snapshot(self, deadline: float, *, force_full: bool = False) -> Snapshot:
        for _ in range(ATTEMPTS):
            first = self._inventory(deadline)
            full = force_full or not self._cache or time.monotonic() - self._last_full >= FULL_SCAN_SECONDS
            candidate: dict[tuple[GCSLocation, ObjectVersion], bytes] = {}
            read = self._snapshot_reader(deadline, full, candidate)

            try:
                identities = self._identities(first)
                if self._anchor is not None and not all(
                    before <= after for before, after in zip(self._anchor, identities, strict=True)
                ):
                    raise JournalCorrupt("GCS previously verified history disappeared")
                snapshot = self._interpret(first, read)
            except (JournalCorrupt, JournalUnavailable):
                self._cache.clear()
                if first == self._inventory(deadline):
                    raise
                continue
            if first == self._inventory(deadline):
                _timeout(deadline)
                self._anchor = identities
                self._cache = candidate
                if full:
                    self._last_full = time.monotonic()
                return snapshot
            # Never publish bytes from an unstable or failed scan.
        raise JournalUnavailable("GCS snapshot did not stabilize")

    def state(self) -> JournalState:
        deadline = time.monotonic() + OP_SECONDS
        if not self._lock.acquire(timeout=OP_SECONDS):
            raise JournalUnavailable("GCS journal busy")
        try:
            return self._snapshot(deadline, force_full=True).state
        finally:
            self._lock.release()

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
            raise JournalUnavailable("GCS journal busy")
        try:
            for _ in range(ATTEMPTS):
                try:
                    snap = self._snapshot(deadline)
                    st = snap.state
                    # Repair a durable record before any subsequent append or success.
                    if snap.head != st.checkpoint:
                        self._objects.write(self.head_location, self._hkey, _encode(st.checkpoint.to_json()),
                                            snap.generation, deadline)
                        continue
                    if kind == "prepare":
                        if op in st.aborted:
                            raise JournalError("Aborted operation cannot restart")
                        if op in st.pending or op in st.finalized:
                            original = st.pending[op][0] if op in st.pending else st.finalized[op]
                            if original != [(t["kind"], t["target_id"]) for t in targets or []]:
                                raise JournalError("Operation targets differ")
                            return
                    else:
                        if op in (st.finalized if kind == "finalize" else st.aborted):
                            return
                        if op not in st.pending:
                            raise JournalError("Operation is not pending")
                    # Reserve one close record per pending operation before admitting a prepare.
                    needed = len(st.pending) + 2 if kind == "prepare" else 1
                    if st.checkpoint.seq + needed > MAX_OBJECTS - 1:
                        raise JournalError("GCS journal history capacity reached")
                    rec = {"v": VERSION, "seq": st.checkpoint.seq + 1, "type": kind,
                           "op_id": op, "at": _utc_now(), "prev": st.checkpoint.head}
                    if kind == "prepare":
                        rec["targets"] = targets
                    rec["hash"] = record_hash(rec)
                    self._objects.write(self.location, self._rkey(rec["seq"]), _encode(rec), 0, deadline)
                    self._objects.write(self.head_location, self._hkey,
                                        _encode(Checkpoint(rec["seq"], rec["hash"]).to_json()),
                                        snap.generation, deadline)
                    # Re-read on the next attempt, also covering ambiguous acknowledgements.
                except JournalUnavailable:
                    _timeout(deadline)
                    continue
            raise JournalUnavailable("GCS journal write not confirmed")
        finally:
            self._lock.release()
