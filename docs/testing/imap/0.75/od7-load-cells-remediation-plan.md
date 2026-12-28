# OD-7 load cells: remediation plan based on industry practice

Status: **planned**. Companion to `od7-wsl-stall-and-raft-lock-plan.md` (its AX42
journal, lines 336 onward, is the evidence base) and `od7-next-experiments.md`.
Append a result entry to the "Results log" at the end of this file after every
stage, including negative results and skips.

## 1. Problem statement

OD-7 is the 0.75 latency contract for the distributed IMap (`latency-budget.json`,
`status: provisional`, `closure: open`). For the `read` family:

```
member_p99 <= 1.0 * local_p99 + 2 * rtt_p99 + 300 us        (owner endpoint)
```

It must hold for the load points `inflight_1` (C1), `util_50` and `util_80`, at
netem RTT 200 / 500 / 1000 us, 3 members, RF=2, 128 B and 4 KiB.

Mandatory owner-read preflight on AX42 (clean `cc5b687ba`, journal step 5):

| RTT, us | Budget, us | C1 p99, us | util_50 p99, us | util_80 p99, us |
| ---: | ---: | ---: | ---: | ---: |
| 200 | 885.9 | 896.4 | 3 731.1 | 3 778.6 |
| 500 | 1 508.3 | **1 497.5** | 4 654.2 | 3 785.4 |
| 1 000 | 2 494.3 | 2 554.4 | 6 364.5 | 4 953.6 |

1 of 9 cells is within budget. C1 misses by 1-2.5 %. The load cells miss by
2.5-4x. This plan targets those load cells.

## 2. What the AX42 evidence established

1. **Nagle on HC/2 responses is the dominant tail mechanism.** At 1 780 GET/s,
   95.9 % of responses had their last bytes held in the server TCP until an ACK
   for earlier data arrived (median wait 1.48 ms). The ~40 ms outliers are Nagle
   combined with the client's delayed-ACK timer when no next request is in
   flight (block ends, drains, rare C1 cases). With `TCP_NODELAY` on the accepted
   HC/2 sockets, holds dropped to 0:
   - 1 780 GET/s: p99 3.70 -> 2.91 ms (-20 to -22 %, all 8 pairs), 30-50 ms band 24 -> 0;
   - matched-rate C8 2 400 GET/s: p99 1.33 -> 0.46-0.52 ms;
   - matched-rate C8 3 200 GET/s: -24 to -32 %; 3 800 GET/s with pinned reactors: -48 to -53 %;
   - C1: p99 equivalent (0.9036 vs 0.9033 ms), 30-50 ms band 22 -> 0.
   The only adverse result is closed-loop saturated C8 (+6 to +9 % p99), where
   throughput also rose and every >12 ms tail disappeared: a closed-loop
   artefact, not a regression at equal offered load.
2. **Serial dispatch per HC/2 connection creates queueing.**
   `serve_connection` (`crates/hydracache-server/src/hc2.rs:541`) reads one
   envelope, awaits `dispatch` (`hc2.rs:643`), sends the response, then reads
   the next. At 1 780 GET/s over three connections each connection carries
   ~600 GET/s with a 0.5-1.7 ms service time, so per-connection utilisation is
   30-100 % while the cluster is "at 50 %". In saturated C8 the extra time was
   spent waiting for predecessors' ReadIndex on the same connection
   (+325 us of +312 us attributable to queue length).
3. **ReadIndex is the per-request floor.** Median issue -> proof is ~340 us on
   the leader and ~690 us on followers at RTT 200 us. Each GET currently runs
   its own ReadIndex context and quorum round
   (`crates/hydracache-cluster-raft/src/read_index.rs:78`).
4. **F1 (cached Raft snapshot, commit `49ba8b1c8`) is correct but has no
   end-to-end effect.** Hit rate 99.975 % read-only; misses under writes come
   from `value_prefixes` updates (three per PUT), so splitting scalar fields from
   tables would not help. Keep it; claim no latency gain.
5. **Stand hygiene matters.** Stable C8 A/A on AX42 required one isolated
   physical core per Raft reactor. WSL is diagnostic only.
6. **Still open:** the historical `DeadlineExceeded` was never reproduced on
   AX42 (> 10 M GETs). A ~40 ms Nagle stall cannot reach `MAX_READ_WAIT = 500 ms`
   (`crates/hydracache-server/src/imap_owner_read.rs:26`) on its own.

## 3. How other systems solve the same problems

In short: HydraCache differs from common practice on three points. Other
systems enable `TCP_NODELAY` by default, process several requests on one
connection concurrently, and batch linearizable reads into a shared ReadIndex
round. The survey below is from general knowledge of these systems; it was not
re-checked against their current source code. Confirm any detail before citing
it as a normative reference.

### 3.1 `TCP_NODELAY`

In RPC systems this is effectively the standard: Nagle is disabled.

| System | How it is done |
| --- | --- |
| gRPC (C-core, grpc-go) | `TCP_NODELAY` on every socket by default |
| tonic (Rust) | `Server::builder().tcp_nodelay(true)`; the client `Endpoint` defaults to `true` |
| Go (etcd, Consul, CockroachDB) | the Go runtime enables NODELAY on every TCP connection itself |
| Redis | NODELAY on client sockets |
| Cassandra / ScyllaDB | native transport `tcp_nodelay` enabled by default |
| Hazelcast | `hazelcast.socket.no.delay=true` |
| Kafka, libpq (PostgreSQL) | enabled |

The reasoning is the same everywhere. The framework assembles a whole frame in a
buffer and flushes it with one write call. Nagle then only delays the last short
piece of a response, and combined with delayed ACK it produces exactly our
~40 ms tail.

HydraCache: the HC/2 server is started through
`serve_with_incoming_shutdown(TcpListenerStream)` in `serve_hc2_listener`
(`hc2.rs:1433`). In this mode tonic's `tcp_nodelay` setting is not applied, which
is how the option was lost. The cluster transport already enables it
(`NoDelayAcceptor`, `grid_host.rs:613`). The fix is to bring HC/2 in line (W1).

### 3.2 Several requests on one connection

| Approach | Where | What it gives |
| --- | --- | --- |
| Multiplexing: each request has its own id, responses in any order, concurrent processing | gRPC / HTTP/2 (each RPC is a separate stream), Cassandra/Scylla (stream id, up to 32k requests in flight), Hazelcast (correlation id) | a slow request does not hold back fast ones |
| Pipeline with strictly ordered responses | Redis, Memcached, Kafka (`max.in.flight`) | works when processing is cheap (Redis executes a command in microseconds) |
| One core per shard, no shared data | ScyllaDB, Redpanda (Seastar) | no locks and no cross-CPU wakeups |

HydraCache: one bidirectional gRPC stream with serial processing inside it
(`serve_connection`, `hc2.rs:541`). That is a Redis-style pipeline, but every
request costs 0.3-0.7 ms of ReadIndex. With such a service time a serial queue
inflates the tail sharply, and the HTTP/2 multiplexing underneath is unused. HC/2
already carries correlation ids, so moving to the Cassandra/Hazelcast model -
bounded in-flight processing with out-of-order responses - is an evolution, not
a protocol redesign (W2).

### 3.3 Linearizable reads through Raft

| System | Mechanism |
| --- | --- |
| etcd | ReadIndex with batching: `linearizableReadLoop` coalesces all pending reads into one ReadIndex request; they all wait for one quorum round |
| TiKV | ReadIndex batching plus lease read on the leader; follower read through ReadIndex |
| CockroachDB | leases: the leaseholder reads without a consensus round; follower reads only for stale reads at closed timestamps |
| Consul | `consistent` mode does a quorum round; the default mode is close to a lease |
| Hazelcast CP | policies `LINEARIZABLE` / `LEADER_LOCAL` / `ANY_LOCAL` |

Two conclusions matter for us:
- **ReadIndex batching**, as in etcd, is a proven technique and fully compatible
  with ADR-0024: every read is still quorum-confirmed, one round simply covers
  many reads. Today each HydraCache read is a separate context and a separate
  round (W3).
- **Lease reads** are the fastest, but rely on clock-bound assumptions. ADR-0024
  requires quorum-backed reads, so this path is closed without an owner decision.

### 3.4 How latency targets under load are stated

A target is usually stated as p99 at a given throughput. Load is issued on a
schedule without waiting for responses, and latency is counted from the
scheduled request time so that queueing is not hidden (YCSB, wrk2). Our fixture
measures exactly this way, which is correct.

An important consequence from queueing theory: a formula without a queueing term
cannot be met at 50 % load if the server has no parallelism. For the simplest
single queue (M/M/1) the p99 sojourn time is about 4.6 / (mu * (1 - rho)), where
mu is the service rate and rho is the utilisation. At rho = 0.5 this is about
9.2 mean service times.

Other systems therefore either:
- lower the utilisation of each serving channel through parallelism
  (multiplexing, shard per core), or
- put an explicit queueing allowance or absolute per-load-point ceilings into
  the target.

### 3.5 What this means for us

1. `TCP_NODELAY` on the HC/2 listener is the industry standard and was missed by
   accident (W1).
2. Concurrent processing of requests on one connection is what Cassandra,
   Hazelcast and gRPC itself do (W2).
3. ReadIndex batching after etcd, within ADR-0024 (W3).
4. The budget decision for the 50/80 % load points stays with the owner: keep the
   formula and meet it through parallelism, or add a queueing term to the
   contract (W4).

## 4. Invariants (do not change)

- `latency-budget.json` (SHA `15761f08...`), `MAX_READ_WAIT = 500 ms`, ADR-0024
  (`docs/adr/0024-imap-quorum-backed-read-barrier.md`): every read is backed by a
  quorum-confirmed ReadIndex bound to that request and consumed under the Raft
  apply lock. Lease reads are **out of scope** unless the owner amends ADR-0024.
- ±5 % paired gate with A/A controls; boolean gates; fail loud (`docs/RULES.md`).
- AX42 runs only on an explicit owner command. Do not touch the `hydracache-075`
  worktree. No push without request. Commit only after a green focused gate
  (targeted tests + `cargo check` / `cargo clippy -D warnings` on affected packages).
- Wire/durable changes go to `docs/COMPAT.md`; HC/2 protobuf is unchanged by this plan.

## 5. Work items

Order: W1 -> W2 -> (measure) -> W3 -> W4. W0 applies to every AX42 run.

### W0. AX42 stand protocol (applies to all stages)

- One isolated physical core per Raft reactor, masks verified by TID at start and
  end; SDK and generator on separate cores; netem only inside the private netns,
  host loopback `noqueue` checked after runs.
- Open-loop generator, latency from the scheduled issue time; report end-to-end
  p99 and p99 outside M1 windows; matched-rate A/B for causal claims; closed-loop
  saturated C8 is reported but never used as the acceptance comparison.
- Fresh clusters, ABBA/BAAB order, four A/A pairs before any A/B; red A/A stops
  the cell (descriptive numbers only).
- Record `getsockopt(TCP_NODELAY)` on every accepted HC/2 socket before and after
  each block.

### W1. `TCP_NODELAY` on the HC/2 listener (product change)

Design:
- In `serve_hc2_listener`, set `TCP_NODELAY` on every accepted socket before it
  is handed to tonic (wrap the incoming stream, or reuse the cluster transport's
  accept path). Failure to set the option fails the connection loudly.
- No configuration flag: industry default, same as the cluster transport.

Tests:
- Deterministic integration test: start the listener, connect, read
  `getsockopt(TCP_NODELAY)` on the server-side accepted socket = 1 (expose a test
  hook or inspect through the accept wrapper).
- Regression test with a small response after a previous unacknowledged write
  completes without a delayed-ACK wait (loopback, timing bound well below 40 ms,
  repeated N times).
- Existing HC/2 conformance (Rust/Java/Python) green.

AX42 qualification (owner command):
- Clean build of the candidate vs `cc5b687ba` / `49ba8b1c8` base.
- Mandatory owner-read preflight (all 9 cells) and the closed C1/C2/C4/C8 matrix
  under W0. Report every cell against the budget.
- Acceptance: no C1 regression > 5 % at either size; zero responses in the
  30-50 ms band in C2/C4/C8; matched-rate improvement replicated.

### W2. Concurrent dispatch on one HC/2 connection (product change)

Design:
- Keep one bidirectional stream; replace the serial `dispatch.await` loop with a
  bounded set of in-flight invocations per connection (e.g. `FuturesUnordered`
  plus a semaphore, default limit 16, configurable). Responses are already
  tagged with `correlation_id`, so they may complete out of order.
- Ordering rules that preserve today's per-connection semantics:
  - reads (GET, bulk GET) may overlap each other;
  - a mutation is a barrier: it waits for all earlier in-flight invocations on
    the connection and blocks later ones until its response is sent, so
    read-your-writes on one connection and the existing mutation-event /
    subscription ordering (`mutation_event`, post-apply publication) are kept;
  - session, subscription and handshake messages stay serial.
- Cancellation, member drain (`wait_for_member_drain`) and
  `StreamResourceGuard` accounting must cover every in-flight invocation;
  draining waits for or cancels them explicitly.
- SDKs: the Rust SDK already demultiplexes by correlation id
  (`crates/hydracache-client-hc2/src/client.rs`, `PendingInvocation` map).
  Verify Java and Python SDKs do the same; if any assumes in-order responses,
  fix it and add a conformance row before enabling W2 by default.
- Treat out-of-order completion as a protocol behaviour change: record it in
  `docs/COMPAT.md` and the HC/2 conformance manifest.

Tests:
- Unit/integration: a slow GET does not block a later fast GET on the same
  connection; a PUT followed by a GET on the same connection always observes the
  PUT; a GET issued after a PUT response is never reordered before it; mutation
  events keep their order; drain with in-flight reads ends cleanly; the
  in-flight limit is enforced (fail loud / backpressure, no unbounded queue).
- Deterministic simulation or property test: random interleavings of reads and
  mutations on one connection are linearizable per key.
- Cross-SDK conformance with out-of-order responses.

AX42 measurement (owner command): matched-rate A/B at util_50 and util_80
(RTT 200/500/1000), then the mandatory preflight. Report per-connection queue
depth and the ReadIndex share of the tail.

### W3. ReadIndex batching (product change, conditional)

Start only if, after W1+W2, ReadIndex (issue -> proof) is still a major share of
the load-cell tail.

Design (etcd style, within ADR-0024):
- A per-runtime read coordinator collects reads that arrive while a ReadIndex
  round is in flight; when the round completes it issues one new ReadIndex
  context for the whole waiting batch. Each read in the batch is released only
  when the batch's read index is applied, and each still consumes its proof
  under the Raft apply lock, so the request-bound guarantee holds: the proof is
  issued after the request arrived.
- Bound the batch by size and by `MAX_PENDING_READS` (`read_index.rs:17`);
  cancellation of one request must not cancel the batch.

Tests:
- A read that arrives after a write is acknowledged never observes state older
  than that write (linearizability check in the simulator with partitions and
  leader changes).
- A read joining a batch never gets a proof whose ReadIndex was issued before
  the read arrived.
- Leader change mid-batch fails every read of the batch loudly (`Unavailable`),
  no silent retry past `MAX_READ_WAIT`.
- Throughput test: N concurrent reads cause O(1) quorum rounds, not O(N).

### W4. Budget formula for load points (owner decision)

Not an implementation task. After W1-W3 numbers exist, the owner decides whether
`util_50` / `util_80` keep the queue-free formula (and must be met through
parallelism), or the provisional contract gains an explicit queueing term or
absolute per-load-point ceilings. `latency-budget.json` is not edited under this
plan; prepare the decision memo with the measured cells and the queueing model.

### W5. Residual open items (track, do not block W1-W2)

- Historical `DeadlineExceeded`: re-run the original refusal scenario on the W1
  candidate build; a refusal must be captured with its own trace to be explained.
- C2 leader A/A instability (+80-115 us ReadIndex on one follower): split
  ReadIndex into follower send, leader handling, quorum and proof delivery.
- C1 miss of 1-2.5 %: re-measure after W1 on the clean candidate; if still red,
  break down C1 with the existing stage probes.

## 6. Results log

Entry template:

```
### <Work item / stage> - <date> - <done | refuted | partial | skipped | awaiting owner>
- Base commit, binaries (SHA-256), run directory, protocol (SHA-256).
- What ran (clusters, blocks, GETs, correctness of every value).
- Key numbers (table), A/A and ±5 % outcome.
- Budget cells affected (before / after).
- Conclusion and decision for the next stage.
- Commits (hash, message), if any.
```

<!-- append stage entries below -->
