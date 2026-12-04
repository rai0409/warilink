# Phase 3A-1e — GCS indexed deletion journal candidate

Status: local candidate, not a production factory. `FREE_RELEASE=NO_GO`.
The earlier `GCSJournal`, `OperationIndex`, `GCSNodeStore`, and derived
`IndexedCheckpointPublisher` remain available. The first two production phases,
public API, database schema, backup manifest, and existing local/S3 formats are
unchanged. The new candidate reuses the Merkle index, immutable node store,
SDK adapter, record hash, and replay contract. It does not publish a second
mutable index HEAD: the independent receipt is the sole publication point.

## Storage and trust boundary

The candidate has a distinct layout, intended for a new installation, not a
migration of the earlier undeployed GCS candidate:

- records bucket / dedicated prefix / `records/<seq>/record.json` (seq >= 1);
- nodes bucket / dedicated prefix / `nodes/<sha256>/node`;
- independent anchor bucket / dedicated prefix / `anchors/<seq>/receipt.json`
  (seq >= 0). Genesis is `AnchorReceipt(IndexedCheckpoint(), None).encode()`;
  only an operator initializes an empty installation. No auto-genesis.

Each receipt contains the indexed checkpoint and the previous indexed checkpoint
digest. A receipt is immutable, created with `if_generation_match=0`, and its
exact bytes are read back before success. No mutable HEAD is used to locate or
trust the tip. Cold discovery uses consecutive slot probes (exponential/binary
search); a warm reader additionally remembers and verifies its high-water receipt.
The 1,023-record guard remains in the earlier GCSJournal; it is not used by the
new candidate. A 63-bit sequence encoding bound, per-object size limit, bounded
retry/deadline and reserve for closing pending operations remain.

**Essential external prerequisite:** the anchor trust domain must independently
ensure that acknowledged receipts cannot be overwritten, deleted, hidden, expired,
or reverted. Bucket names and distinct adapter objects alone do not establish
this. Use separate privilege/administrative boundaries, create-only writer rights,
protected immutable history and no retention/lifecycle policy that can erase a
required receipt or deletion record. The actual GCP policy, service account
permissions, retention duration and independent recovery/attestation mechanism
have not been implemented or verified in this phase. Data/anchor credential
compromise and authorized malicious appends are not solved by a content hash.
If both the data and independent authority are rolled back coherently, a cold
process cannot distinguish that from an earlier genuine installation. A local
regression test explicitly demonstrates this limitation. Do not enable the
factory or Cloud Run production path on this candidate alone.

## Append and recovery contract

1. Verify the anchor tip and its last record; inspect the next exact record slot.
2. If a record already occupies the next slot, validate its chain and transition;
   finish that record instead of skipping it. More than one unanchored record
   with an unchanged tip is corruption; never silently repair it.
3. Validate the requested operation's Merkle path and existing state; plan new
   immutable nodes without writes (including record size and close reservation).
4. Create the next record conditionally, read back exact bytes, persist planned
   nodes, verify the record again, then conditionally create the anchor receipt.
   Readback of that exact receipt is the success point. A competing writer can
   only publish the same winning record or retry from a later tip.
5. The existing DB ordering remains prepare success -> DB commit -> finalize
   success -> successful user response. No DB changes in this module.

`state()` is read-only. It refuses a staged unanchored record, rather than
presenting it as a committed deletion history. `recover()` is an explicit bounded
write operation that finishes the already durable record, not a new deletion
or an inferred abort. A future consumer integration must run recovery before
reconciliation when necessary; the current reconciliation CLI only calls state()
and is not yet compatible with this recovery requirement. A prepare without a
DB operation is never automatically aborted. No automatic repair/deletion on
audit, no factory integration, no cloud start gate change in this phase.

## Full audit / compatibility

Full audit inventories all three dedicated namespaces (live, versions, soft)
using a trusted cardinality-derived bound and a deadline. It rejects gaps,
unknown names, duplicate/noncurrent versions, soft deletes, missing historical
nodes, unexpected nodes, and mismatched receipt links. Each object is read with
its pinned generation/metageneration and verified; the record hash chain and
index transitions are replayed from genesis, including each historical receipt.
A second full inventory and anchor/tail check must agree before returning the
existing `JournalState`. No audit writes. `Checkpoint.to_json()` and
`verify_checkpoint()` remain unchanged, including old backup checkpoints.

Hot mutation checks the trusted tip, next slot and touched Merkle path, not all
unrelated historical objects. Full historical corruption detection is at the
state()/audit boundary. The existing legacy GCSJournal behavior is retained
unmodified except for adding a separately bounded SDK audit-listing method.
Independent immutable-history protection and an operational full-audit policy
must be established before production integration; no claim of equivalent
per-mutation global corruption detection is made.

## Verification / remaining acceptance gates

Offline generation-model tests exercise idempotency, close-state rules,
concurrent conditional writes, failures before/after record/node/anchor writes,
explicit recovery, independent-data rollback, corrupted records/nodes/receipts,
read-only audit and 1,040 records (520 finalized operations). The scale test
counts synthetic object operations, not actual network latency, pagination,
billing or GCP IAM behavior. The previous warm-cache lower bound of 60 HTTP
requests per deletion at 256 records was for a different, capacity-limited
implementation. The new strict per-slot checks add substantial warm overhead;
measure and optimize before declaring performance ready. Full audit remains
O(history), and real audit deadlines, memory, monitoring and restoration
schedules require explicit acceptance tests. Do not relax the restore gate to
obtain a benchmark pass.

Next: WSL pinned SDK/wire tests and regression, review artifact, then resolve
performance and independent-protection gates and integrate recovery/factory/
consumers. The existing production Cloud Run refusal must remain enabled.


## Phase 3A-1f conservative performance candidate

The unchanged-tip anchor lookup validates genesis, the remembered receipt,
its predecessor and the next exact slot. The final stable absence observation
is reused within that call only; there is no negative cache across calls.
If the next slot is present, exponential/binary discovery and the final
predecessor/next-slot validation still apply. At the sequence encoding boundary,
validate the final predecessor before returning. No change to the per-slot
double inventory, pinned object read, conditional create, or exact readback.
The hot path deliberately does not trust locally cached bytes across calls.

The audit node cache is byte-budgeted LRU (16 MiB of payloads), scoped to a
single full audit and its generation-pinned inventory. Evicted nodes are
re-read and hashed on demand. The cache is not a bound on total audit memory;
record replay, inventories and the seen-node set still grow with history.
Audit still compares full inventories and anchor/tail before returning and
never writes. No parallel SDK use or deadline increase is introduced here.

Offline capacity benchmark supports a configurable positive operation count
(default 520, extended run 5120). The 10,240-record run checks all historical
receipts/nodes with zero writes during audit. The reported HTTP lower bound
counts list requests, two requests per read, and one per write; pagination,
latency, retries and billing are excluded. The existing 120-second default
audit deadline is not validated for live GCS. Performance acceptance remains
NO; the reduction is conservative and does not meet the proposed hot-path
160/200 or cold-path 150 request targets. Further architectural optimization
requires explicit threat-model review and a reproducible live acceptance plan.
Factory, consumer integration, production start gate, IAM and KMS are unchanged.
