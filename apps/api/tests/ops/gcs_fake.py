"""In-memory object-generation model; not evidence of live GCS behavior."""
import threading
from itertools import count

from app.ops.deletion_journal import JournalConflict, JournalUnavailable
from app.ops.gcs_journal import ObjectVersion


class FakeObjects:
    def __init__(self):
        self.lock = threading.RLock()
        self.counter = count(100000, -1)
        self.live = {}
        self.history = {}
        self.soft = set()
        self.metagenerations = {}
        self.reads = 0
        self.listings = 0
        self.fail_before = None
        self.fail_after = None
        self.writes = 0

    def listing(self, loc, mode, deadline):
        with self.lock:
            self.listings += 1
            keys = (self.live.items() if mode == "live" else
                    ((k, v) for k, v in self.history) if mode == "versions" else
                    iter(self.soft))
            return tuple(sorted(ObjectVersion(k[1], v, self.metagenerations.get((k, v), 1)) for k, v in keys
                                if k[0] == loc.bucket and k[1].startswith(loc.prefix + "/")))

    def audit_listing(self, loc, mode, deadline, max_objects):
        result = self.listing(loc, mode, deadline)
        if len(result) > max_objects:
            raise JournalUnavailable("audit inventory limit exceeded")
        return result

    def read(self, loc, obj, deadline):
        with self.lock:
            self.reads += 1
            key = ((loc.bucket, obj.name), obj.generation)
            if self.metagenerations.get(key, 1) != obj.metageneration:
                raise JournalConflict("metadata CAS conflict")
            try:
                return self.history[key]
            except KeyError:
                raise JournalUnavailable("missing") from None

    def write(self, loc, name, data, generation, deadline):
        with self.lock:
            if self.fail_before and self.fail_before(loc, name):
                raise JournalUnavailable("injected before write")
            key = (loc.bucket, name)
            if self.live.get(key, 0) != generation:
                raise JournalConflict("CAS conflict")
            new = next(self.counter)
            self.live[key] = new
            self.history[key, new] = data
            self.writes += 1
            if self.fail_after and self.fail_after(loc, name):
                raise JournalUnavailable("injected after write")
