# Architecture Decision Records

Use ADRs for decisions that affect architecture, public API, durable formats,
wire compatibility, or long-term product direction.

## Index

| ADR | Status | Decision |
| --- | --- | --- |
| [ADR-0001](0001-gossip-liveness-vs-raft-topology.md) | Accepted for 0.41 | Gossip/discovery is liveness input; Raft/topology is authority. |
| [ADR-0002](0002-raft-log-store-durability-contract.md) | Accepted for 0.41 | Raft log storage contract and durability seam. |
| [ADR-0003](0003-replication-strategy-and-effective-map.md) | Accepted for 0.41 | Replication strategy and effective owner/replica map. |
| [ADR-0004](0004-rebalance-plan-as-data.md) | Accepted for 0.41 | Rebalance is modeled as explicit plan data. |
| [ADR-0005](0005-tombstone-gc-vs-repair-boundary.md) | Accepted for 0.41 | Tombstone GC is bounded by repair safety. |
| [ADR-0006](0006-why-not-clone-hibernate-hikaricp.md) | Accepted for 0.49 | Provide a Hibernate L2 provider; do not clone Hibernate/HikariCP. |
| [ADR-0007](0007-client-wire-framing.md) | Accepted for 0.49 | Use custom length-prefixed binary framing over HTTP/2, not gRPC. |
| [ADR-0008](0008-ownership.md) | Proposed for 0.37 | HydraCache owns cache metadata, not the user's DB transaction. |
| [ADR-0009](0009-replication.md) | Proposed for 0.37 | Invalidation buses carry intent, not cached values. |
| [ADR-0010](0010-consistency.md) | Proposed for 0.37 | Database cache consistency defaults to eventual with explicit barriers. |
| [ADR-0011](0011-transport.md) | Proposed for 0.37 | Notification transports are wake-up signals; durable outbox is source of truth. |
| [ADR-0012](0012-durability.md) | Proposed for 0.37 | Outbox durability and idempotency advance only after apply. |
| [ADR-0013](0013-local-single-flight.md) | Accepted for 0.2 | Local cache misses for the same key share one loader execution. |
| [ADR-0014](0014-tag-generation-invalidation-safety.md) | Accepted for 0.4 | Tag generations prevent write-after-invalidate races. |
| [ADR-0015](0015-transaction-companion-adapters.md) | Accepted for 0.38 | SQLx transaction companion is explicit; Diesel/SeaORM companions are deferred. |
| [ADR-0016](0016-raft-in-wasm-lab.md) | Accepted for 0.53.1 | Server lab uses real raft election; wasm remains a labelled validated sim-model. |
| [ADR-0017](0017-operator-tooling.md) | Accepted for 0.56 | Use kube-rs for the Kubernetes operator. |
| [ADR-0018](0018-hazelcast-compatibility-surface-boundaries.md) | Accepted | Hazelcast surface boundaries: embedded facade + client-protocol facade + migration bridge supported; member co-clustering will NOT be supported. |
| [ADR-0019](0019-hc2-client-transport.md) | Proposed for 0.68 | Prefer gRPC/protobuf for HC/2, subject to real TLS, Java, cancellation, and slow-consumer W0 evidence. |
| [ADR-0020](0020-deferred-qualification-and-source-only-client-distribution.md) | Accepted for 0.68 | Defer 0.67.1 bare-metal qualification, publish Rust libraries plus the Rust HC/2 client under hosted evidence, and keep Java/Python clients source-only. |
| [ADR-0021](0021-management-center-frontend-toolchain.md) | Accepted for 0.72 | Use strict TypeScript, Preact, and Vite with deterministic content-hashed embedding. |
| [ADR-0022](0022-retain-canonical-key-representation-for-074.md) | Accepted for 0.74 local candidate | Retain canonical key identity and defer representation migration because the measured isolated ceiling is below the frozen floor. |
| [ADR-0023](0023-verified-session-and-native-value-ownership.md) | Proposed for post-0.73 decision | Require an authoritative policy generation for reusable verification and a versioned `Bytes` response for zero-copy native GET. |
| [ADR-0024](0024-imap-quorum-backed-read-barrier.md) | Accepted architectural selection for 0.75 | Require a request-scoped quorum-backed barrier for authoritative member reads; production and cost admission remain open. |
| [ADR-0025](0025-imap-cluster-time-authority.md) | Proposed for 0.75 | Bound member clock observations for expiry using a managed Linux chrony profile. |
| [ADR-0026](0026-imap-put-confirmation-after-epoch-change.md) | Accepted for 0.75 | Confirm an in-flight anonymous PUT across unrelated epoch advances using continuous authority and fresh backup and quorum proof. |

## Naming

ADR files use a single monotonic filename scheme:

```text
0001-short-kebab-title.md
0002-short-kebab-title.md
```

Do not introduce `ADR-0001-*` filenames or reuse an existing numeric prefix.

## Template

```text
# ADR-0001: Short Title

## Status

Accepted | Proposed | Replaced | Superseded

## Context

What problem are we solving?

## Options Considered

- Option A
- Option B
- Option C

## Decision

What did we choose?

## Consequences

What gets easier?
What gets harder?
What must we watch?

## Revisit When

What would cause this decision to change?
```
