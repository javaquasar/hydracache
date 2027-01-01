# HydraCache Compatibility Register

This file tracks durable and wire-visible artifacts whose versions matter during
rolling upgrades. Runtime-only Rust types are intentionally out of scope unless
they are persisted or transmitted across processes.

## Versioned Artifacts

<a id="od7-start-v2"></a>
### 0.75 protected primary transfers · PLAN-018 compatibility proposal

**Status, 26 December 2026.** The owner selected StartV2 for transfers that depend on prior consent. This section specifies a proposed activation and recovery contract. The running format is still v1. No reader, writer, upgrade claim or new activation is shipped by this change. The companion promotion, legacy exclusion, old-term rule and reauthorization policy below require owner review. See the [decision record](plans/0.75/PLAN-018.md) and [current evidence](testing/imap/0.75/od7-read-refusal-analysis.md#plan018-evidence).

**Status, 27 December 2026.** The owner deferred StartV2, PromoteV2 and CancelV2 beyond 0.75. The activation and recovery rules below describe the deferred proposal. [Owner decision](testing/imap/0.75/od7-owner-decisions-20261227/README.md)

**Mixed-version journal replay.** PLAN-020 makes recovery skip a duplicate command ID before materializing it. A binary without that fix can apply a duplicate again when opening the same v1 journal or snapshot tail. Stage A reproduced divergent restored state, including loss of visibility of a previously acknowledged PUT on a full restart with the old code. Mixed-version restart behavior with such a duplicate was not qualified. [Stage A evidence](testing/imap/0.75/od7-local-plan020/README.md)

**PLAN-027.5b2f1-A.** Redelivery of an identical PUT certificate can put its v1 command ID and payload into multiple log entries. Full journal replay and snapshot tail recovery with such entries require readers with the PLAN-020 deduplication fix. Older readers can materialize the duplicate again and restore divergent state. The client wire version, Raft command encoding, SDK and durable snapshot format are unchanged. M3 requires paired epoch and Raft evidence for an observed effect in new traces with redelivery and retains the existing validation rules for older archives. [ADR-0026](adr/0026-imap-put-confirmation-after-epoch-change.md)

**PLAN-027.5b3.3.** `OwnerCall` and `OwnerReply` remain v1 with the same fields and public
retry policy. A newer owner accepts the compatible v1 format from an older ingress.
The at-most-one owner-handler entry guarantee requires the dedicated ingress HTTP client
introduced in b3.3 and a direct, trusted cluster channel. An older ingress retains its
original transport policy. A newer ingress can receive the prior refusal from an older owner.
Raft, Sled, the value journal and acknowledgement
formats retain their registered versions. Recovery with duplicate command IDs still requires
PLAN-020. The diagnostic validator recognizes the new observed first proofs and bounded wait
for the call epoch. Complete older archives retain their validation rules.
[ADR-0026](adr/0026-imap-put-confirmation-after-epoch-change.md)

**PLAN-027.5b3.3-C.** `OwnerCall` and `OwnerReply` retain the v1 field sets and encodings. For
an eligible anonymous unconditional point PUT without TTL, the reserved internal message
`imap_owner_not_started_v1 <F>` denotes a terminal refusal before forwarded PUT execution.
F is a canonical unsigned decimal applied epoch strictly greater than the call epoch.
The indication requires HTTP 200 on the dedicated direct authenticated transport without
automatic retries, an exact replication ACK, the matching fingerprint, and an `Err` with
`backend_unavailable`, `retryable=false` and explicit `retry_after_ms=null`. Unknown, missing,
repeated or contradictory fields and unsupported marker versions confer no reroute permission.

The older ingress reads the marker as an ordinary refusal. The newer ingress reads an ordinary
refusal from an older owner without rerouting. Supporting peers allow one ingress reroute
within the original invocation and expiry. The marker is consumed internally. Public HC/2
framing, stable error codes, `RetryDirective::Never`, SDK behavior and the formats for Raft,
value journals and snapshots stay the same. PLAN-020 recovery reader requirements still apply
to mixed deployments. The new M3 trace grammar is selected by the registered diagnostic profile.
Historical archives retain their original validation rules.
[ADR-0026](adr/0026-imap-put-confirmation-after-epoch-change.md)

#### Scope and cut

Use a replicated policy for a whole Raft group. An unprotected group can keep ordinary v1 behavior. Do not select protection by a caller flag, a task's optional wave field or a local feature switch. Before the barrier, deploy readers capable of the new entries, snapshot and export to every voter, learner, standby, restore tool and eligible joiner. Remain in v1 while mixed. Require an agreed capability set tied to the membership and deployment, no joint transition or active transfer, exclusive migration control, drained proposals and a verified pre-activation backup. Reject changes to these prerequisites before the activation entry. At position A, an ordered activation entry installs a non-reusable generation G and a floor A. Persist a format requirement outside the optional command history for startup and admission. Older binaries must be excluded before opening new stores, including uncommitted tails. Prevent joins and restores that would silently lose the floor.

For every protected proposal, consume a fresh ReadIndex under the applied-state lock. Capture the term T from that view and c = applied_index = commit_index. The read proof's lower bound alone is insufficient. Verify the initiating role, current task, roster, required images and all existing preconditions. If consent from multiple ingress instances is required, the captured evidence must also identify a separately specified durable authorization. This pair of numbers cannot establish such consent. A fresh proof must never renew missing consent by itself.

#### Proposed entries and identities

Reserve an unambiguous v2 envelope with distinct activation, StartV2, CancelV2 and PromoteV2 discriminators. Do not extend v1 by adding ignorable fields. Freeze byte tags, field order, widths, lengths, bounds and golden examples in a codec revision **before** enabling any writer. Use a typed canonical encoding with explicit optional values and ordered lists. Validate and recompute the logical key before deduplication on every ingest and replay path. Reject noncanonical, malformed, conflicting or unknown records before publication. No bare encoding or v1 wrapper is valid for a v2 operation.

| Record | Immutable identity and required evidence |
| --- | --- |
| Activation | Group identity, generation G, required capability version and the agreed migration cut. Only one effective barrier per generation. |
| StartV2 | Group, kind, G, T, c, consent reference when applicable, successor epoch, scope, synchronous count and all ordered tasks with partition, source and destination generations and recovery mode. |
| CancelV2 | Group, kind, G, fresh T and c, independent cancellation authority, active Start key, scope, wave id and cancellation epoch. Recheck the named current wave. Cancellation may retire a frozen wave without renewing its original authority. |
| PromoteV2 | Group, kind, G, its own T and c, accepted Start key, wave id, task position, scope and the complete promotion including old and new epochs, old and new owners with generations, ordered backups and exact nonempty required prefix. Include the canonical verifiable receipt described below in the command and its key. Bind any renewed consent explicitly. |

For a normal transfer the destination must attest the final prefix after checking its own journal. Bind that receipt to group, G, accepted Start key, wave, scope, task position, partition, source and destination with generations, old and new epochs, ordered backups, exact prefix including digest, T and c. Recovery must carry a distinctly typed authorization for the surviving copy and its required recovery evidence. A caller-supplied prefix or success flag is insufficient. Verify the origin and binding against the replicated trust state at that position. Missing or mismatched evidence in an otherwise valid request produces a terminal refusal. On apply and replay never consult the network, local value journals or clocks. Preserve the receipt and required historical verification state in all recovery forms. Do not activate until the receipt format, trust lifecycle, recovery issuer and rejection vectors are defined and tested, including restart after a refusal.

The full typed identity is the deduplication input. A refreshed cut produces a new key. Retrying an identical key returns the original decision and its position, including refusal. It must not reactivate an old wave, hide a later cancellation or report a stale owner as current. Report current state separately under fresh authority. A different key with a matching wave is not proof of acceptance. A caller that loses its handle must reconcile the old key before reissuing work. Preserve decisions for the protected group's lifetime in this first design. No silent expiry or pruning. Require a bounded resource assessment and a reviewed retirement protocol before production use.

#### Ordered decision

For a well-formed unseen key at position i, use the preceding replicated state. Require the active G, A ≤ c < i, entry.term = T and last configuration position at i−1 ≤ c. Count both ConfChange variants, joint entry and exit, including an empty leave-joint change. Removing and restoring the same voter set invalidates the old cut. An unrelated ordinary write does not invalidate the cut by index alone. Run the existing epoch, generation, placement, scope, recovery and conflict rules as well. A rejection records a terminal reason and position without changing the wave, value prefix, epoch or owner. Publish state and decision together. A lost reply or timeout alone never proves rejection.

- **Proposed term rule.** A proposal forwarded into a new term fails the term check. A retained entry of term T is judged at its own position even if a later leader establishes commit through another entry. An overwritten uncommitted suffix has no decision. Never consult the current leader, local clock, current HardState term or delivery batch to decide historical authority. A stronger promise about the instant of commit requires a different protocol.
- **StartV2.** Check one active wave at most, the exact next epoch, bounds and unique partitions, certified prefixes, source placement and admissible targets. Recovery requires the assigned synchronous copy. Store the accepted key with the wave and advance no owner.
- **PromoteV2.** Require the named Start to have succeeded by c and still authorize the exact head. Recheck the executor, deployment generation, source, destination, ordered backups, current epoch, prefix and applicable proof. The normal path requires the destination's matching prefix proof. Recovery uses its distinct existing rules. Proposed strict policy requires renewed consent after a term or configuration change since Start. Freeze advancement in that case, allow a fenced cancellation and require a new authorized Start for remaining work. Reacquire proof if authority changes while waiting for the destination. Apply placement and advance exactly one head atomically.
- **Legacy and adjacent paths.** After A, a late, valid legacy Start or promotion in the protected group receives a deterministic unsupported decision without applying. The same applies to standalone promotion, including empty partitions and post-cancel states. Do not expose protected activation while this would remove a required emergency path. Define its explicit replacement first. Require equivalent fencing and parent binding for protected cancellation and wave-associated seeding or repair. Preserve a safe way to cancel after a term change. Inventory manual, drain, recovery, background and administrative writers. No implicit v1 fallback.

#### Storage, replay and release tests

Keep the outer Sled snapshot frame HCSNAP01 separate from the metadata payload HCMETA01. Propose a versioned successor payload and matching export revision for activated groups. Preserve group and source binding, snapshot position and term, configuration at the cut, the last ordered configuration position, G and A, active parent and task, placement and prefixes, and the decision ledger with keys, positions, entry terms and reasons. Retain the ordered evidence needed to validate those decisions, including configuration transitions. An equivalent representation requires the same replay proofs. The v1 command list alone cannot reconstruct these facts. Never manufacture a prior cut from a v1 export. Single-node inspection does not confer authority to resume a multi-voter group.

Replay pre-barrier history by its original rules. Restore the trusted activation boundary, then process entries in order including configuration barriers, without applying an already installed Raft configuration twice. Reproduce the committed suffix after persisted application exactly once before serving or campaigning. Exclude uncommitted proposals from the outcome ledger. Reject inconsistent indexes, generation, keys, decisions, scope or histories before replacing live state. After activation rollback requires isolating the group and reconciling all later acknowledged operations on compatible software. A pre-barrier backup alone cannot preserve later acknowledgements. Never downgrade an activated store in place.

Before activation require v1 regression vectors, v2 positive and negative command and snapshot vectors, mixed-version admission and rollback tests, duplicate and renewed keys, leader changes on both sides of append, voter removal and return, empty joint exit, cancellation, stale prefix and generation, and replay from the full log, snapshot plus tail and export with a commit/apply gap. Include protected standalone refusal, repair, recovery, restart after a decision before reply, and resource exhaustion. The [executable examples](testing/imap/0.75/od7-local-plan018/test_authority_contract.py) specify selected decisions only. They are not a codec, an activation or a compatibility pass.

### 0.75 staged persistence and handoff

The shared store has an explicit, offline migration path. Default `DurableValueStore::open`
and the legacy replicated-record checksum remain at generation 1. Only a caller that has
backed up the volume and excluded legacy writers should invoke `migrate_to_v2` and then
`open_v2`. The latter requires a completed generation 2 marker. Neither opener upgrades
records. A separate transient marker `HCMIG012` blocks both openers during the rewrite.
Validate all input before conversion, flush the transient marker before any replacement,
rewrite one key at a time, flush all converted rows and finally publish marker 2.
Repeat the migration after interruption. Restore the backup for rollback.

The little-endian HCDV row retains the length prefix, magic, key, partition, version,
epoch, state, GC horizon and legacy sealed-record checksum. Row version 2 follows the
magic. Append a zero metadata tag (eternal value or legacy tombstone with unspecified
cause) and SHA-256 over the payload from the magic through that tag. Reject other tags,
versions, invalid lengths and checksum failures. This staged subset cannot represent a
new TTL or fabricate a historical request identity. The independent W10d journal retains
its own expiry and reply records. Shared-store activation remains opt-in.

### Staged member journal and snapshot capacity (0.75)

The repair manifest and 64 KiB wire chunks retain their shape. The canonical
JSON root still covers the certified metadata and key-ordered rows. A transfer
may now stage up to 256 MiB of encoded data with separate 4 MiB metadata and
1 MiB row bounds. The source persists chunks under `y` plus the big-endian
index and can resume the former single-image representation. The journal
reserves `w` plus the big-endian partition for row accounting tied to a
materialized certificate. Absent or stale accounting requires a recount.
The inactive receiver flushes the non-JSON marker `repair snapshot install incomplete`
under the partition's metadata key before replacing rows. An interrupted install
must finish from verified chunks before the partition may serve again.
A new transfer may reuse the journal's staging cursor while that marker remains
on a different partition. For an interrupted installation, require an admitted
status request in the same scope at a strictly newer epoch. Its applied placement
must exclude the local node from both primary and backup roles on the old
partition. Missing placement or a contradictory installed receipt blocks reuse.
The persisted marker, receipt encoding, wire steps and install checks are unchanged.

The private member journal reserves the legacy digest of 32 zero bytes as
an expired-outcome marker for the exact identity. Keep up to 128 full replies
and 4,096 total entries including markers per partition. Only a certified
epoch change can retire earlier epoch-scoped markers. Opaque identifiers
remain fenced. This partition bound does not implement the separate tenant
quota. On exhaustion use a terminal quota refusal before apply. Expired
replay is indeterminate and cannot trigger automatic reapplication.
No new public error number or HC/2 operation is allocated.

Use homogeneous builds. An older member can refuse a large image or the
129th identity. It cannot safely resume the new source layout. Restore a
compatible backup for rollback. The limits govern encoded data, without
promising physical free space or bounded completion time.

### Legacy HC/2 compare-and-set TTL (28 December 2026)

The HC/2 protobuf field `CompareAndSetRequest.ttl_ms = 4` retains its existing
encoding and generation policy. A nonzero field produces `Unsupported/Never`
before the operation or any item in the enclosing Batch is applied. The Rust
and Java SDKs reject valid positive compare-and-set durations before encoding or
sending the invocation, including sub-millisecond durations. Their existing
duration bounds still apply.

Older Rust and Java SDKs truncate sub-millisecond TTLs such as 1 ns to zero.
An upgraded server receives the same bytes as an explicitly zero TTL and
cannot recover the original duration. A successful zero-TTL compare-and-set
still replaces the value with a persistent entry. A mismatch preserves the
value and its TTL. An older local server paired with an older client can still
clear the TTL even when the request carries a nonzero field. Ordinary PUT TTL
conversion and existing successful replies retain their behavior.

### Existing artifacts

The opt-in W10d journal and replica apply payload use staged format `2` for an absolute expiry
and recorded conditional outcomes. The W10d reader accepts the earlier W10c journal rows as
eternal records, verifies new rows including their expiry, and refuses future format numbers.
This is a private qualification format. The shared replicated-record format and release
compatibility admission are tracked separately.

| Artifact | Current Version | Writer | Reader Compatibility | Failure Mode |
| --- | --- | --- | --- | --- |
| `CacheInvalidationFrame` | `1` | `hydracache` invalidation bus publishers | Readers accept version `1` only. Unknown versions are rejected before apply. | Decode error is reported and the receiver continues. |
| `hydracache_invalidation_outbox` schema | `1` | `hydracache-db` outbox writers or application SQL writers | Workers accept schema version `1`. Unknown future versions must fail loud before draining. | Worker refuses to start; intent is left durable and pending. |
| `hydracache_hook_schema` schema | `1` | `hydracache-db` generated hook installers | Reconciliation expects version `1` for installed hook plans. Missing or mismatched rows report drift. | Staging/release gates can fail before silently trusting disabled or stale hooks. |
| `RaftLogStore` in-memory format | `1` | `hydracache-cluster-raft` metadata runtime | 0.41 tests cover append/replay, snapshot recovery, suffix truncation, and compaction guard semantics. Future durable engines must register their own format before rollout. | Runtime fails loud on store errors; unknown future durable formats must refuse startup. |
| Optional [OD-7 member RTT](testing/imap/0.75/od7-local-188/R9.md) | HTTP wire 1, diagnostic 1, `OD7RTTv1` | The current build gate is `od7-r9`. The historical profile predates separation from `od7-read-trace`, which is optional. Each registered member sends and receives exact 64-byte bodies on `POST /cluster/diagnostics/rtt/v1`. Disabled by default. Requires the diagnostic feature, cluster TLS, per-member mutual authentication and an identical live registration for all six directions. | Missing or incompatible version returns 426, malformed version or body 400. An absent route, different build or generation, expired registration or incomplete direction invalidates the run. No fallback to capabilities. |
| HTTP replication/peer encoded-value transport | `1` | `hydracache-cluster-transport-axum` clients | Strict routes require `x-hydracache-wire-version: 1`; mismatches are rejected before payload apply. | Route returns upgrade-required style safe rejection; counters can record wire-version failures. |
| `DurableRaftLogStore` format | `1` | `hydracache-cluster-raft` durable-log feature | Readers accept format `1` and refuse unknown future versions before opening a store. | Store open fails loud; no committed command is acknowledged from an unknown format. |
| `SledRaftLogStore` snapshot envelope | `1` | `hydracache-cluster-raft` `sled-log-store` feature; enabled by `hydracache-server` for `storage_dir/raft-log` | New snapshot writes use a magic/version/length/checksum envelope around the raft protobuf payload. Readers still accept legacy raw protobuf snapshots for backward compatibility, but enveloped snapshots verify length and checksum before install. Standalone members reopen the same log before constructing `RawNode`, so persisted `HardState.commit` is never paired with an empty replacement log after process restart. | Bit-flipped or truncated snapshot bytes fail loud during store open; valid snapshots restored into the wrong metadata identity are rejected by the runtime identity contract before apply. A missing/inconsistent retained log refuses startup instead of accepting a leader commit over empty storage. |
| Raft metadata snapshot payload | `1` | `hydracache-cluster-raft` metadata runtime | Raft `Snapshot.data` may carry an internal `HCMETA01` JSON payload with the applied metadata command list and applied index. Snapshot install restores that state-machine payload before applying the committed tail. Empty legacy snapshot payloads remain log-level only and do not claim metadata recovery. | Unsupported versions, malformed payloads, cluster mismatches, duplicate command ids, or inconsistent applied indexes fail loud before serving restored membership. |
| Raft metadata golden-vector corpus | `1` | `hydracache-cluster-raft` tests/vectors | `0.62.0` records command envelopes, wire-message payloads, `ConfState`, and snapshot `ConfState` byte vectors. Readers must keep decoding the corpus with the checked expectations; intentional codec changes must regenerate the corpus in the same change and document the compatibility decision. | Golden-vector tests fail before a rolling-upgrade compatibility claim is made. |
| `node-identity.json` member identity file | `1` | `hydracache-server` member startup | Readers accept format `1` only. The file records `cluster`, stable `node_id`, and derived `raft_node_id` so a member keeps the same raft identity across address changes. A configured `node_id` must match the persisted identity once the file exists. | Unknown future identity formats, cluster mismatches, configured-id conflicts, and node-id/raft-id mismatches refuse member startup before opening the networked grid. |
| `ReplicatedValueRecord` durable format | `1` | `hydracache` durable-values feature | Readers accept format `1`; records carry partition, version, epoch, and value/tombstone state. | Unknown future formats must refuse startup before serving replicated values. |
| `ChecksummedReplicatedValueRecord` durable envelope | `1` | `hydracache` scrubber/checksum helpers | Readers accept envelope format `1`; the envelope stores a deterministic checksum over `ReplicatedValueRecord` payload fields. Scrubbers verify before serving and may repair from valid peer copies. | Checksum mismatch is reported; unrepairable corruption is not served. Unknown future envelope formats fail closed. |
| `DurableValueStore` on-disk value-store format | `1` | `hydracache` `durable-value-store` feature | Default open accepts store format `1` only. Explicit open_v2 accepts completed migration to `2` as specified above. Records are length-prefixed binary envelopes containing the cache key, `ReplicatedValueRecord`, tombstone/value state, and checksum metadata. The value engine is separate from the raft log engine. | Store open refuses unknown future formats. Corrupt or mismatched records fail loud and are not served. |
| `DurabilitySnapshotManifest` format | `1` | `hydracache` durability write path | Readers accept manifest format `1` only. The manifest records namespace, snapshot scheduler time, interval, and the covered `(partition, version, epoch)` watermark with a deterministic checksum. | Unknown future manifest formats or checksum mismatches fail loud before recovery trusts the snapshot watermark. |
| `ClusterCheckpointManifest` format | `1` | `hydracache` checkpoint coordinator | Readers accept manifest format `1` only. The manifest records a cluster-wide checkpoint id, authority epoch, per-partition barrier watermarks, per-node `DurabilitySnapshotManifest` evidence, and a deterministic checksum. | Partial/torn cuts, stale partition watermarks, checksum mismatches, older-than-authority checkpoints, and unknown future formats fail loud before recovery or rescale trusts the cut. |
| CRDT value encoding | `1` | `hydracache` active-active CRDT helpers | The 0.45 serde shape for `GCounter`, `PnCounter`, `OrSet`, `LwwRegister`, and OR-set tags is the registered CRDT value encoding version `1`. Durable or replicated adapters must keep this shape stable or introduce a new explicit version before emitting a changed encoding. | Unknown future CRDT value encodings must fail closed before merge/apply so stale readers do not converge on different metadata. |
| WAN `RegionLink` replication batch frame | `1` | `hydracache` active-active region-link helpers | The 0.45 serde shape for `GeoBatch`, `GeoWrite`, `IdempotencyKey`, and `GeoBatchApplyReport` is the registered WAN batch frame version `1`. Readers must preserve idempotency-key pairing and HLC/epoch/version fields. | Unknown future WAN frames must be rejected before apply; mismatched entry/idempotency vectors are already refused. |
| Cross-region anti-entropy digest exchange | `1` | `hydracache` region-link anti-entropy helpers | The 0.45 serde shape for `PartitionDigest`, `VersionSummary`, and CRDT metadata GC confirmation is the registered digest exchange version `1`. Readers compare `(version, epoch)` summaries only within the matching partition. | Unknown future digest versions must fail loud before diffing so repair cannot silently skip or over-apply keys. |
| Replayable invalidation stream snapshot | `1` | `hydracache` invalidation-ring durable adapters | The 0.46 `InvalidationRingSnapshot` shape is the registered retained-window format version `1`: partition, capacity, head sequence, next sequence, and retained invalidation events. Durable adapters must keep sequence semantics stable. | Unknown future stream snapshots must refuse restore before serving; subscribers outside retention fall back to clear-partition semantics. |
| Hinted-handoff record format | `1` | `hydracache` hinted-handoff stores | The 0.46 serde shape for `Hint`, `HintBudget`, `HintOutcome`, `HintReplayDecision`, and `InMemoryHintStore` is the registered handoff record format version `1`. Readers must retain target, key, partition, version, epoch, sealed bytes, and creation time. | Unknown future hint records must be rejected before replay; over-budget or expired hints fall back to Merkle repair rather than silent loss. |
| Merkle repair exchange format | `1` | `hydracache` Merkle repair helpers | The 0.46 serde shape for `MerkleTree`, `KeyRange`, `RepairToken`, `RepairSession`, and `RepairReport` is the registered repair exchange version `1`. Readers interpret ranges as inclusive key ranges and watermarks as incremental repaired-key cursors. | Unknown future repair exchanges must fail loud before applying foreground or scheduled repair. |
| Session token wire format | `1` | `hydracache` causal/session helpers and client context carriers | The 0.47 serde shape for `SessionToken`, `SessionId`, `SessionRequest`, `SessionLifecycleDecision`, and failover recovery reports is the registered session-token wire format version `1`. Tokens carry a bounded watermark, nonce, issue time, and MAC. | Unknown future token formats, forged MACs, wrong-session tokens, replays, and expired tokens fail loud or downgrade through the documented sessionless rebuild path. |
| Session watermark format | `1` | `hydracache` causal/session helpers | The 0.47 serde shape for `SessionWatermark`, `PartitionKey`, and `VersionStamp` is the registered watermark format version `1`. Readers preserve bounded coarsening semantics and compare `(version, epoch, HLC)` stamps. | Unknown future watermark formats must fail closed before using them to satisfy read-your-writes, monotonic-read, or causal-read guarantees. |
| Single-key conditional/fenced-lock engine state | `2` | `hydracache::SingleKeyConditionalStore` and future applied lock-command paths | `0.52.0` extends fenced-lock state from token-only holds to session-bound `LockHold { owner, fence, holds, lease_deadline }` with logical-time lease expiry and new `ConditionalError` variants `LeaseExpired`, `NotOwner`, and `ReentrancyLimit`. Fence tokens are assigned only by the applied deterministic state machine. | Readers or services that cannot understand version `2` lock state or the new error variants must fail loud before serving fenced-lock/CAS operations; stale owners, expired leases, non-owners, and weak consistency levels are rejected and counted. |
| `ControlPlaneSnapshot` format | `1` | `hydracache` self-heal snapshot helpers | Readers accept format `1` and refuse unknown future versions before restore. | Restore fails loud before rebuilding topology from an unsupported snapshot. |
| `BackupManifest` helper format | `1` | caller-supplied `hydracache` backup/PITR helper datasets | Helper readers accept manifest format `1`, verify object length/checksum, and refuse unknown future manifest versions before helper restore/PITR replay. The server does not currently populate this dataset from its live value plane. | Helper restore fails loud; this is not evidence that `/admin/backup` created a durable artifact or authoritative restore point. |
| External client HTTP route boundary | `1` | `hydracache-client-transport-axum` | Public clients use `/client/v1/*`; internal member routes remain under `/cluster/*` and are not part of the public client compatibility surface. Unknown future client route versions are refused instead of falling through to member handlers. | Unauthenticated, oversized, malformed, or wrong-route requests are rejected before protocol dispatch or state mutation. |
| HydraCache external client protocol | `4` | `hydracache-client-protocol` and `hydracache-client-transport-axum` | Protocols `1`, `2`, `3`, and `4` use custom length-prefixed binary frames over HTTP/2; the request payload is a typed HydraCache message carrying `protocol_version`, request id, context, deadline, idempotency key, stable operations, stable errors, and B1 watermark fields. Protocol `2` keeps the same framing and adds the 0.52 IMap/Fenced Lock operation family: `TryLock`, `Unlock`, `RenewLockLease`, `ForceUnlock`, `GetLockOwnership`, `CompareAndSet`, `RemoveIfValue`, `SubscribeEntryEvents` and responses `LockAcquired`, `LockBusy`, `LockReleased`, `LockLeaseRenewed`, `LockOwnership`, `CasApplied`, `CasMismatch`. Protocol `3` keeps v2 framing and adds additive TTL/expiry operations and response metadata needed by the Redis RESP edge: write expiry, mutate expiry, clear expiry, and read remaining TTL without changing value bytes. Protocol `4` keeps v3 framing and adds Redis-lock conditional value operations: `ConditionalPut`, `CompareValueAndInvalidate`, `CompareValueAndExpire`, `ConditionalStored`, and `CompareValueApplied`; `CompareValueAndExpire` carries an expiry mode for replace, replace-if-expiring, or add-to-remaining so redis-py `Lock.extend` does not shorten a lock when `replace_ttl=False`. Entry-listener projections are cache signals, not business event logs. v2-only operations must be gated on negotiated version `2` or newer; v3-only TTL metadata/expiry operations must be gated on negotiated version `3` or newer; v4-only Redis-lock conditional operations must be gated on negotiated version `4` or newer. See ADR `docs/adr/0007-client-wire-framing.md`. | Out-of-window versions, malformed/truncated frames, oversized frames, v2-only operations on v1 envelopes, v3-only TTL metadata/expiry operations on v1/v2 envelopes, v4-only Redis-lock conditional operations on v1/v2/v3 envelopes, and unknown future protocol versions are refused loud before mutation. Region-scoped subscriptions narrow delivery, not correctness. |
| Hibernate L2 provider contract | `1` | `hydracache-client-protocol::hibernate` and external `hydracache-hibernate` providers | Hibernate ORM 6.x providers map regions to HydraCache namespaces, access strategies to stable L2 consistency labels, and query cache regions to timestamp/bulk invalidation. See `docs/integrations/hibernate.md` and ADR `docs/adr/0006-why-not-clone-hibernate-hikaricp.md`. | Unsupported Hibernate versions, unsupported query-cache mode, or unknown future mapping versions must fail loud at provider bootstrap. HydraCache never joins JVM transactions. |
| Client SDK conformance manifest | `1` | `hydracache-client` and `sdks/python` | `crates/hydracache-client/tests/fixtures/conformance/client_v1.json` is the language-agnostic scenario set for protocol-v1 SDKs. Rust and Python SDKs are supported only when their runners pass this manifest. | SDKs that do not pass the manifest are not claimed as supported. Manifest major changes require a new compatibility entry and SDK semver mapping. |
| HC/2 generation and cross-SDK conformance manifest | `generation 6 / manifest 1` | `hydracache-client-hc2`, `sdks/java`, and `sdks/python/hydracache-client-hc2` | The protobuf contract and generated Rust/Java/Python metadata are checked by `client-schema-check`. `docs/testing/hc2-client-conformance-v1.json` binds the stable Rust/Java/Python set to named executable proofs for generation, data, mutation, cancellation, listener repair, fencing, session loss, and clean close. Generation 5 remains a retained compatibility reader; generation 6 is the preferred writer/client generation. | Unknown generations, dirty/nondeterministic generation, a missing SDK proof, semantic row drift, or silent fenced-session replay fail closed before package/release admission. |
| Java migration toolkit contract | `2` | `hydracache-client-protocol::java_migration` and external JVM artifacts | Java/Spring/Hibernate migration artifacts use the protocol-v1/v2 client contract, stable Java exception mapping, safe codec/schema registration, Spring Cache `native`/`jcache`/`none` modes, Java lock operation mapping, Java IMap conditional write mapping (`replace`, `replace-if-present`, `remove-if-value`), Java IMap entry-listener projection mapping, and the checked-in Hazelcast API manifest at `crates/hydracache-client-protocol/manifests/unsupported_hazelcast_apis.txt`. See `docs/integrations/java-migration.md`. | Unknown future contract/manifest versions, ambiguous codec ids, reflective or Java-native serializers, member-mode app JVM topology, unsupported Hazelcast APIs, non-admin `ForceUnlock`, unaudited admin force-unlock attempts, and attempts to treat entry listeners as `Ringbuffer`/`ReliableTopic` business logs fail loud with migration hints. |
| `ResidencyPolicy` control-plane format | `1` | `hydracache` residency governance | Policies are committed at a control-plane epoch per namespace with optional per-key overrides. Readers accept format `1`, enforce allowed regions at placement, WAN value movement, read serving, and include-value invalidation decisions, and report the enforced epoch. | Unknown future policy formats are rejected before commit. Unsatisfiable in-policy RF, forbidden boundary crossing, stale policy epochs, and forbidden-region reads fail loud and emit audit-ready events. |
| Tenant status JSON schema | `1` | `hydracache-observability` and `/client/v1/status` | `TenantStatus` is scoped to the verified caller tenant and includes schema version, namespace usage/quota, rate/fair-share state, and near-cache/subscription health. | Unknown future status schema versions must be treated as incompatible by strict clients. Servers must not include other tenants in a caller-scoped status response. |
| Consumer audit event schema | `1` | `hydracache-observability` audit recorders/sinks | Audit envelopes carry schema version `1` plus redacted governance/security/admin events. Keys are omitted or hashed; values are never logged. | Mandatory governance/security event sink failures fail closed. Future schema versions require an explicit compatibility entry before operator log readers accept them. |
| Server admin status JSON shape | `1` | `hydracache-server` `/admin/status` | `0.57.0` adds the required `source` field (`live` or `modeled`) to the existing operator status shape (`leader`, `term`, `quorum_ok`, `members`, `reshard_phase`, `draining`). `0.66.0` additively exposes sorted `member_ids` and numeric `voter_ids`, allowing strict operator proofs to reject equal-count ghost/missing-member substitutions. Management Center consumers must carry the source tag through every rendered status; existing readers that ignore unknown fields remain compatible. | Missing, unknown, or untrusted `source` values must be treated as `modeled`/not-live. Identity-sensitive consumers must require exact `member_ids`/`voter_ids` sets rather than inferring them from counts; consumers must fail loud or degrade honestly rather than painting modeled or partial data as live. |
| HydraCache Redis RESP edge surface | `RESP2/RESP3 subset v1` | `hydracache-redis-compat` and opt-in `hydracache-server` Redis listener lifecycle | `0.63.0` registers an off-by-default RESP2/RESP3 cache-subset facade for one selected RESP endpoint. It translates supported Redis cache commands into HydraCache client protocol operations. The expanded 0.63 scope depends on protocol v3 TTL metadata/expiry operations for `SET EX/PX`, `SETEX`/`PSETEX`, `EXPIRE`/`PEXPIRE`, `PERSIST`, `TTL`, and `PTTL`; protocol v4 Redis lock-conditional operations for single-endpoint `SET NX PX/EX`, token-safe lock release, and token-safe lock extension; atomic client-surface batch apply for `MSET`; Redis `AUTH`/`HELLO 2 AUTH`/`HELLO 3 AUTH` semantics for auth-required listeners; native `rediss://` transport security backed by server TLS certificate/key material; RESP3 negotiation for the same cache subset; a single logical Redis database where `SELECT 0` is a no-op compatibility command; minimal honest `INFO`; cache-subset `TYPE` (`string`/`none`); reviewed lock-script allowlist behavior for redis-py `Lock` and Node `redlock@5.0.0-beta.2` single-resource scripts on that selected endpoint; and admin-disabled `CONFIG`/`FLUSHDB`/`FLUSHALL` behavior that never fabricates config or mutates keys by default. RESP state and Redis lock state are node-local to the daemon/listener in 0.63. | Unsupported commands, admin-disabled commands, unsupported RESP3 aggregate command frames, oversized frames, malformed/truncated frames, unauthenticated data commands, wrong tenant scope, plaintext on a TLS-enabled RESP listener, wrong CA, wrong Redis credentials, non-zero `SELECT`/multi-db attempts, invalid DB indexes, Redis `ROLE`/`DBSIZE`/`SCAN`, candidate tag commands, cross-endpoint Redis key visibility, multi-endpoint Redis lock mutual exclusion, non-atomic `MSET`, missing TTL metadata, unknown/general Lua scripts, non-allowlisted lock-library scripts, Redisson full-lock traces, Redlock quorum/multi-key lock attempts, and ambiguous TLS config fail loud before mutation. No `MOVED`/`ASK`/Redis Cluster redirects are emitted. |
| `HydraCacheCluster` status schema | `v1alpha1` | `hydracache-operator` status reconciler | `0.61.0` adds optional `status.bootstrapReplicas` to preserve the original bootstrap voter cohort for deterministic StatefulSet pod start mode. Existing objects with the field absent are initialized from the existing StatefulSet current/spec replica count, not from a later desired scale target. | The operator must preserve the field once recorded; losing or recomputing it from desired replicas can make scale-up pods self-bootstrap instead of joining the existing raft cluster. |
| Prometheus metric name catalog | `1` | `hydracache-observability` `PrometheusExporter` / `registered_metric_names()` | `0.57.0` emits every registered cache, admission, cluster-grid descriptor, and topology metric name (`hydracache_cluster_*`, `hydracache_backup_age_seconds`) with stable Prometheus HELP/TYPE headers. Topology metrics carry `source="live|modeled"` so modeled status is never consumed as live. Backup age is supplied by a separate trusted checkpoint observation; `/admin/backup` request acceptance does not update it. | Future metric renames/removals require a new compatibility entry. Missing registered metrics, duplicate HELP/TYPE headers, request acceptance mislabeled as backup completion, or high-cardinality labels such as keys/request ids must fail gates before dashboard or alert readers trust the scrape. |
| ClusterOverview JSON shape | `1` | `hydracache-server` `/cluster/overview` | `0.57.0` introduces a read-only Management Center overview with stable fields `source`, `members`, `leader`, `partitions`, `consistency`, `backup_age_seconds`, and `lifecycle`. `source` is `live` or `modeled`; modeled views must carry `leader:null`. Consistency is represented as `configured_default` plus `op_counts_by_level`, never as a single fabricated current level. `backup_age_seconds` is nullable trusted observation, not an `/admin/backup` completion signal. | Unknown future overview shapes must be treated as incompatible by strict console readers. Missing or untrusted `source`, stale leaders during elections, omitted unreachable members, or `backup_age_seconds:0` for never-backed-up namespaces must fail tests or degrade honestly before the console trusts the view. |
| Server HydraCache actuator mount | `1` | `hydracache-server` `/actuator/hydracache/*` | `0.57.0` mounts the existing read-only `hydracache-actuator-axum` JSON routes on the internal admin listener. The daemon registers its cache as `server`; `/actuator/hydracache/health`, `/caches`, `/caches/server/diagnostics`, `/caches/server/stats`, `/cluster/staging-health`, `/cluster/pilot-report`, and `/correctness` are granular diagnostics that complement `/cluster/overview`. | The mount must remain read-only, available during drain, and absent from the public client surface. Unknown cache names return `404`; missing admin mount or accidental client-port exposure fails server actuator mount tests. |
| Simulator snapshot JSON schema | `9` | `hydracache-sim` and `hydracache-sim-wasm` | Readers accept the current schema only and reject unknown future versions. Version `1` carried seed, step, logical time, nodes, links, sampled keys, real invariant verdict, and progress. Version `2` adds the 0.53 W1 election/formation fields: `formation_phase`, `election_source`, `election_disclosure`, and per-node `vote_state`, `voted_for`, `votes_received`. Version `3` adds typed `in_flight` network/election messages plus `over_budget.in_flight_summarized` for bounded rendering. Version `4` adds manual-mode `clients`, `subscribers`, and `sync_progress`. Version `5` adds topology/mode state: per-node `disabled`, top-level `rebalance`, `mode`, `active_scenario`, and `intervention_count`. Version `6` adds `connected_node` on manual clients and subscribers (the deterministic routing target the demo draws). Version `7` adds `workload_enabled`, `checked_invariants`, and `first_violation_step`: the verdict is only as broad as `checked_invariants` (workload history, election/topology, and bounded resource growth; replica-snapshot invariants are not part of the live verdict), and the first violating step stays visible after a later step recovers. Version `8` adds `consistency`: one entry per product `ConsistencyLevel` (`one`, `local_quorum`, `quorum`, `each_quorum`, `all`) with `total_replicas`, `required_acks`, `live_replicas`, `satisfiable`, and the product `reason` when unsatisfiable, computed with the product rules of `hydracache::ConsistencyLevel` (mirrored in `hydracache-sim` because the product `grid` module is not built for wasm32; `consistency_parity.rs` proves the mirror equal to `required_acks`/`validate`, reason text included, for 1-7 replicas and every live set) with every simulator node as a replica in one region and only live nodes acknowledging. It reports whether a level could be acknowledged now; the simulator does not execute per-level reads or writes. Version `9` adds per-node `applied_writes`: the write, invalidate and flush operations that node itself applied to its storage. `commit_index` and `applied_index` keep their meaning (cluster-wide); `applied_writes` lags on a node that missed writes (crashed, isolated, partitioned; the cluster replicates without a log, so missed writes are not replayed) and takes the source node's count when a restart or rejoin copies its state. Version `9` also adds per-link `drops`: messages that directed link dropped so far, by cause (`cut_at_send` refused because the link was partitioned, `injected` by a link fault such as `drop_next`, `cut_at_delivery` in flight when the link was cut, `target_down` delivered to a crashed, disabled or isolated node); before, refused traffic left no trace. Version `9` also adds `applied_at_step` on each key replica: the step at which that node applied the value it holds (its own write or invalidate, a replicated one, or a catch-up copy), `null` when it has none. | Strict readers reject unknown future schema versions before rendering or replaying a shared seed. The demo must not synthesize a green verdict outside `InvariantChecker`; `election_source = "sim-model"` must be presented as a teaching model, not a production consensus claim. In-flight render summaries and subscriber buffer drops must fail loud through over-budget/drop counters instead of silently dropping evidence. |
| `ReplayScriptV1` simulator control artifact | `1` | `hydracache-sim`, `hydracache-sim-wasm`, sandbox `/sim/control`, and browser share/replay surfaces | Version `1` carries `seed`, `mode`, optional `scenario`, ordered `ControlActionV1` actions (`step`, topology verbs, `push_event`, `subscribe`, `mode_change`, and since 0.74 the fault verbs `crash`, `restart`, `partition`, `heal`, `drop_next`, `delay_next`, plus `workload`, and the manual-client verbs `add_client`, `remove_client` and `unsubscribe`) with logical `at_step`, and since 0.74 an optional `target_step` the replay advances to after its last action. A `scenario` naming a curated preset replays from that preset's world and must carry the preset seed; any other value is a label. Additions are within version `1`: readers older than 0.74 ignore `target_step` and reject scripts that use the new fault verbs. Readers accept version `1` only and reject oversized scripts above `MAX_REPLAY_ACTIONS`. | Since 0.74 `subscribe` creates only the subscriber, not a writer client of the same name (writers come from `add_client` or a first `push_event`), so a script with `subscribe` recorded on an earlier build replays without that writer twin in `clients`. Since 0.74 the `sim-model` election honours partitioned links (no signal crosses a cut, quorum counts only peers connected both ways, check-quorum step-down, pre-vote), so a script with `partition` actions recorded on an earlier build can replay to a different election outcome; the script and snapshot formats are unchanged, runs without partitions replay identically, and each build stays deterministic. Unknown future replay versions, unknown action types, over-budget action lists, a preset/seed mismatch, and a `target_step` earlier than the recorded actions are rejected before the replayed world replaces the current one. Topology and fault actions that cannot apply (unknown node or link, restarting a running node, healing a healthy link, adding a client that already exists, removing a writer that does not exist, unsubscribing a reader that is not subscribed) fail loud rather than being ignored or emulated. |

## 0.75 IMap readiness probe diagnostics

Member readiness probes use the existing v1 replication route. A refusal keeps
HTTP 500 and the `handler-error` body. The human-readable `message` can append a
bounded reason and, when available, the recipient term, epoch, applied index and
commit index, in that order. Older senders already treat HTTP 500 as a miss.
New senders also count legacy refusals without progress fields as misses. Bad
acknowledgements and malformed details count as misses. The positive acknowledgement
and the liveness threshold use the same contract.

## 0.75 development managed build diagnostics

`imap_build_process_075::{BuildEvent,BuildReport}` are local development diagnostics,
version 1, never production protocol or release admission evidence. Readers use the
current producer's strict field set and reject unknown fields. Each controller owns
a fresh bounded directory under `target/imap-075/builds`; reports distinguish complete
logs from prefixes, cleanup failures, cancellation and deadline exhaustion. Absolute
log paths are local diagnostics and cannot select commands or qualify another build.
The CI deadline environment value bounds harness execution only, never map authority.

## 0.75 development IMap differential inputs

The isolated testkit/JVM tools exchange bounded development inputs headed by
`imap-api-trace-v1` or `imap-api-schedule-v1`. Each reader accepts its own exact
header and rejects unknown versions, malformed fields and oversized inputs before
service execution. Seeded traces and schedules are local correctness fixtures;
they allocate no HC/1, HC/2, production operation/error number or durable identity.
Runtime checkpoint objects have no serialization or persisted format.

Java semantic scenario fingerprints now use development identity `v2:<sha256>`.
Version 2 hashes the `HCSF075\0` domain, version, seed, counts and length-prefixed
UTF-8/byte fields, stable textual operation names, optional-value presence, TTL
kind/ticks and logical advance. It rejects oversized inputs and malformed Unicode
before hashing. Unprefixed v1 identities are read only by an explicit migration
helper that also requires the original bounded scenario; they cannot identify new
evidence. Rust and Java replay independent fixed vectors, including signed seed
bit patterns. The bounded shrinker reports exhausted replay/work budgets and makes
no unconditional minimality claim.

The extended Java semantic grammar has runtime version 2 with bounded typed actions
and explicit capabilities. It is a local reference fixture, not a new HC/1/HC/2
decoder, SDK generation or persisted value format. Unknown versions fail before
adapter execution. Version-token observations compare equality/freshness/instance
scope rather than requiring identical language-local numeric IDs.

The common Rust/Java extended corpus uses the separate development header
`imap-extended-semantic-v2<TAB>signed-seed<TAB>step-count`. Its seven step fields
are hex UTF-8 ID, textual operation, entries, requests, limits, ticks and loss flag.
Entries use `keyhex:value-or-~:labelhex-or-~:p|e|xN`; requests use
`clienthex:positive-sequence`. `~` denotes absence or an empty list, while an empty
hex field denotes present empty bytes. Readers reject unknown versions, fields,
noncanonical decimal/hex, invalid UTF-8, CR, unresolved token references and bounds
before executing any owner. Limits are 256 steps, 2 MiB encoded input, 1 MiB per
line and 512 KiB logical DTO payload. Observation transcripts use
`imap-extended-observations-v2<TAB>actual|expected` and ID/closed JSON rows, bounded
to 1 MiB per JSON row and 16 MiB total. These formats allocate no product IDs.
The Rust and Java peers execute real local owners; expected observations come
only from the separate Java model. Bounded shrinking preserves valid references,
retains replayable source and does not claim an unconditional minimal result.

Extended concurrency uses separate development headers `imap-extended-schedule-v1`,
`imap-extended-history-v1` and `imap-extended-verdict-v1`. Schedules admit at most 32 rounds,
two workers, five fixed helper/lifecycle families and three checkpoint orders; histories retain
real invocation intervals. Readers refuse unknown families/versions, duplicate fields or IDs,
impossible intervals and byte/work limits. A legal partial order is required; search exhaustion
is a distinct failure, and overlapping executions need not choose identical winners.

The local extended qualification receipt uses schema
`hydracache.imap.extended-qualification.v1` and
`docs/testing/imap/0.75/schemas/extended-qualification.schema.json`. It is limited to 256 KiB
and explicit `local_actual_owner_qualification` scope with production disabled. It binds clean
source, bounded corpus/transcripts, copied Rust executable and Java classpath artifacts, runtime
fingerprints/Java launcher hash, eight process defects and deterministic shrink consumption.
Retained owner executables are bounded to 512 MiB to include Linux ELF development debug data;
their hashes, snapshots and verification stream in fixed chunks. The Java launcher stays bounded
to 64 MiB; individual Java classes and transcript limits remain independently enforced.
Verification binds retained snapshots to trusted current runners/classes and reexecutes only
those trusted current peers and controls, never receipt-selected executables. Changed, aliased,
missing or out-of-root artifacts fail. Windows process-count capability is explicit; the Linux inherited
process-group scope records a null process-count limit and refuses a requested nonzero cap.
Proof launch removes inherited Java/native-loader injection options; source/build writers must
remain stable while pre/post artifact identities are checked. These are scoped local controls,
not sealing against hostile transient replacement or a general sandbox. This is development
evidence, not a product protocol, persistent service image or ship receipt.
Typed entry views, helper futures, progress queries and scoped transfer controls remain runtime
APIs; the 40 core operation IDs and production HC/1/HC/2 identities do not change.

The 0.75 fixed-rate Java IMap publication manifest accepts version 2. The retained root SHA-256
binds the registration digest and ordered nested pair digests. Canonical hash inputs use
domain-separated Java `DataOutputStream` framing with modified UTF-8 strings, big-endian numbers,
explicit optional presence, ordered lists and maps in enum declaration order. The registration
binds the reviewed contract, run plan and evidence policy. Each pair binds its attempt and raw
phase evidence, including ordered end-to-end, queue and service histogram buckets and counts.
Version 1 lacks those buckets and cannot qualify a publication. Missing, substituted or reordered evidence, mismatched digests and unknown
versions refuse public export. See `tests/java-imap-benchmark/README.md` for the verifier inputs.

The provisional IMap authority receipt keeps its v1 envelope and requires model identity
`hydracache.imap.value-plane.authority.v2` for current admission. The v2 transition graph adds
read-barrier acquisition, completion and refusal, owner isolation and connectivity recovery.
Earlier model receipts retain their historical identity and fail current-model validation.

The development-only scoped coverage family uses strict v2 policy/profile,
control/capture and finalized report records, with v1 Java session/projection
records (bootstrap compiler stream and immutable Cargo object archives), documented in
`docs/testing/imap/0.75/scoped-coverage.md`. Unknown fields/future versions, stale
source/tool/cfg, incomplete execution, foreign paths, missing components and
uncovered added executable lines refuse qualification. Reports bind raw LLVM and
JaCoCo execution data to current compiler outputs and exact source bytes. Platform
results are separate; these are unsigned local test evidence, not branch coverage,
S2 qualification or release admission. The Linux executor owns the root session
and cooperative nested groups, with per-process address-space bounds and no process
count cap; a program deliberately creating another session remains outside this
local containment scope.

The closed v1 `docs/testing/imap/0.75/gated-test-registry.toml` extension registers
the four prepared-artifact tests for discovery validation. It accepts only its
0.75 release, fixed test identities, commands, budgets and actual CI wiring;
unknown fields and substituted entries fail. Execution belongs to the bounded
0.75 capture. The historical common registry and generic release-evidence
registry identities retain their original format and meaning.

The separate development preparation receipt uses `hydracache.imap.pre074-preparation.v6`
and `docs/testing/imap/0.75/schemas/pre074-preparation.schema.json`. It retains unsigned
resolved development provenance. Its v1 inventory/provenance,
Maven-resolution journal and CycloneDX 1.6 profile are documented in
`docs/testing/imap/0.75/development-sbom.md`; strict replay rejects old/future versions,
missing closure/features, substituted tool/artifact bytes and promoted policy results.
Its only scope is
`pre074_preparation`, with production disabled and all six predecessor/integration blockers
retained. It binds clean source, current tooling/runtime, eleven fixed input artifacts, raw
current-daemon, existing-v1-storage, packaged Java/Hazelcast and external Rust observations,
workspace dependency metadata and two clean-directory Java package reproduction hashes. The
verifier reexecutes trusted current probes and package reproduction; it never
executes a receipt-selected command, binary or classpath. This is not W0 closure, a production
SDK/durable/wire identity, supply-chain attestation, distributed qualification or release evidence.
Version 2 requires a fixed `native-extended.json` artifact with
`imap075-native-observation-v1`; current readers reject v1, missing/unknown fields or
future versions. Historical v1 receipts remain development archives for their original
source/tooling and cannot qualify a v2 producer. The native profile requires the closed
raw-return/final-digest/native-events field set. Native versions/TTL are retained in
native units and never mapped to Hydra owner tokens, logical clocks or watermarks.
Version 3 additionally requires `native-histories.json` with `imap075-native-histories-v1`:
two bounded fixed-seed programs, actual raw invocation/return stamps, native result
types, quiescent final entries/digest, separate callbacks and bounded-checker witness.
The reader independently normalizes/checks raw histories and reexecutes the trusted
current cohort, accepting legal nondeterministic interleavings only for the same
program. Missing, duplicate, foreign, weakened or unknown fields/versions refuse.
Search exhaustion is explicit failure. Current preparation readers reject v2.
Version 4 requires `native-recovery.json`, schema `imap075-native-recovery-v1`.
The recovery fixture admits only bounded, unique, eternal point-write tuples behind
its own writer gate. Exact received callback correlation is required before replacing
the listener and comparing a bounded baseline to owned state. Local registration
generations never claim a native server watermark or production atomic cut. Duplicate,
missing, foreign, cancelled, over-budget or unsupported profile observations refuse
recovery. Native client calls have a five-second invocation timeout; managed probes
have a separate forty-second process envelope. Current readers reject v3/future versions.
Version 5 requires three continuous smoke report/transcript pairs for reference,
native and current local-daemon cohorts. `imap075-soak-profile-v1`,
`imap075-soak-frame-v1`, `imap075-soak-report-v1` and `imap075-soak-identity-v1`
are bounded local development formats. They bind exact source, current producer,
runtime, artifacts, seed, worker PID/platform birth/incarnation, logical progress,
cohort-specific resource units and terminal cleanup. Unknown fields/versions fail.
Unavailable resource samples remain null. Reference outcome bytes include the fixed
28-byte retirement fence; temporary leases/queues must be released at each round.
Native generations remain local listener identities. Daemon resource scope proves
protocol quiescence only and does not invent unavailable IMap owner counters.
Restart always creates a new segment; live prior workers cannot transfer ownership.
An interrupted controller checkpoint can never become completed duration evidence.
Short proof workers retain their 60-second cap; a closed separate soak policy allows
at most 26 hours with explicit host eligibility and cleanup budget. Current preparation
readers reject v4. Implemented hour/6-hour/24-hour profiles do not claim those runs occurred.

The 0.75 migration corpus uses `fixture_version = 1` for bounded development
staging/dry-run readers only. Runtime replica images preserve logical incarnation
within the test cluster and have no persisted reader or production transport
schema. CI receipts use `receipt_version = 3` with explicit `local_ci` scope and
a required current-source scoped coverage report digest;
comparison/release manifests use provisional `contract_version = 1` and reject
unknown fields/versions. None is a production HC/1/HC/2 allocation or an import
endpoint, and local receipts cannot authorize a release.

The cluster schedule/fuzz corpus is a bounded development JSON fixture (`version = 1`,
64 KiB, at most 256 steps). Text operation/stage names allocate no production wire
numbers. Unknown versions/fields and unsupported transitions fail explicitly. CI
receipt v2 requires actual-cluster history and semantic-audit execution in addition to
the v1 proof inventory; old receipts cannot satisfy the new gate. Runtime authenticated
envelopes, online-transfer manifests, chunks and sparse owner-decision deltas are in-process
test types, with no production transport decoder or persisted reader compatibility.

## Upgrade Rules

- Writers may not emit a newer durable or wire artifact until readers in the
  deployment explicitly support it.
- Unknown future schema versions fail closed. A worker must not silently drain a
  table it does not understand.
- Unknown wire versions are treated as decode errors, not panics.
- Forward-only migrations must be idempotent: applying the same migration twice
  leaves the artifact at the same version.

## Raft hash tables in the 0.74 maintenance line

The 0.74.0 Raft build uses `rustc-hash` 1.1.0 in place of `fxhash` 0.2.1.
On x86-64 with Rust 1.88, the comparison matched all 65,544 tested `u64`
keys used for peer IDs. Of the byte keys with lengths 0 through 256, the
128 inputs with lengths congruent to 2, 3, 6, or 7 modulo 8 differed.
The two hashers group tail bytes differently. This comparison is scoped
to 64-bit builds.

Raft indexes pending ReadIndex acknowledgements by the original context
bytes. The hash selects an in-process table bucket. The original context
is carried on the wire and the queue retains the contexts in insertion
order. The sled log uses explicit prefixes and big-endian entry indexes.
The hasher change leaves these wire and storage formats unchanged.
The signed v0.74.0 release was exercised in a three-member rolling
upgrade from v0.73.0 and in rollback with the same persistent volumes.
The registry-package candidate still requires its own artifact-level
compatibility check.

## Server Configuration Reader Policy

`ServerConfig` TOML is an additive, human-authored startup document rather than a
versioned durable or wire artifact. Readers ignore unknown fields so a newer
configuration can be inspected or rolled back by an older binary, but every
recognized field and every TLS, authentication, listener, and role combination
is validated before any listener is materialized. Environment loading starts
from secure defaults, applies StatefulSet-derived identity, and gives an
explicit `HYDRACACHE_CLUSTER_START` value precedence over ordinal inference.
HydraCache does not merge a TOML file and environment variables implicitly;
callers select one source. Credential files are read only for validation/runtime
construction, and credential bytes must never appear in config serialization,
`Debug`, startup errors, or metric labels.

## 0.37 Baseline

`0.37.0` starts this register with the existing invalidation frame and the new
database invalidation outbox schema. Later cluster releases should append raft
log format, replicated value record format, and public client protocols here
before claiming rolling-upgrade compatibility.

## 0.38 Correctness Automation

`0.38.0` adds hook-schema compatibility tracking and reconciliation drift
reports. These reports are assisted-mode guardrails: they make missing hook
schema rows, mismatched hook versions, outbox backlog, and dead-lettered rows
visible to CI/staging gates. They do not make HydraCache a transparent DB proxy
and do not remove the need to install hooks/outbox migrations in the database.

## 0.41 Grid Slice

`0.41.0` registers the first distributed-grid durable and wire-visible seams:
`RaftLogStore` format version `1` for the metadata log seam and HTTP wire
version `1` for encoded replicated/peer value transport. The release ships an
in-memory store and feature-gated example path only; production durable engine
selection remains future hardening work and must add its concrete on-disk format
to this register.

## 0.42 Grid Hardening

`0.42.0` registers the supported durable raft-log format version `1` and the
replicated value-record format version `1`. The durable raft seam refuses unknown
future format versions before opening a store. Replicated value records persist
sealed bytes plus `(partition, version, epoch)` and tombstone state so restart and
anti-entropy can converge without resurrecting deleted keys.

## 0.43 Geo-Distribution And Elasticity

`0.43.0` registers control-plane snapshot format version `1` for operational
self-healing backup/restore. Upgrade checks keep the 0.42 -> 0.43 rolling window
bounded to raft-log format `1`, replicated value-record format `1`, and
invalidation wire frame version `1`; incompatible jumps fail loud before a mixed
cluster step is accepted.

## 0.44 Deterministic Simulation And Scrubbing

`0.44.0` adds checksummed replicated-value envelopes and a scrubber gate for
durable value records. The underlying `ReplicatedValueRecord` payload format
remains `1`; the new `ChecksummedReplicatedValueRecord` envelope format `1`
detects corruption before serving and can repair a corrupt primary copy from a
valid peer copy. Unknown future envelope formats fail closed.

## 0.45 Active-Active Multiregion

`0.45.0` registers the first active-active cross-region data shapes as
compatibility version `1`. CRDT values (`GCounter`, `PnCounter`, `OrSet`,
`LwwRegister`) converge only if all durable and replicated adapters preserve the
same metadata shape. WAN batches (`GeoBatch` / `GeoWrite`) carry HLC,
origin-region, epoch/version, sealed value bytes, and one idempotency key per
entry. Anti-entropy digests (`PartitionDigest` / `VersionSummary`) compare
per-key `(version, epoch)` summaries for one partition.

The 0.45 code exposes these as serde/runtime shapes rather than standalone
codec wrappers. That shape is now registered as format `1`; any future external
codec, durable adapter, or wire transport that changes it must introduce an
explicit versioned envelope and reject unknown future versions before
merge/apply/diff.

## 0.46 Cluster Resilience And Coordination

`0.46.0` registers the resilience artifacts that can survive a transient outage
or cross-process repair path. The replayable invalidation stream snapshot
retains partition, capacity, sequence window, and invalidation events. Hinted
handoff records retain target, key, partition, version, epoch, sealed bytes, and
creation time so replay can suppress stale writes and tombstone resurrection.
Merkle repair exchanges carry inclusive key ranges, tree summaries, repair mode,
and incremental repaired-key watermarks.

The 0.46 shapes are registered as version `1`. Durable adapters must not restore
unknown future invalidation-ring snapshots or hint records silently. Repair
peers must reject unknown future exchange shapes before using them to decide
which keys to exchange.

## 0.47 Cross-Region Session Consistency

`0.47.0` registers the client-visible session consistency formats as version
`1`. Session tokens carry a stable session id, bounded watermark, nonce, logical
issue time, and tamper-evident MAC. Session watermarks carry bounded
partition/region stamps using `(version, epoch, HLC)` ordering and explicit
coarsening accounting.

These formats are part of the causal/read-your-writes contract. Unknown future
token or watermark formats must fail closed before the reader treats them as
evidence for session guarantees. Forged, replayed, wrong-session, or expired
tokens already take the loud error or documented sessionless-rebuild path.

## 0.48 Production Deployment And Security

`0.48.0` registers `BackupManifest` helper format version `1`. The helper
validates manifest version, object length, and checksums before rebuilding the
caller-supplied `BackupDataset`, and refuses unknown future manifest formats
before replaying PITR records. The dataset is not sourced from
`ClientSurfaceState` or the live cluster value plane. In 0.66,
`/admin/backup` remains request-only and reports both
`durable_artifact_created: false` and `restore_point_available: false`.

A live backup/restore compatibility claim is deferred until the server owns a
production backup source, durable object-store adapter, restore sink,
authority/fencing protocol, and key provider. Encrypted live restore and key
rotation are therefore outside the 0.66 compatibility surface.

## 0.49 Ecosystem And External Consumers

`0.49.0` reserves the external client HTTP route boundary at `/client/v1/*`.
The boundary is intentionally separate from internal `/cluster/*` member routes:
public clients cannot hit member handlers by path confusion, and anonymous or
oversized client requests are rejected before protocol dispatch or cache state
mutation. The stable client wire protocol itself is registered as its own artifact
when W1 publishes protocol version `1`.

W1 registers the HydraCache external client protocol version `1`. Framing is a
custom `u32 body_len | u16 protocol_version | postcard payload` binary envelope
over the existing HTTP/2 route boundary, not gRPC. Readers reject unknown future
protocol versions loud. Region-scoped `SubscribeInvalidations` is a dissemination
filter: it may narrow delivery, but it never hides correctness-relevant
cross-region invalidations, and `include_value` is residency-gated.

W2 registers Hibernate L2 provider contract version `1`. The provider contract is
not a Hibernate clone: an external Java `hydracache-hibernate` artifact (planned,
not yet in-repo — see `technical-debt/TD-0005-…`) *would* implement Hibernate ORM
6.x SPI and use the W1 protocol. Regions map to namespaces,
`read-only` maps to `strong-immutable`, `nonstrict-read-write` maps to
`best-effort-invalidate`, and `read-write` / `transactional` map to
`invalidate-on-commit`. Query cache support is timestamp/bulk invalidation or a
loud bootstrap refusal.

W3 registers the client SDK conformance manifest version `1`. The Rust reference
SDK (`hydracache-client`) and the Python SDK (`sdks/python`) use the same
language-agnostic scenarios for protocol negotiation, get/put/invalidate,
near-cache repair, deadlines/retry/idempotency, and stable W4/W5 error contracts.
An SDK is not considered supported unless its runner passes the manifest.

W4 binds public client identities to a bounded tenant roster before namespace
ownership, quota accounting, or tenant-labelled metrics. Over-quota and over-rate
conditions use the existing protocol-v1 stable errors `TenantQuota` and
`RateLimited` with retry-after hints; unknown tenants are refused before dispatch.

W5 registers residency policy format version `1` for authoritative
namespace/key governance. Residency is distinct from performance placement: it
filters legal regions first, then asks placement to satisfy RF inside that set.
WAN links refuse to ship pinned value bytes over forbidden boundaries, reads from
forbidden regions fail closed even if a stale local copy exists, and
policy-narrowing reports explicit eviction/degraded remediation actions.

W6 registers tenant status JSON schema `1` and consumer audit event schema `1`.
`GET /client/v1/status` is read-only and scoped to the verified tenant identity.
Audit events are append-only, redacted, and mandatory for governance/security
refusals: if the configured mandatory sink is unavailable, the guarded operation
fails closed rather than proceeding without an audit trail.

W7 registers Java migration toolkit contract version `1`. The contract is
cache-focused: typed Java clients, Spring Boot 2/3/4 starters, Spring Cache
`native`/`jcache`/`none`, Hibernate L2 delegation, listeners, Micrometer, and
Actuator probes are allowed to build on protocol-v1 behavior. The toolkit must
not imply Hazelcast wire or API compatibility. Unsupported Hazelcast APIs are
listed in `unsupported_hazelcast_apis.txt` and must fail loud with migration
hints instead of becoming silent no-ops.

## 0.50 Interactive Simulator Demo

`0.50.0` registers simulator snapshot JSON schema version `1`. The schema is a
communication surface for the interactive demo and sandbox simulator routes, not
a correctness gate. It serializes the real deterministic `SimWorld` state and
the real `InvariantChecker` verdict. Unknown future schema versions are rejected
loudly by strict readers before rendering, seed sharing, or route consumers treat
the payload as compatible.

## 0.51 Configurable Persistence

`0.51.0` registers `DurableValueStore` on-disk value-store format version `1`
for the feature-gated value-plane persistence backend. The store persists sealed
replicated value records and tombstones in length-prefixed binary envelopes and
verifies checksums before serving. It is intentionally a separate engine from
the raft log store. Unknown future store formats refuse startup; corrupt or
mismatched records fail loud and are not served.

W4 registers `DurabilitySnapshotManifest` format version `1`. Snapshot manifests
record the namespace and covered write watermark `(partition, version, epoch)` so
recovery can fail loud instead of guessing what a scheduled snapshot contained.
Unknown future manifest formats or checksum mismatches are rejected before the
manifest is trusted.

## 0.52 IMap And Fenced Lock Java Surface

`0.52.0` bumps the HydraCache external client protocol to version `2` while
keeping the protocol `1` reader window open. The frame shape stays the ADR-0007
custom length-prefixed binary envelope over HTTP/2; v2 is an operation-family
extension, not a transport swap. Ordinary protocol-v1 cache requests continue to
receive protocol-v1 response frames/envelopes. Any v2-only IMap/Fenced Lock/CAS
operation sent on a v1 envelope is rejected with `IncompatibleVersion` before
dispatch so older clients never observe a v2-only response shape.

W3/W5 add the v2 fenced-lock and IMap CAS request/response family: `TryLock { ns, key,
lease_ms, wait_ms, level }`, `Unlock { ns, key, fence }`, `RenewLockLease { ns,
key, fence, lease_ms }`, `ForceUnlock { ns, key }`, `GetLockOwnership { ns, key }`,
`CompareAndSet { ns, key, expected, new_value, level }`, and
`RemoveIfValue { ns, key, expected, level }`, and
`SubscribeEntryEvents { ns, region, from, include_value, projection }`; responses include
`LockAcquired { fence }`, `LockBusy`, `LockReleased`, `LockLeaseRenewed`,
`LockOwnership { fence, locked }`, `CasApplied { new_version }`, and
`CasMismatch { current }`. `CasExpectation::Present` is the replace-if-present
form and must mismatch absent/tombstoned keys rather than inserting. Weak
consistency levels are rejected as a stable conflict envelope; non-leader
lock/CAS endpoints return a retryable backend unavailable envelope with a leader
hint instead of applying locally.

W6 registers `EntryEventProjection`, `EntryEventSource`, `EntryEventKind`,
`EntryEvent`, and `EntryListenerContract`. The only supported listener contract
is a bounded, coalesced cache signal with lag/drop counters; it must not be
interpreted as a durable business event log. Sources that do not prove
`Removed` or `Evicted` project to `Invalidated`, and ordinary writes project to
`Upserted` rather than fabricating separate `Added`/`Updated` transitions.

The single-key conditional/fenced-lock engine state remains registered as
version `2`: session-bound lock ownership, logical leases, reentrancy count, and
the conditional tombstone used by remove-if-value are applied through the
deterministic state machine. Readers or services that do not understand those
states or error variants must fail loud before serving the 0.52 lock/CAS surface.

## 0.53 Interactive Cluster Lab

W1 bumps the simulator snapshot JSON schema to version `2`. The new fields make
the previously implicit cluster-formation/election model visible to browser,
WASM, and sandbox consumers: top-level `formation_phase`, `election_source`, and
`election_disclosure`, plus per-node `vote_state`, `voted_for`, and
`votes_received`. The current W1 election path is explicitly `sim-model`; it is a
deterministic teaching model over the simulator FSM and must not be described as
the production consensus implementation. Unknown future snapshot versions
continue to fail closed before rendering.

W2 bumps the simulator snapshot JSON schema to version `3`. The new `in_flight`
array carries typed network and election messages (`heartbeat`, replication,
ack, vote request/response, and leader heartbeat), with deterministic ids,
source/destination nodes, optional keys, sequence/term, and logical delivery
timing. The array is capped by `MAX_IN_FLIGHT_RENDERED`; omitted records are
reported through `over_budget.in_flight_summarized` so UI and replay consumers
can detect summarized evidence instead of mistaking it for an empty network.

W3 bumps the simulator snapshot JSON schema to version `4` and registers
`ReplayScriptV1` format `1`. The new manual-mode fields expose client actors,
namespace subscribers, bus-carried subscriber events, lag/drop counters, and
per-node sync progress. `ControlActionV1` is the shared control surface for
native tests, WASM, and sandbox routes; actions outside the current implemented
work item fail loud until their owning work item lands.

W4/W5 bump the simulator snapshot JSON schema to version `5`. Topology controls
(`isolate`, `rejoin`, `disable`, `enable`, `add_node`) now execute through
`ControlActionV1`; snapshots expose disabled nodes, deterministic rebalance
progress, current lab mode, active scripted scenario, and replay-visible
intervention count. The W4 add-node/reshard path is a simulator model for the
lab and does not claim production ownership movement.

## 0.55 Durable Store Hardening

W4 registers `ClusterCheckpointManifest` format version `1` for coordinated
cluster-wide consistent cuts. The manifest is separate from
`DurabilitySnapshotManifest`: node snapshots prove durable local coverage, while
the cluster checkpoint records the controller barrier watermarks that define the
cut. Restore and rescale readers accept only format `1`, verify checksum and
per-partition coverage, reject partial/torn cuts, and fence checkpoints older
than the current authority epoch before serving or redistributing data.

## 0.60 Networked Grid Hardening

W3 registers the `node-identity.json` member identity file at format version `1`.
The file lives in the member `storage_dir` beside the raft log and pins
`node_id` plus its derived `raft_node_id` to the durable member state. Readers
accept only version `1`, refuse unknown future versions, and fail startup when an
explicitly configured `node_id` conflicts with the persisted identity. Address
changes without an explicit conflicting id keep the persisted identity so the
raft log is not orphaned by a listen-address change.

W4 persists raft `ConfState` through the existing durable raft log store so voter
add/remove survives restart. This does not introduce a separate public manifest
or file-format version; compatibility remains governed by the existing raft log
store and the pinned raft/protobuf dependency pair.

## 0.62 Cluster Correctness Test Hardening

`0.62.0` enables raft pre-vote by default in the metadata runtime. The mixed
window is intentionally one release: pre-vote and non-pre-vote nodes can still
exchange the same raft protocol messages, but new rolling upgrades should move
the whole cluster to the pre-vote default before relying on partition-rejoin
stability evidence.

The release also tightens the networked daemon raft sender mapping. Wire sender
ids are now resolved through the same stable node-id to raft-id mapping used by
the outbound sink; unknown senders fail loud instead of falling through a
parse-first shortcut for integer-like node ids.

The raft metadata golden-vector corpus is registered as compatibility version
`1`. It covers command envelopes, wire-message payloads, `ConfState`, and
snapshot `ConfState` bytes. Any future codec change must either preserve these
vectors or regenerate them with an explicit compatibility note in the same PR.

The `test-failpoints` feature and `fail` dependency are test-only. They must not
appear in the default server/operator/raft release graphs; `cargo xtask
verify-no-test-features` enforces that boundary.

## 0.65 Redis Debt Safety Net

`0.65.0` does not widen the public Redis command set or distributed deployment
claim. The RESP listener remains a standalone, node-local facade, and the
stable debts `resp-cross-endpoint-key-visibility` and
`resp-cross-endpoint-lock-safety` keep that limitation executable through
real-process flip-sentinels.

The native client protocol keeps the published v1 minimum surface and accepts published v2 and frozen
v3 frames. Post-v1 operation families are rejected at the version-aware codec boundary.
Fixture provenance and digests bind those bytes to their historical source, and
compatibility tests require v1/v2/v3 requests to complete without receiving v4
conditional-result shapes. Envelope and inner-frame versions must agree before
any mutation. Protocol v4 remains the first version that exposes conditional
put/lock result shapes; the new Redis characterization does not backport them.

The Redis conformance manifest itself is now a compatibility artifact: command
routes, stable case ids, current/target debt claims, structured test layers, and
real Rust test references are checked by `cargo xtask doc-check`. A future
backend refactor may change implementation ownership, but it must preserve the
client-surface and RESP characterization layers and explicitly invert the
deployment sentinels when it pays a documented debt.
## 0.69 executable migration evidence

The Java facade claim is bounded by
`docs/integrations/hazelcast_borrowed_suite.json`: it is source-compatible for the listed adapted
expectations only, not a Hazelcast interface, runtime, or wire implementation. Default Hazelcast
lock reentrancy remains a documented divergence; server-side entry processing remains unsupported.
The gated proof executes the facade through the real Java HC/2 client and production daemon. Lock
leases expire in the production state machine; Java `FencedSession` loss is separately proved and
does not imply that facade locks are session-bound.

The DB conformance claim covers SQLite and PostgreSQL transactional outbox enqueue, worker drain,
and commit-scoped `InvalidationWait` behavior. A receipt waits only for rows with its namespace and
commit position; later pending rows do not block it. It does not promote `NoWait` into a
read-after-write guarantee.

This is a source-level change for custom `InvalidationOutbox` implementors: 0.69 requires the new
`status_for_commit` method. Returning namespace-wide status from that method violates the receipt
contract even if it compiles; adapters must filter by both namespace and exact commit position.
`crates/hydracache-db/tests/custom_outbox_contract.rs` is the compiling downstream-style migration
fixture and can be copied as the adapter skeleton.

The SQLx PostgreSQL claim is exercised against the digest-pinned 16.4 floor and current major 18.
This matrix is the declared 0.69 evidence boundary; other PostgreSQL majors are not implied by it.

HC/1 client compatibility is executed for the library commits behind `v0.62.0`, `v0.62.1`, and
`v0.63.0`. HC/2 is not reimplemented in 0.69: the complete retained nine-row 0.68 compatibility
artifact remains a required prerequisite.

## 0.72 Management Center 2.0

The read-only `/management/v1` JSON contract starts at schema version `1`. The first registered
runtime DTOs are `ClusterFormationSnapshot`, `PlacementDecisionTrace`, `DurableRecoveryStatus`,
and `ConsensusProgressSnapshot` from `hydracache-observability`. They are observations only and do
not admit members, choose/commit placement, repair storage, or advance Raft state.

Readers accept schema version `1` and reject any other top-level schema version through
`validate()` before publication or rendering. Unknown future enum/reason values deserialize to an
explicit `unknown` variant and must remain unavailable/partial; they never fall through to serving,
applied, clean, repaired, or PASS. Cross-field validation rejects discovery-as-authority,
serving without live authenticated/admitted/current state, unstable placement order, placement
progress contradictions, clean recovery with loss/corruption/partial evidence, and Raft progress
where snapshot/applied/commit/catch-up positions are incoherent.

Candidate, reason, label, identity, and selected-peer collections have exported hard limits.
Changing a limit or field meaning is a compatibility change and requires new goldens plus a
documented reader window. These DTOs are not persisted in 0.72; if a later work item retains
recovery or placement status on disk, that artifact receives a separate format registration and
crash-recovery contract before use.

The first server-backed routes are `/management/v1/capabilities`, `/management/v1/dashboard`, `/management/v1/formation`,
`/management/v1/consensus/progress`, and `/management/v1/persistence/recovery`. They are available
only on the internal admin listener and currently reuse its verified privileged identity boundary.
The routes accept GET and body-free HEAD; mutation methods are not registered. Formation reads the
committed roster and Raft progress through `GridControlPlaneHandle`, hashes node identities before
serialization, and joins remote progress only through the authenticated
`/cluster/management/v1/snapshot` route. Recovery deliberately returns
`unknown/status-not-retained` until a real retained source is connected; process liveness is never
upgraded to a clean recovery claim.

The W3 cluster snapshot RPC uses schema version `1` and is unavailable on public client listeners.
Targets are resolved only from the current committed roster; browser URLs and discovery-only
candidates are never inputs. Collection is capped at 100 members, concurrency 8, 500 ms per peer,
1.5 seconds per refresh, 256 KiB per peer response and one coalesced in-flight refresh. Its
one-second immutable cache rejects authority-epoch or observation-sequence regression. Missing,
late, incompatible, duplicate and identity-mismatched observations remain bounded partial evidence;
they are never zero-filled or retried until shown green.

List responses are capped at 100 items and 256 KiB. Continuations are 30-second opaque server-side
cursors bound to route class, authority epoch, and observation sequence; a changed snapshot returns
`snapshot-changed` instead of merging pages. The cursor registry retains at most 1,024 records.
These limits and source ownership are mirrored in the machine-checked 0.72 source and bounds
registries under `docs/testing/management-center/0.72`.

The W4 dashboard consumes typed management snapshots and does not parse the Prometheus endpoint.
Its charts are explicitly browser-local history since the page opened: at most 24 series, 360
points per series, 4,320 points overall and 256 KiB of encoded ring state. Oldest samples are
evicted, hidden/offline tabs pause collection, obsolete fetches are aborted, and retry delay is
bounded with jitter. A new authority epoch resets all series; a counter reset produces a gap while
gauges remain point values. Missing, non-finite, partial, stale and modeled observations are never
coerced to zero or live. The dashboard currently reports CPU, RSS, retained bytes, uptime and TTL
backlog as unavailable because no authoritative source is connected; later work items may fill
those fields without changing their null/unavailable meaning.

W5 adds `/management/v1/cluster/members`, `/management/v1/cluster/formation`,
`/management/v1/cluster/partitions`, and the non-enumerable
`/management/v1/cluster/placement-traces/{opaque_id}` resource. The original
`/management/v1/formation` path remains a compatibility alias. Member and ownership rows are bound
to one authority epoch, observation sequence, and node generation. Only the local member exposes
proved process/cache facts; unavailable remote CPU, RSS, file descriptor, task, client, and
partition measurements remain null. Configuration is represented by a non-reversible digest over
an explicit secret-free field allowlist.

Partition ownership and placement traces are published only from a validated runtime topology
observation matching the request's exact epoch (and, for ownership, sequence). In runtimes without
that source, real repair/reshard counters remain visible while assigned, unassigned, distribution,
and trace link stay unavailable. Placement candidates have deterministic selected-first order and
stable reason order. `committed` and `applied` are distinct outcomes with distinct progress indexes;
unknown, malformed, and stale opaque trace identifiers return the same 404 response.

W6 adds the admin-only `/management/v1/clients` schema version `1`. It reports a fixed, sorted
protocol domain (`hc1`, `hc2`, `resp`) from node-local runtime accounting. HC/2 and RESP retain
process-lifetime accepted/closed counters and live-owner gauges; where lifecycle dimensions are
available, `accepted - closed = active` is a validated invariant. HC/1 exposes only counters its
request-oriented transport can prove, so connection totals remain null and the response remains
partial. Missing buffered-byte, reconnect, slow-client, cleanup-lag, or quota sources are null,
never zero-filled. Per-client detail is not advertised until a bounded process-scoped opaque
registry exists, preventing remote address, identity, certificate, token, tenant, key, payload,
and session-token disclosure.

W7 adds caller-scoped `/management/v1/namespaces` and
`/management/v1/namespaces/{namespace}/caches` resources. The verified client/tenant headers are
resolved against the server-side tenant roster before totals are computed. An identity/tenant
mismatch returns 403; both a hidden namespace and a nonexistent namespace return the same 404 on
the detail route. The DTO never repeats tenant identity and never exposes keys, values, tags,
loader errors, raw policy, request payloads, or listener data.

Namespace entry/logical-byte usage and quota values come from the exact 0.71 tenant accounting.
Physical retained bytes, hit/miss/load, TTL backlog, tag/index, conditional, idempotency, audit,
backup, and breaker values remain null until a tenant-scoped owner source can prove them. The
single `client-surface` cache row is therefore partial and explicitly quality-tagged. Subscription
status for isolated tenants no longer reuses the global process gauge, preventing a cross-tenant
count oracle.

W8 adds the admin-only `/management/v1/healthchecks` catalogue. Stable check IDs, status/category
enums, remediation codes, evidence codes, threshold units and evaluation version are compatibility
artifacts. The server evaluates checks from immutable typed inputs; the browser only filters and
renders returned verdicts. Missing, partial, modeled, mixed-epoch, incoherent, or required truncated
evidence is `UNKNOWN`, never `PASS`; `DISABLED` requires explicit configuration. The headline is
the worst known status while UNKNOWN remains a separate count. Recovery improvement is accepted
only from a strictly newer coherent observation in the current authority epoch, so stale `Clean`
cannot overwrite newer `Degraded` evidence.

W9 adds the opt-in `/management/v1/history` fixed-query adapter. The browser can select only the
registered `replication_success`, `replication_failure`, `cache_entries`, or
`admission_queue_depth` query
ID plus bounded start/end/step values; PromQL, origin, headers, redirects, and credentials are not
wire fields. The configured origin contains scheme/host/port only. HTTPS is required unless HTTP
is explicitly allowed, and private/loopback destinations require a separate explicit allowance.
Every DNS answer is checked before a socket opens and the reviewed address is pinned for the
request. Range, point, series, response-byte, concurrency, token-file and deadline limits are
compatibility-visible. Labels and upstream error bodies are discarded. Disabled or failed history
never replaces the bounded browser-local W4 ring, and remote/local series are not spliced.

W10 adds authenticated GET-only `/management/v1/persistence`, `/management/v1/operations`, and
`/management/v1/audit` resources. Persistence configuration never exposes its destination and a
backup-age observation is not a verified artifact. Verified backup/restore identity, size and
capacity remain null until a durable owner retains that proof. Recovery remains
`unknown/status-not-retained` when no `RecoveryReport` survives startup.

The operation journal retains at most 128 newest records for the current process generation;
audit metadata retains at most 256 transitions. Eviction and generation are explicit. `requested`,
`accepted`, `running`, `completed`, `failed`, and `unknown` are distinct wire states; only legal
forward transitions are accepted and terminal records cannot change. The audit view covers only
these management transitions and contains no keys, values, paths, credentials, tenant/client
identity, or raw error text. The console issues only GET requests for all three views.

W11 changes the management authorization contract from the legacy write-admin marker to a distinct
`management.read` capability on every `/management/v1/**` route. Write-admin identities continue to
imply read; a tenant-scoped reader does not. This is an internal-admin-listener header contract, not
a public bearer credential: any remote reverse proxy must authenticate the caller, strip inbound
`x-hydracache-*` headers and install verified identity/capability headers. The console now emits
`x-hydracache-management-read: true` and no write-admin header.

Management reads have a separate frozen concurrency ceiling of 16 and fail fast with HTTP 429 when
saturated. Static and JSON responses add restrictive CSP/no-sniff/no-referrer/no-store headers;
assets remain same-origin with no runtime CDN dependency. These protections and the exact npm/SBOM
inputs are package-visible behavior for 0.72 and may only be relaxed through a reviewed compatibility
change with replacement security evidence.

W13 freezes five separately named compatibility artifacts in
`docs/testing/management-center/0.72/compatibility.toml`: formation, placement trace, durable
recovery, health catalogue/evaluation, and consensus progress, all at schema version `1`. They are
read models and are not persisted. A 0.72 reader accepts only the registered schema, maps supported
future enum values to explicit `unknown`, and rejects an unknown top-level schema before rendering.

Before a 0.72 member sends `/cluster/management/v1/snapshot`, it authenticates and reads the bounded
`/cluster/management/capabilities` endpoint. A 0.71 peer has no such endpoint, so it is recorded as
`incompatible`/partial and never receives the unsupported snapshot POST. This is intentionally not
zero-filled: apply lag, recovery cleanliness, membership admission, and serving state remain
unknown. The capability is part of the aggregation cache key, so a peer upgrade invalidates the
cached partial observation.

`HYDRACACHE_MANAGEMENT_API_ENABLED=false` removes both `/management/v1/**` and the embedded
`/console` assets while preserving `/cluster/overview`. This is the rollback and old-bookmark
window; callers must treat 404 as absence of the 0.72 capability, not as an empty healthy cluster.
The exact console, its server-embedded copy, source registries, and CycloneDX SBOM are packaged in
one deterministic bundle whose manifest records every file SHA-256, a set digest, and the exact
40-character candidate commit. Verification rejects dirty-tree release packaging, an altered
file, a rebuilt substitute, or a source-commit mismatch.
