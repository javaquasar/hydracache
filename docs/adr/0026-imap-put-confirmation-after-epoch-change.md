# ADR-0026: Confirm an Applied Anonymous PUT After an Unrelated Epoch Change

## Status

Accepted on 27 December 2026. [Owner decision](../testing/imap/0.75/od7-owner-decisions-20261227/README.md)

PLAN-020 stages A, B1, B2 and B3 passed their stage reviews. The live M3 measurement has not run
with this change. M3, OD-7, W10i and I5 remain open.
[PLAN-020 and evidence](../plans/0.75/PLAN-020.md)

## Context

A member can durably install a point PUT, collect the required durable backup acknowledgements
and apply its Raft certificate before the owner decides what to reply. Raft uses a shared placement
epoch, so a transfer elsewhere can advance it while the writer's partition and authority stay
valid. The decision must identify the effect of this live invocation and bind it to the original
deadline. Identical anonymous writes can have distinct effects.

## Options Considered

- Refuse after any epoch advance. This reports an unknown outcome even when the exact write is
  certified and its placement remained valid throughout the invocation.
- Compare two placement snapshots. Matching endpoints can hide an intervening assignment, a
  transfer task, a generation change or a change to the partition certificate.
- Check only the first Start command. Promote, Cancel, repairs and membership changes can also
  affect placement or eligibility. Several transitions can apply together.
- Add a second barrier to every PUT. This adds a quorum round on the ordinary path and still
  needs evidence about transitions between barriers.
- Track the partition from the first trusted owner route and collect fresh proof only when a later
  epoch is observed after installation.

## Decision

Track continuity from the first trusted owner route until the final decision. The eligible
operation is a live unconditional anonymous point PUT without TTL that installed a fresh
mutation. It has every required durable acknowledgement for that exact mutation and observes its
first effective predecessor-to-certificate transition during the invocation. The effect occurs
when that certificate is applied. The reply decision and later client receipt are separate events.

For an unrelated epoch advance, each confirmation attempt uses one candidate epoch. Every
original backup, in slot order and with its original generation, proves the original
certified prefix in the candidate epoch. A fresh Safe ReadIndex covers the candidate after
the backup proofs. Under storage exclusion and the Raft apply lock, the owner verifies the
original local pending image, current certificate, placement, scope, admission, continuity and
fully applied commit watermark. During observation, its partition must stay clear of unfinished
transfers and unintended certificate changes. The owner, backups, Raft term, leader and voting
configuration must remain valid and unchanged.

The owner decides strictly before its original deadline. For a forwarded PUT, the ingress
also decides strictly before its original deadline. The response carries the version and
installation epoch of the original effect. Proof collection may repeat within the same deadline.
Each attempt collects its own backup evidence and barrier, with no second installation,
replication or proposal. Missing evidence after installation means `outcome_unknown`.
Reused pending mutations, restarted invocations, identified, conditional, expiring and bulk
writes are outside this rule. ADR-0024 governs authoritative reads.

The same v1 transfer commands remain in use. An initiator timeout does not withdraw a v1 command
already sent, and consent given before a v1 proposal is not bound to the original term or voting
configuration. After an unknown transfer outcome, check the actual wave, assignment and
certificate. Cancel does not prevent a new independent promotion. Anonymous PUT has no durable
invocation identity, and v1 gives no guarantee of a distributed pause. StartV2, PromoteV2 and
CancelV2 are deferred beyond 0.75.

## Consequences

The normal path retains its existing RPCs. The live watch adds local registration, transition
checks and cleanup. Each confirmation attempt can add one probe per synchronous backup and one
Safe ReadIndex. Retries hold the partition writer and can delay moves or other operations.
An affected partition, changed authority, missing image or expired deadline can still produce
an unknown outcome. Two durable copies alone do not prove an accepted certificate.

The trace records confirmation attempts and the point of decision. It does not establish
complete cluster history. Clean M3 requires zero unknown PUT outcomes for one writer and for two
writers, with each writer issuing operations through drain completion.

## Revisit When

Revisit the cost after the two clean M3 profiles and the required fault histories are verified.
Review the compatibility proposal before adding protected transfer commands or durable
invocation identity.
