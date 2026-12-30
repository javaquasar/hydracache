# ADR-0026: Confirm an Applied Anonymous PUT After an Unrelated Epoch Change

## Status

Accepted on 27 December 2026. [Owner decision](../testing/imap/0.75/od7-owner-decisions-20261227/README.md)

PLAN-020 stages A, B1, B2 and B3 passed their stage reviews.
[PLAN-020 and evidence](../plans/0.75/PLAN-020.md)

Amended on 29 December 2026 by PLAN-027.2 for verified changes of the applied Raft configuration,
PLAN-027.5a for continued authority and epoch changes before a certificate takes effect, and
PLAN-027.5b1 for waiting for a synchronous backup within the original write deadline.
The 28 December M3 runs recorded seven confirmations after an epoch advance, with an error
in every run under writes and all acknowledged writes preserved. M3, OD-7, W10i and I5 remain open.
[Diagnostic runs](../testing/imap/0.75/od7-local-m3-20261228/README.md)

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

Track continuity from the first trusted owner route until the final decision. If a direct PUT
finishes a predecessor under PLAN-022, register the successor against the exact certified
predecessor under the Raft apply lock after rechecking the route and authority. The eligible
operation is a live unconditional anonymous point PUT without TTL that installed a fresh
mutation. It has every required durable acknowledgement for that exact mutation and observes its
first effective predecessor-to-certificate transition for its installed image during the live
invocation. That transition is the effect. The reply decision and later client receipt are
separate events.

The partition stays continuously eligible. Its owner, ordered backup identities and generations,
and scope remain the same. An unfinished transfer affecting the partition or an intervening
certificate change disqualifies confirmation. The owner observes
every applied configuration transition, and a verified transition can preserve the watch.
Each transition invalidates earlier attempts and authority proofs. An unfinished joint
configuration cannot authorize confirmation.

After an unrelated epoch advance or a verified configuration change since proposal admission,
every original backup proves the exact certificate in the new candidate's epoch. A fresh Safe
ReadIndex is issued after the probes in the candidate's applied configuration. It covers the
candidate and configuration indices. Under storage exclusion and the Raft apply lock, the owner
checks the exact installed image, current certificate, roles, scope, admission and continuity.
The final cut still has the candidate's authority and covers the read index with applied equal
to commit.

With the same epoch and configuration, the exact applied certificate gives the ordinary
successful reply, including when a leader or term changes before or after application. This
reply requires neither a registration nor additional probes or ReadIndex.

PLAN-027.5b2b preserves eligibility for confirmation after an epoch or configuration change
across elections when the live registration already observed the effect. A verified configuration
that removes the former leader preserves the eligible effect while the owner remains a voter.
Raft keeps observing the partition and invalidates earlier proofs. Confirmation waits for an
eligible leader, an applied commit in its term and the end of any local leadership transfer.
Each attempt probes every original backup and obtains a fresh Safe ReadIndex within the original
deadline. A different leader in the same term revokes eligibility.

PLAN-027.5b2d preserves the live registration of a direct PUT with a fresh installation across
elections, including after confirmed or possible submission. A submitted certificate is observed
until its exact effect or until an unrelated applied epoch advance permanently excludes it.
The owner never submits that certificate again. A Ready error fences the runtime and revokes
the registration, as do snapshot restore and removal of the owner from the voters.

An unsubmitted fresh image can be retained in the same epoch. An invalidated proposal requires
a new image at the current epoch. The owner waits for eligible authority and a commit in its
term, obtains a new Safe ReadIndex tied to that authority generation, proves exact predecessor
coverage at every original backup and verifies the local pending image. An epoch advance requires
installation and flush. A fresh replacement has the same pre-submission rights as the initial
image. The owner collects new durable acknowledgements from every original backup before proposing
within the original deadline. At unchanged epoch and configuration, the same ordinary reply rule
applies to the first proposal and to a replacement. A changed epoch or configuration requires
confirmation of the exact effect through the live registration.

The owner decides strictly before its original deadline. For a forwarded PUT, the ingress
also decides strictly before its original deadline. The response carries the version and
installation epoch of the original effect. Proof collection may repeat within the same deadline.
Each attempt collects its own backup evidence and barrier. For the accepted image the owner
renews confirmation evidence. A direct PUT can continue after a proposal refusal attributable to
a verified authority change before submission, or after an unrelated epoch advance that Raft
observed before the old proposal could take effect. The owner obtains a fresh Safe ReadIndex for
the observed attempt. Every original backup proves coverage of the exact predecessor at the
current epoch. The owner verifies the original pending image, unchanged roles and scope, and the
applied and committed indices under the apply lock. An epoch advance allows replacing the pending
image by changing its epoch alone. A configuration-only change retains the image and requires
proof that submission was never possible. In either case the owner collects a complete new set of
durable acknowledgements before proposing. At the same epoch a possibly submitted proposal can
only be observed. The response names the epoch and version of the certificate that took effect.
For a direct PUT with a fresh installed image, an Apply call failure on the current cut can
start a wait for that backup. After each failed call the owner must obtain a fresh exact
`ReplicaPrefix(F,R₀)` from that backup for the current placement epoch F and predecessor R₀.
The owner may send the same Apply only while the installed image is exact, the live watch and
fence authorize the retry, the phase is before proposal, and the original deadline permits it.
An unreadable or mismatched response ends the attempt. A failed coverage call during continuation
or pinned assignment readiness can wait for the same backup under the same proof and cut. The
owner pauses 5 ms before each Apply recovery probe and between coverage attempts, within the
original deadline. A verified cut change requires a new set of acknowledgements. Earlier exact
acknowledgements remain valid only within their own cut.
Until the first entry into the write-fence callback, a direct anonymous,
unconditional point PUT without TTL can wait for an eligible leader under the
registration from its first local route. That registration preserves the exact
predecessor, owner, ordered backup identities and scope. Raft observes each
unrelated consecutive epoch advance and each saved configuration advance, including
when they occur together. The owner remains a voter throughout. A different known
leader in the same term revokes the registration, including across a leader gap.

Each Safe ReadIndex requires an eligible voting leader, a commit in its term, an
applied non-joint configuration, and no known local leadership transfer. The proof
binds the watch, authority generation and applied admission index. A replacement
requires a witnessed change and monotone progress in epoch, configuration index
or generation. Before the first callback, the owner reauthorizes the route and
checks readiness under the current proof within the original absolute deadline.
The callback ends this permission, including when it starts PLAN-022 predecessor
handling. The successor uses its own registration under its certified authority.
The existing PLAN-019 route update rules apply to callers outside this observation.
Catch-up on an unchanged cut keeps the ordinary reply: `Stored` once the exact certificate
is applied in the same epoch. The M3 trace validator is stricter and accepts a later watch
revocation only when the recorded effect precedes it.

Forwarded PUTs currently retain only the applied-certificate confirmation path. PLAN-027.5b
extends continuation to them. Missing evidence after
installation means `outcome_unknown`.
The internal confirmation gives the client no permission to resubmit the anonymous operation.
Reused pending mutations, restarted invocations, identified, conditional, expiring and bulk
writes are outside this rule. ADR-0024 governs authoritative reads.

The same v1 transfer commands remain in use. An initiator timeout does not withdraw a v1 command
already sent, and consent given before a v1 proposal is not bound to the original term or voting
configuration. After an unknown transfer outcome, check the actual wave, assignment and
certificate. Cancel does not prevent a new independent promotion. Anonymous PUT has no durable
invocation identity, and v1 gives no guarantee of a distributed pause. StartV2, PromoteV2 and
CancelV2 are deferred beyond 0.75.

## Consequences

The normal path retains its existing RPCs. The live watch adds local registration, configuration
and placement transition checks, and cleanup. Each confirmation attempt can add one probe per
synchronous backup and one Safe ReadIndex. Each continuation attempt can add the same quorum
round and predecessor probes, a full durable replica round, and one owner install and flush when
the epoch advances. A lagging backup may add predecessor probes and Apply attempts for its slot.
The owner can wait for a stable voting configuration
within the original deadline. Waiting and retries hold the partition writer and can delay moves
or other operations. Lost continuity or incomplete evidence at the deadline leaves the outcome
unknown. Two durable copies alone do not prove an accepted certificate.

The trace records continuation and confirmation attempts and the point of decision. Complete
cluster history is a separate acceptance requirement. Clean M3 requires zero unknown PUT outcomes
for one writer and for two writers, with each writer issuing operations through drain completion.

## Revisit When

Revisit after independent clean M3 series and the required fault histories. Measure the extra
probes, quorum rounds and writer hold time, including time spent waiting for a stable configuration.
Reassess the trade-off if placement authority moves to partition generations.
Review the compatibility proposal before adding protected transfer commands or durable
invocation identity.
