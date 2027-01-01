# ADR-0026: Confirm an Applied Anonymous PUT After an Unrelated Epoch Change

## Status

Accepted on 27 December 2026. [Owner decision](../testing/imap/0.75/od7-owner-decisions-20261227/README.md)

PLAN-020 stages A, B1, B2 and B3 passed their stage reviews.
[PLAN-020 and evidence](../plans/0.75/PLAN-020.md)

Amended by PLAN-027.5b2f1-A for delivery of the original certificate in a later Raft term.
Amended on 29 December 2026 by PLAN-027.2 for verified changes of the applied Raft configuration,
PLAN-027.5a for continued authority and epoch changes before a certificate takes effect, and
PLAN-027.5b1 for waiting for a synchronous backup within the original write deadline.
PLAN-027.5b3.3 extends initial authority observation to eligible forwarded PUTs after admission
at the exact call epoch.
Amended on 31 December 2026 by PLAN-027.5b3.3-C to permit one ingress reroute after a
terminal refusal before forwarded PUT execution.
[Decision on C](../testing/imap/0.75/od7-local-plan027/027.5b/b3/c/claude.md#решение-по-c-31122026)
[Final assessment of C](../testing/imap/0.75/od7-local-plan027/027.5b/b3/c/claude.md#оценка-задания-на-c-31122026)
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

Track continuity from the first trusted owner route accepted for execution until the final
decision. If a direct PUT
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

For a PUT that has stayed on the ordinary path, an exact certificate applied in the same epoch
and configuration gives a successful reply even across a leader or term change. This path can
reply directly from the applied certificate. A PUT that enters redelivery uses the live
registration and effect checks described below.

A PUT whose registration was unavailable from the start also keeps the ordinary reply when only
the configuration index changed and the exact certificate is applied in the same epoch. It
reports success without another Safe ReadIndex. This rule predates PLAN-027.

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
A Ready error fences the runtime and revokes
the registration, as do snapshot restore and removal of the owner from the voters.

PLAN-027.5b2f1-A allows the same live direct PUT to redeliver the identical Raft command once
in each strictly newer eligible term after a fresh installation. The registration, original
writer, exact pending image, full predecessor, original proposal configuration and absolute
deadline carry through every delivery. The term and authority generation of the last entry into
Raft advance even on an uncertain submission. The owner remains a voter and the eligible voter leader must have a
commit applied in its own term. Joint configurations and a known local leadership transfer
suspend redelivery.
A lost or refused ReadIndex leaves the term eligible for another bounded proof attempt
within the original deadline. The ReadIndex window starts at 50 ms in each term, doubles after
each timeout and is capped by the remaining time. Effect or authority change takes priority
while waiting for ReadIndex or storage exclusion, even when preparation is also ready. The limit
of one delivery per term applies at entry into Raft. Under the same Raft lock,
entry transfers the outgoing queue, preserving the order of messages already in it. The batch
can include messages from other calls. At most one detached dispatch task per PUT per term
owns that batch independently of the callers. The task sends each peer's messages in order,
with the transport timeout on each request (two seconds for HTTP). Scheduling between separate
batches is independent.

The original durable acknowledgements still attest to installation of the unchanged mutation.
Each redelivery gets its own Safe ReadIndex bound to the registration, certificate, predecessor,
attempt, authority generation, term, leader and applied configuration. At admission, the
configuration index is at or below the candidate index, the candidate index is at or below the
read index, and the read index is at or below the matching applied and commit indices.
Under storage exclusion and the apply lock, the owner rechecks the exact pending image, full
predecessor, route, scope, continuity and original deadline. A configuration-only change or an
error in the same term leaves the owner observing the original proposal. The read proof
establishes current authority. An older copy can still arrive. The command ID and the
conditional monotone prefix transition allow a single effect even if both copies reach the log.

An observed effect interrupts redelivery checks and waiting. From the start of redelivery
preparation, a PUT can return `Stored` only if its live registration observed the exact transition
from its predecessor to its certificate and it decides strictly before the original deadline.
This rule also covers a preparation that never submits a new entry. An epoch or configuration
change since the first delivery of that certificate also requires the existing confirmation path
with fresh backup probes and Safe ReadIndex. Registration loss ends this permission. An unrelated epoch advance before the effect
uses the existing replacement rules for a fresh image. Repeated sends of the same certificate
use its original decision, installation and replica acknowledgements.

An unsubmitted fresh image can be retained in the same epoch. An invalidated proposal requires
a new image at the current epoch. The owner waits for eligible authority and a commit in its
term, obtains a new Safe ReadIndex tied to that authority generation, proves exact predecessor
coverage at every original backup and verifies the local pending image. An epoch advance requires
installation and flush. A fresh replacement has the same pre-submission rights as the initial
image. The owner collects new durable acknowledgements from every original backup before proposing
within the original deadline. At unchanged epoch and configuration, the same ordinary reply rule
applies to the first proposal and to a replacement for calls that have not entered redelivery.
A changed epoch or configuration requires
confirmation of the exact effect through the live registration.

The owner decides strictly before its original deadline. For a forwarded PUT, the ingress
also decides strictly before its original deadline and verifies each reply against the fingerprint
of its own `OwnerCall`. The owner's `AppliedOutcome` carries the version and installation epoch of the
effective certificate. `OwnerReply` v1 carries the call fingerprint and client outcome.
Proof collection may repeat within the same owner deadline.
Each attempt collects its own backup evidence and barrier. For the accepted image the owner
renews confirmation evidence. An eligible PUT can continue after a proposal refusal attributable to
a verified authority change before submission, or after an unrelated epoch advance that Raft
observed before the old proposal could take effect. The owner obtains a fresh Safe ReadIndex for
the observed attempt. Every original backup proves coverage of the exact predecessor at the
current epoch. The owner verifies the original pending image, unchanged roles and scope, and the
applied and committed indices under the apply lock. An epoch advance allows replacing the pending
image by changing its epoch alone. A configuration-only change retains the image and requires
proof that submission was never possible. In either case the owner collects a complete new set of
durable acknowledgements before proposing. At the same epoch a possibly submitted proposal
remains under observation and may use the redelivery rule in a newer term.
For an eligible PUT with a fresh installed image, an Apply call failure on the current cut can
start a wait for that backup. After each failed call the owner must obtain a fresh exact
`ReplicaPrefix(F,R₀)` from that backup for the current placement epoch F and predecessor R₀.
The owner may send the same Apply only while the installed image is exact, the live watch and
fence authorize the retry, the phase is before proposal, and the original deadline permits it.
An unreadable or mismatched response ends the attempt. A failed coverage call during continuation
or pinned assignment readiness can wait for the same backup under the same proof and cut. The
owner pauses 5 ms before each Apply recovery probe and between coverage attempts, within the
original deadline. Apply recovery after a verified cut change requires a new set of acknowledgements.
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
For calls that have not entered redelivery, catch-up on an unchanged cut keeps the ordinary
reply once the exact certificate is applied in the same epoch. Under PLAN-022 a same-bytes PUT
can adopt a pending image from a timed-out PUT. If the certificate takes effect after the
successor starts and before its reply, that single transition can linearize the successor
even when the preceding call's delayed packet supplies the certificate. The preceding call
has an unknown outcome. If the certificate already took effect before the successor starts,
the successor needs a new version. The M3 trace validator accepts a later watch
revocation only when the recorded effect precedes it.

PLAN-027.5b3.1 applies installed continuation, backup catch-up, election-safe
confirmation and redelivery to a verified `OwnerCall` v1 for a live unconditional anonymous
point PUT without TTL. The original owner must register a fresh installation and complete
its flush. The owner checks the original source node, generation and admission epoch,
authorization, scope, partition, and ordered replica roles against the applied snapshot.
These checks apply under the relevant Raft fences, including before the first installation,
before submission and during every final confirmation attempt after an epoch or configuration
change. The source check also covers members outside the partition placement.

PLAN-027.5b3.3-B allows a verified forwarded PUT with required synchronous backups to wait for
the exact epoch of its original `OwnerCall` under the original owner deadline. The owner checks
the authorization and envelope before waiting and requires a fully applied view at the call
epoch. A cut beyond the original call epoch can produce a terminal pre-execution refusal under
PLAN-027.5b3.3-C. Owner admission
is held during the wait and through execution. The wait holds no partition writer, storage lock,
Raft lock, ReadIndex slot or earlier watch. Drain or expiry ends the wait. There are up to six
pauses of 5, 10, 20, 20, 20 and 20 ms. The owner must obtain the matching snapshot at or
before the 95 ms cap and strictly before the original deadline, including time spent acquiring
the snapshot after a pause.

PLAN-027.5b3.3-A allows the same eligible forwarded PUT to renew its initial Safe ReadIndex
through continuously observed unrelated changes before the first write-fence callback. It uses
one registration bound to the exact admitted view, the original source admission, owner,
ordered backup identities, scope and predecessor. The owner reauthorizes the route under the
applied Raft fence and checks readiness against the current proof. The internal execution epoch
may advance under this proof. A forwarded PUT can issue up to eight initial ReadIndex contexts
and make up to two additional readiness probes per backup slot across the entire initial phase.
The ordinary path without a watch is available to calls admitted without waiting for the
epoch. A call that waited requires a registration at the call epoch. The first callback ends
initial renewal, including when it starts PLAN-022 predecessor handling. After finishing the
predecessor, the forwarded successor must revalidate the route at its accepted execution epoch.
Rearming the successor remains a direct PUT permission.

The ingress sends the first `OwnerCall` with the original routing epoch. The dedicated pooled
client uses HTTP/1.1 over the direct TLS cluster channel with
cluster authorization. Redirects, proxies and application retries are disabled and only HTTP
200 carries an acknowledgement. These controls give at most one owner handler entry per call
on the trusted cluster channel. The ingress reports an unknown outcome after loss of the reply.
Anonymous calls have no durable identity for arbitrary duplicate deliveries. Missing evidence
after installation means `outcome_unknown`.

PLAN-027.5b3.3-C permits one ingress reroute of a live anonymous unconditional point PUT
without TTL. The receiving member must verify the call and its source under a fully applied
epoch F greater than the call epoch E. It terminates the handler before handing off to PUT
execution, including initial proof, predecessor handling, installation, replication and proposal.
The same boundary applies if B skips E. Ordinary refusals, cancellation, timeout and missing
or ambiguous acknowledgements confer no reroute permission.

The ingress consumes this permission once after checking the exact ACK and fingerprint of the
live exchange. It can obtain a fully applied route at G ≥ F, recheck authorization, source
admission, scope and placement, and execute locally if it now owns the partition. Otherwise it
makes a second `OwnerCall` with the refreshed epoch and target. The original request, source,
partition, serialized expiry and ingress deadline are preserved. Each transport call has one
owner hop, and each `Stored` must belong to its own timely, verified exchange.

The terminal refusal establishes zero execution. It permits the refreshed route to select a
different owner, with continuity beginning when the executing route is accepted. No evidence
from the refused call authorizes execution or confirmation on the refreshed route. The existing
initial proof, installation, predecessor, confirmation and redelivery requirements apply on
the executing route. An installed image still requires uninterrupted placement for confirmation.
The second refusal is terminal. The owner-only path has no reroute permission.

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
and placement transition checks, and cleanup. For an eligible forwarded PUT the installed
path also checks the registration locally after installation and before each required backup.
The ordinary forwarded PUT uses one `OwnerCall`. A qualifying refusal can add up to 95 ms
of ingress waiting within the original deadline and at most one more `OwnerCall`. This guarantee
depends on authenticated direct communication between trusted members, replies bound to the
exchange, and at-most-once handler entry per transport call.
Each confirmation attempt can add one probe per
synchronous backup and one Safe ReadIndex. Each continuation attempt can add the same quorum
round and predecessor probes, a full durable replica round, and one owner install and flush when
the epoch advances. A lagging backup may add predecessor probes and Apply attempts for its slot.
The owner can wait for a stable voting configuration within the original deadline. That wait
and retries within the write path can hold the partition writer and delay moves or other
operations. A forwarded PUT waits for epoch application before acquiring the writer. Explicit
non-TLS server profiles retain cleartext HTTP/1.1 with the same one-call client policy.
Distributed HC/2 requires configured TLS and cluster authorization. Lost continuity or
incomplete evidence at the deadline leaves the outcome unknown. Two durable copies alone do not
prove an accepted certificate.

The trace records continuation and confirmation attempts and the point of decision. Complete
cluster history is a separate acceptance requirement. Clean M3 requires zero unknown PUT outcomes
for one writer and for two writers, with each writer issuing operations through drain completion.

## Revisit When

Revisit after independent clean M3 series and the required fault histories. Measure the extra
probes, quorum rounds and writer hold time, including time spent waiting for a stable configuration.
Reassess the trade-off if placement authority moves to partition generations.
Review the compatibility proposal before adding protected transfer commands or durable
invocation identity.
