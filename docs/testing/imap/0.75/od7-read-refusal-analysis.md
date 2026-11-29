# OD-7 read refusal analysis: brief for an investigating agent

Status: open investigation. No hypothesis below is confirmed. Written on 2026-11-29 from the
first Linux smoke runs of the OD-7 runner.

## 1. Goal

Find out why distributed HC/2 reads through the partition owner:

1. take about 2.7 ms p99 with one request in flight on one host, against an OD-7 read budget
   of about 1.0 ms;
2. saturate at about 850-900 operations per second, already at concurrency 2;
3. get refused with `DeadlineExceeded` (the server's 500 ms read wait) at concurrency 4 or
   at a paced rate of 50-80% of that saturation, after which the HC/2 stream fails with
   `Unavailable: gRPC HC/2 receive failed`.

Deliver a root cause backed by measurements, and a fix proposal that respects the
constraints in section 7. Implement the fix only if it is small and clearly within those
constraints. Otherwise stop at the evidence and the proposal.

## 2. Where to work

- Worktree: `C:\Workspace\prj\jq\cashe\hydracache-075-od7`, branch
  `docs/0.75-od7-latency-budget`, which is based on `feat/0.75-distributed-imap-foundation`.
- Do **not** touch `C:\Workspace\prj\jq\cashe\hydracache-075`. Another session is working
  there.
- Do **not** run anything on the AX42 host. The release owner starts AX42 runs separately,
  because another process is running there.
- Run Linux experiments in local WSL: `wsl.exe -d Ubuntu`. Rust 1.94 is installed there as
  `cargo +1.94.0`, which matches AX42. A clone already exists at `~/od7-smoke`; sync it from
  the worktree's branch. `sudo` needs a password in WSL, so `tc netem` cannot be used there.
  Run unemulated only.
- The daemon process tests do not work on Windows: members time out waiting for a Raft
  leader. Use WSL for every real-daemon run.

Read first: `CLAUDE.md`, `docs/RULES.md`, `docs/GATES.md`,
`docs/adr/0024-imap-quorum-backed-read-barrier.md`,
`docs/testing/imap/0.75/od7-latency-budget.md`, and the W10c/W10e sections of
`docs/plans/V0_75_EXTENDED_IMAP_SURFACE_PLAN.md`.

## 3. Evidence so far

All runs below are on WSL Ubuntu, 8 vCPU, 15 GiB RAM, ext4 at `~/od7-smoke`, Rust 1.94,
release build, three member daemons on loopback, RF=2, TLS, durable storage, no netem, and
200 samples per cell. These are smoke numbers, not qualification.

| Source commit | Observation |
| --- | --- |
| `0f015dffc` | With 32 closed-loop workers in the saturation phase, reads failed with `DeadlineExceeded` (`peer rejected HC/2 operation`), then `Unavailable: gRPC HC/2 receive failed`. |
| `2bf842056` | Saturation search: read/owner/128 B reached 533 ops/s at concurrency 1; concurrency 2 was refused. The `util_50` paced load (~266 ops/s) was also refused. |
| `905cac26e` | read/owner/128 B: saturation 842 ops/s at concurrency 2. p99: `inflight_1` 3.00 ms, `util_50` 5.38 ms, `util_80` 6.57 ms. read/owner/4096 B `util_50` was refused. |
| `de43f16f1` | Idle cluster-transport RTT p50 149 us, p99 349 us. read/owner/128 B: saturation 895 ops/s at concurrency 2. p99: `inflight_1` 2.76 ms, `util_50` 4.47 ms. `util_80` was refused with `DeadlineExceeded`. |

The OD-7 read budget for the owner endpoint is `1 * local_p99 + 2 * rtt_p99 + 0 * fsync + 300 us`,
which is about 3 + 698 + 300 = ~1.0 ms here. The measured 2.76 ms is about 2.7 times that.

The refusal is not caused by the client: the HC/2 client's default request timeout is 5 s
(`crates/hydracache-client-hc2/src/types.rs`, `ClientConfig::new`). The 500 ms limit is
server side.

Outputs of the last run, inside WSL: `~/od7-smoke/target/od7-smoke/failure.json`,
`unemulated/run.json`, `unemulated/cargo.log`, and `unemulated/cluster/member-*.log`.

## 4. Read path, as far as it has been read

Line numbers are at `de43f16f1`.

- `crates/hydracache-server/src/imap_owner_read.rs`
  - `MAX_READ_WAIT = 500 ms` (line 24), applied in `read()` (line 121) and at line 173.
  - `request_read_index()` (line 265) runs these steps under `timeout_at(deadline)`:
    1. `raft.begin_read_index()`;
    2. it sends the returned outbound messages itself, through
       `send_raft_messages_with_diagnostics`;
    3. it awaits `pending.complete()`.
  - When the timeout fires, the request fails with `deadline_exceeded()`, error code
    `DeadlineExceeded`.
- `crates/hydracache-cluster-raft/src/read_index.rs`
  - `begin_read_index()` (line 70):
    1. takes the **global Raft mutex** (`self.raft.lock()`);
    2. checks `MAX_PENDING_READS = 256` (line 16);
    3. calls `raw_node.read_index(ctx)` with a fresh random context;
    4. calls `state.drain_ready()` while still holding the mutex.
  - `record_read_states()` (line 282), `finish_read_indexes()` (line 295) and
    `cancel_read_index()` (line 326) complete or cancel pending reads.
- `crates/hydracache-cluster-raft/src/lib.rs`
  - `drain_ready()` (line 2477) calls `apply_ready()` (line 2486). For every Ready it can call
    `store.append`, `store.save_hard_state` and `store.set_commit`. It also applies committed
    entries and collects messages.
  - The networked member uses `SledRaftLogStore`, whose `must_sync()` is `true`
    (`log_store.rs`). Check whether `append`, `save_hard_state` or `set_commit` flush to disk
    (`log_store.rs` lines ~900-970) and which of them run for a heartbeat-only Ready.
- `crates/hydracache-server/src/grid_host.rs`
  - `send_raft_messages_with_diagnostics` (line 1097) and `send_http` (line 1919) send each
    message as an HTTP request to the peer's `/cluster/raft/*` route.
  - The outbound path takes a per-peer reservation (`feedback.try_reserve(peer_id)`, around
    line 2114). Find out exactly what happens to a second message for the same peer while a
    reservation is held: is it queued, dropped, merged, or sent in parallel?

Consequence to verify: every GET issues its own ReadIndex, so it sends its own heartbeat
traffic to each peer. Reads are not batched.

## 5. Hypotheses, ranked

| ID | Hypothesis | Expected signature |
| --- | --- | --- |
| H1 | A heartbeat carrying a ReadIndex context is dropped, merged or delayed by the per-peer outbound reservation when two reads overlap. raft-rs confirms a ReadIndex only after a quorum answers a heartbeat with that context, or when a later context is acknowledged. With no later read, the request waits until the 500 ms deadline. | A refused read's context is never sent to one peer, or its response never arrives. Refusals start at concurrency 2 and are bursty, not proportional to load. |
| H2 | Reads serialize on the global Raft mutex. `drain_ready()` runs inline on the request path and may flush the Sled log, and follower message handling contends for the same lock. | Most read time is spent waiting for the Raft mutex or inside `drain_ready`, with a non-zero flush count per read. Latency at concurrency 1 is dominated by that wait or flush. |
| H3 | The partition owner is often not the Raft leader. The ReadIndex is then forwarded to the leader and back, and forwarded entries expire after 1 s. | Read latency and refusals differ between owner==leader and owner!=leader partitions. |
| H4 | Secondary: after a `DeadlineExceeded`, the server closes the HC/2 stream, or the client treats the error as a stream failure. | `receive failed` errors start right after the first refusal on the same connection. This is a robustness defect separate from latency. |

The hypotheses can combine. Do not stop at the first confirmed one: measure how much of the
2.76 ms each stage explains.

## 6. Analysis plan

### Step 1: minimal reproduction

Add an env-gated diagnostic scenario to `crates/hydracache-server/tests/hc2_daemon_process.rs`,
next to `od7_member_latency_run` (line 537), that reuses its cluster setup and
`od7_owned_keys` (line 587). It should run only owner-endpoint GETs at closed-loop
concurrency 1, 2, 4 and 8, for N requests each.

For every request it records:

- the latency;
- the result or error code;
- whether the owner was the Raft leader at that moment. Get this from the management
  consensus progress or overview endpoints that the fixture already uses.

It writes the records to a JSON file in the run directory. Run it in WSL with
`HYDRACACHE_RUN_DAEMON_PROCESS_E2E=1` and `cargo +1.94.0 test --release -p hydracache-server
--test hc2_daemon_process -- --exact <scenario> --nocapture`.

### Step 2: stage timing on the server

Instrument the read path with bounded-cardinality timing, labelled only by fixed stage
names:

1. wait for the Raft mutex in `begin_read_index`;
2. time inside `drain_ready`, with the number of store flushes performed;
3. time to send the outbound messages, with the per-peer counts of messages sent and
   messages dropped, merged or deferred by the reservation;
4. time from `read_index(ctx)` until the context's ReadState arrives;
5. wait until the applied index reaches the read index;
6. wait for the value lane and the apply lock;
7. the lookup itself.

Also count ReadIndex requests cancelled at the deadline, and record for each one whether
its heartbeat was sent to each peer and acknowledged.

Prefer extending the existing IMap metrics (`crates/hydracache-server/src/imap_ops.rs`
already exports `hydracache_imap_replica_ack_seconds` with fixed buckets) over ad-hoc logs.
Then the same instrumentation can later provide OD-7's `raft_wait_p99_us` for writes.

Any new metric is a product change. Register its descriptor, keep cardinality fixed, and
follow `docs/OBSERVABILITY_CONTRACT.md`. If you only need temporary logging, keep it behind
a test-only feature or env flag, and remove it before you finish.

### Step 3: decide

From the stage timings:

- **H1** is confirmed if refused reads have a context that was not delivered to, or not
  acknowledged by, a quorum.
- **H2** is confirmed if mutex wait or flush time dominates.
- **H3** is confirmed if latency depends on whether the owner is the leader.
- For **H4**, check whether the server ends the HC/2 stream after a backend
  `DeadlineExceeded`. Look in `crates/hydracache-server/src/hc2.rs` and
  `crates/hydracache-client-hc2/src/client.rs` around `validate_response`.

### Step 4: fix proposal

The only admitted directions are these:

- batch every ReadIndex that is waiting into one `read_index` call and one heartbeat round per
  Ready cycle, as raft-rs is designed to be used, instead of one per GET;
- do not flush the Raft log for a Ready that has no entries and no hard-state change, if the
  code currently does;
- make the outbound path never drop or silently merge a heartbeat that carries a ReadIndex
  context;
- move `drain_ready` off the request path into the existing drive loop, if correctness is
  kept.

Each fix needs:

- a deterministic unit or integration test that fails before the fix;
- the linearizability evidence that W10c and W10e already use for reads;
- a before/after run of the step 1 scenario and of `cargo xtask imap-od7-run` (unemulated,
  WSL).

## 7. Constraints

- ADR-0024 selects quorum-backed reads. **Lease-based or local reads are out of scope** and
  need a new ADR. Do not propose them as the fix.
- OD-7 coefficients are accepted and preregistered. **Do not change
  `docs/testing/imap/0.75/latency-budget.json`** or weaken its validator to make a run pass.
- Do not raise `MAX_READ_WAIT` or `MAX_PENDING_READS` as a fix. You may change them
  temporarily in an experiment to learn something; report that you did.
- Fail loud. Never retry inside the measurement, and never hide refusals.
- `docs/RULES.md` applies: boolean gates, no numeric self-scores, every new code path covered
  by tests, metric cardinality bounded.
- Verification cadence from `CLAUDE.md`:
  - after each step, run the focused tests plus
    `cargo check -p <package> --all-targets --locked` and
    `cargo clippy -p <package> --all-targets --all-features --locked -- -D warnings` for each
    changed package;
  - commit only when those pass.
- Formatting:
  - `cargo fmt` rewrites unrelated, already unformatted files in `hydracache-server` and
    `xtask`. Format only the files you change, for example `rustfmt --edition 2021 <file>`,
    and revert unrelated formatting.
  - `docs/plans/V0_75_EXTENDED_IMAP_SURFACE_PLAN.md` has mixed CRLF/LF endings in git. Edit it
    byte-for-byte, or the diff will cover the whole file.
- Commits:
  - author as configured in the worktree (`Java Quasar`);
  - end each message with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`;
  - do not push, merge or open a PR unless the user asks.

## 8. Deliverables

1. A findings section appended to this file, covering:
   - which hypotheses were confirmed and which rejected, with numbers;
   - a per-stage breakdown of read p99 at concurrency 1 and 2;
   - the root cause of the refusals;
   - the root cause of the stream failure (H4).
2. The diagnostic scenario and the instrumentation, committed, with tests. Temporary logging
   removed.
3. A fix proposal with the expected effect on the OD-7 read cells. If implemented, the fix
   with its tests and before/after numbers.
4. A short note for the release owner. It says whether the read path can plausibly meet the
   accepted OD-7 read budget on a single host and what that requires. It names anything that
   needs an owner decision, for example a new ADR.

## 9. Findings

### Uninstrumented reproduction

The owner-read probe ran on local WSL Ubuntu with Rust 1.94, three release-mode members on
loopback, RF=2, mTLS and persistent ext4. Each cell issued 400 GETs and saved the outcome
of every request. It used a fresh HC/2 connection to each endpoint for each cell and one
shared stream per endpoint. All three members agreed on the leader, term and epoch at
both cell boundaries. Members retained their roles throughout each comparison.

| Owner selection | Value bytes | Success p99 at 1 | Success p99 at 2 | Refusals at 4 | Refusals at 8 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Rotate over the three owners | 128 | 3.108 ms | 6.008 ms | 10/400 | 11/400 |
| Rotate over the three owners | 4096 | 11.575 ms | 10.307 ms | 9/400 | 4/400 |
| One owner that is the leader | 128 | 1.751 ms | 2.919 ms | 0/400 | 0/400 |
| One owner that is a follower | 128 | 3.060 ms | 5.825 ms | 0/400 | 0/400 |

All 34 refusals in the rotating cells came from follower owners and were peer
`DeadlineExceeded` responses without a local SDK deadline. The shortest took
501.387 ms end to end. At 128 B the rotating probe delivered 528 and 672 confirmed
GET/s at concurrency 1 and 2. Under the same rotating run the leader owner's
128 B p99 was 2.639 ms at concurrency 1 and the follower owners' p99 was 3.242 ms.
Each pinned role also ran the 4096 B cells with zero refusals. The role comparison
confirms the forwarded path has an additional cost. Refusals require further
attribution because the single-follower run completed even at concurrency 8.
In this reproduction the same streams continued after the refusals and there were
zero gRPC receive failures.

The evidence is in `~/od7-smoke/target/od7-read-refusal-step1` in WSL. The
SHA-256 of `rotating/reads.json` is
`0c253dd607e751adc7f8967d7fb42535e3e21fe08f9f5c3763776882dd939db3`.
The focused role test, the three real-daemon scopes, all-target Cargo check and
all-target/all-feature Clippy passed on Rust 1.94.

### Stage timings and refusal trace

The instrumented reproduction used the same three scopes, again with 400 GETs per cell
and no retries. The table includes successful 128 B GETs from the rotating scope. Role
comes from the Raft runtime at issue time. Values are per-stage p99 in microseconds.
Component percentiles describe different requests and cannot be added. The client row
includes the HC/2 round trip and time waiting behind another invocation on its stream.

| Stage | C1 leader (134) | C1 follower (266) | C2 leader (134) | C2 follower (266) |
| --- | ---: | ---: | ---: | ---: |
| Owner read total | 2143.9 | 4146.7 | 2304.6 | 4913.3 |
| Routing and initial authority checks | 15.7 | 19.0 | 66.0 | 27.3 |
| ReadIndex wait, including local setup and proof | 2050.3 | 4068.7 | 2227.6 | 4848.8 |
| Initial Raft mutex wait | 0.14 | 0.12 | 0.15 | 0.13 |
| Initial Ready drain, including store flush | 31.1 | 35.2 | 23.1 | 37.7 |
| Initial store flush | 1.12 | 1.22 | 1.04 | 1.05 |
| Issue to ReadState | 1972.4 | 3991.8 | 2163.2 | 4758.9 |
| ReadState to applied watermark | 57.6 | 33.7 | 38.6 | 62.2 |
| Inbound context message mutex wait¹ | 63.9 | 0.20 | 75.6 | 0.21 |
| Inbound context message Ready drain¹ | 89.8 | 37.7 | 43.8 | 58.0 |
| Value lane wait | 2.22 | 1.31 | 2.15 | 2.09 |
| Apply lock wait at lookup | 0.24 | 0.15 | 0.19 | 0.12 |
| Prefix verification | 53.8 | 51.7 | 75.5 | 57.2 |
| Value lookup | 26.0 | 22.4 | 35.4 | 11.5 |

¹ Sampled per inbound message carrying the same 16-byte ReadIndex context at any
node. Context advancement can complete earlier reads, so this is a message-level
percentile and covers the exact matches in each role group. Client p99 across both
roles was 3929.3 µs at C1 and 6596.5 µs at C2.

**H2 is rejected as the dominant cause in this run.** Each of the 800 initial
Ready drains recorded one Sled flush. The store rewrites the applied watermark and
can call `Db::flush()` even on a Ready carrying no new entries. The call p99 was
1.22 µs or less across these four groups. The trace measures Sled API time, with no
syscall classification. Removing an unchanged-watermark write could improve hot-path
efficiency after a durability review. The measured magnitude does not explain the
millisecond gap or justify changing persistence as the refusal fix.

**H3 is confirmed.** A leader owner needs a heartbeat quorum. A follower owner also
sends `MsgReadIndex` to the leader and waits for the leader's `MsgReadIndexResp`.
The extra hops traverse the production cluster HTTP transport. Owner-side time is
concentrated between issuing the context and receiving ReadState. At 128 B and C1
this interval had p99 1.299 ms with the leader pinned and 3.003 ms with a follower
pinned. Forwarded context retention is one second, longer than the owner wait.
The refused replies were cancelled within milliseconds of issue, before either
limit could expire. A single HC/2 stream handles invocations in order, so a stalled read also
inflates the latency of requests queued behind it. The rotating probe measured up to
617.9 confirmed GET/s at C2 with tracing. That rate and the earlier 850–900 GET/s
smoke results depend on role mix, per-stream scheduling and host jitter.

**H1's per-peer reservation mechanism is rejected.** The reservation covers
snapshot feedback. All 42 timed-out contexts in the instrumented runs had both
context-bearing heartbeats delivered, both heartbeat replies admitted at the leader,
and a leader-side `MsgReadIndexResp` send that was cancelled before the owner stepped
it. The 42 split into 32 owner-read deadlines (30 rotating and 2 pinned follower) and
10 timeouts at the longer background deadline. For example, rotating context
`627750aa49e3a90199fd5b9867044df7` waited 501.742 ms. The leader began sending the
reply and cancelled that send 0.593 ms later, 498.896 ms before the caller expired.
There was no owner-side ReadState for the context. Its original `MsgReadIndex` HTTP
request completed successfully, which acknowledges request processing rather than
receipt of the quorum proof.

The ownership bug is in the outbound lifetime. The caller races `pending.complete()`
against its HTTP fanout and drops the fanout when its own proof is ready. A receiving
Raft HTTP handler also awaits the fanout generated by its inbound message before
acknowledging the parent HTTP request. Raft may release several contexts when it
advances a heartbeat acknowledgement. Reply delivery inherits the lifetime of the
HTTP chain that stepped the acknowledgement and can be aborted when that chain is
cancelled. The leader has already retired the context, so the follower waits for its
existing deadline with no reply to consume. The two pinned-follower refusals show
that even a single client stream can overlap other ReadIndex traffic.

The clean-source `cargo +1.94.0 xtask imap-od7-run` control at `01caf761c`
also stopped with peer `DeadlineExceeded` for the 128 B owner GET at `util_80`.
With 200 samples per cell, its saturation probe selected C1 at 521.470 GET/s and
the refusal was at about 417 GET/s offered. Completed `inflight_1` and `util_50`
p99s were 5.291 ms and 5.593 ms. Idle RTT p99 was 153.256 µs. The 3 µs local
input was a diagnostic placeholder. This WSL run has no release qualification
standing.

The raw instrumented evidence is in
`~/od7-smoke/target/od7-read-refusal-step2`. SHA-256 for `rotating/reads.json` is
`2fa02d0ce09b40720275b77e5ed8513308ad4a47c3b0d9d705c2b5b828784c91` and for
`xtask-before/failure.json` is
`39594bdc71753a9448feab9d5019b0f97923966d7760b8992c71dd585ee923d2`.
Instrumentation is compiled with `od7-read-trace` and activated only by the explicit
fixture environment. It writes bounded, per-daemon artifacts with fixed stage names
and no keys, values or tenant data.

Reproduce a traced rotating run from the local WSL clone. Use a fresh absolute
directory each time. Set `HYDRACACHE_OD7_REFUSAL_OWNER` to `leader` or `follower`
to pin the endpoint.

```sh
HYDRACACHE_RUN_DAEMON_PROCESS_E2E=1 HYDRACACHE_OD7_READ_TRACE=1 \
  HYDRACACHE_OD7_REFUSAL_OWNER=rotating \
  HYDRACACHE_OD7_REFUSAL_DIR="$PWD/target/od7-owner-trace-replay" \
  cargo +1.94.0 test --release -p hydracache-server --features od7-read-trace \
    --locked --test hc2_daemon_process -- --exact od7_owner_read_refusal --nocapture
```

In the same rotating 128 B captures, send start to peer step completion had these
p99s in microseconds. The measurements include transport, scheduling and the step
itself. They use matched context, message type, source and destination.

| Message | C1 leader owner | C1 follower owner | C2 leader owner | C2 follower owner |
| --- | ---: | ---: | ---: | ---: |
| Heartbeat | 1173 | 1686 | 1509 | 1697 |
| Heartbeat response | 1340 | 1237 | 1521 | 1732 |
| Forwarded ReadIndex | — | 1222 | — | 1359 |
| Returned ReadIndex response | — | 1246 | — | 1821 |

### Causal intervention

A local WSL patch kept each inbound Raft handler's outbound batch alive if it contained
`MsgReadIndexResp`. An independently owned task sends the batch. The handler still waits
for its result while the original HTTP request is alive. The probe has 64 batch permits
per process and reports exhausted capacity as an error. It does not change ReadIndex
admission, deadlines, proof validation, ownership checks, or value access.

| Rotating scope | Owner GETs | Owner refusals | Cancelled ReadIndex replies | Owner success p99, 128 B C1 | Owner success p99, 128 B C4 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Traced control | 3200 | 30 | 38 | 3.929 ms | 504.869 ms |
| Reply lifetime probe 1 | 3200 | 0 | 0 | 2.960 ms | 38.973 ms |
| Reply lifetime probe 2 | 3200 | 0 | 0 | 2.877 ms | 43.384 ms |

The control's cancelled-reply count includes eight background ReadIndex timeouts.
In the two probe runs all 5078 sends of `MsgReadIndexResp` finished and were stepped
by the destination. Neither run recorded a deadline or a terminal server stream error.
The 128 B cells reached 848.6–855.8 GET/s at C8 without refusals. Surviving reply
delivery removes the half-second stalls in this reproduction. It leaves both the
forwarded quorum round trip and a residual tail under concurrency.

Artifacts are in `~/od7-smoke/target/od7-read-refusal-step3`. The patch SHA-256 is
`f2418d7e20d9766bc6cf37c8b6040484182a3cff9ac6bff6127d4e7e7e5226e6`. The wrapper
correctly rejected the deliberately dirty probe tree as a source for OD-7 receipts.
Only the official measurement worker can be used directly for this local
intervention.

The worker replayed the same seed and 200 samples per cell without stage tracing.
All 12 read cells completed. The 128 B owner saturation estimate rose from the
control's 521.470 GET/s at C1 to 802.859 GET/s at C2. At `util_80` the worker
completed 200 reads at 642.287 GET/s offered. That cell's p99 was still 69.446 ms.

| Owner value bytes | In-flight 1 p99 | util_50 p99 | util_80 p99 |
| --- | ---: | ---: | ---: |
| 128 | 4.325 ms | 5.793 ms | 69.446 ms |
| 4096 | 3.302 ms | 42.071 ms | 41.722 ms |

Idle RTT p99 was 327.435 µs, which gives a diagnostic owner budget of about
0.958 ms with the same 3 µs input used in the clean-source control. The worker
saved 36 completed cells across reads, writes and conditional operations.
It then stopped at `bulk_group/owner/128 B/inflight_1` with a peer
`Unavailable: peer rejected HC/2 operation`. That error is a peer response
rather than the gRPC receive failure in the original brief.
The SHA-256 of `worker-b/run.json` is
`387d3d295fcebbac4499b10cb4f393396174472a16024f5dec10b1bfc3b5b3ab`.

### Proposed production change

Give the daemon's Raft transport ownership of the context-bearing outbound
batches produced by accepted steps. Use a bounded dispatcher with capacity
reserved before stepping an inbound message that may emit replies. Keep
per-peer message order required by the step and report saturation or transport
failure explicitly. Acknowledge the accepted inbound read-control step once its
outbound work is queued. This breaks recursive waits on HTTP responses.
Cancelling the handler must never abort an accepted batch. Preserve the
existing snapshot acknowledgement semantics and integrate the dispatcher with
daemon drain and shutdown. The 64-permit probe takes capacity after stepping
and exists to test causality. Production admission needs to cover a batch before
Raft can retire any of its queued contexts.

Keep one independently validated proof per invocation. Its request context,
Raft term, owner generation, topology epoch, deadline, applied index and value
prefix still fence lookup. A late reply must not revive an expired context.
Add a deterministic regression that holds an earlier follower context's reply
at the transport, completes the overlapping read whose HTTP chain is carrying
it, cancels that chain, then releases the held reply. The earlier read should
complete with the certified value while the owner still holds authority.
Add capacity and shutdown cases and repeat W10c's uncertified-prefix and W10e's
old-owner fencing and certified-retry checks on local WSL before accepting the
change. Repeat the role probe and the full OD-7 runner from a clean SHA.

This change targets refusals and the resulting queuing tail. Once delivery is
reliable, measure how much duplicate heartbeat fanout can be removed by
batching contexts already admitted at the same Raft Ready cycle. Bind each
request to a quorum round started after its admission and retain its own
deadline and proof checks. Batching should help offered-load cells share
quorum work. It offers little at C1. Bring down C1 by profiling the fixed cost
of the four context-bearing HTTP sends on the follower path, including TLS
connection reuse and dispatch scheduling.

### HC/2 stream failure

**H4 is rejected as a service-side consequence of a read deadline.** Across the
traced and untraced controls, all 66 peer `DeadlineExceeded` responses were
followed by a successful GET on the same stream. No call returned the SDK's gRPC
receive error in either control. The traced daemons recorded zero terminal stream
errors. The HC/2 service encodes a backend refusal in an invocation response.
The SDK surfaces that response as a peer error and continues receiving frames
on the connection.

The original 32-worker scenario at `0f015dffc` did reproduce the separate gRPC
failure locally. Temporary timestamp probes recorded peer deadline refusals,
panicking workers and the test fixture's teardown. In this replay the first
worker panic propagated through `worker.await.unwrap()` was
`OD-7 read found no preloaded value`. The first daemon kill began 690.165 ms
after the first deadline refusal. The first raw tonic status arrived 2.315 ms
after that kill began with code `Unknown` and message
`h2 protocol error: error reading a body from connection`. The SDK mapped this
status to `Unavailable: gRPC HC/2 receive failed` for other active requests.
The test shut down the daemon while its peers and workers were still connected.
The current runner joins its workers and records peer refusals as errors. No
product gRPC change is indicated by this reproduction.

The historical log is `~/od7-smoke/target/od7-read-refusal-h4/trial-1.log`,
SHA-256
`71a57d8445efd235285151045293f5b98d46532cabfb745e87f69494ba868de8`.
The timestamp probes and the reply-lifetime intervention were removed from
the local clone after their runs.

### Release owner note

Single-host feasibility remains open. The delivery intervention completed all
read load points, while its official worker measured 4.325 ms p99 for the 128 B
owner at one in-flight request against an approximately 0.958 ms diagnostic
budget in the same run. The scalar limits and ADR-0024 proof requirements were
used throughout the investigation. Keep OD-7 open. Prioritize the bounded
delivery change, then require a clean-source pass with the accepted D1 input
and the existing fault gates. The release owner must decide whether to hold
distribution qualification while reducing the fixed transport cost if that
pass still misses the read budget. The proposed work fits ADR-0024.

## 10. Production delivery and follow-up measurements

### Bounded reply delivery

Commit `1ed6bb0696907f3fbca0c5b86c3be3a6e02976aa` moves ReadIndex replies
generated by inbound Raft steps to a daemon-owned worker. The step reserves a
batch before Raft can retire contexts. The reservation and the synchronous
handoff are inside the Raft mutex. The worker has 64 queued batches and at
most 16 active batches. It preserves the order of replies to a peer within
each batch, and each proof still belongs to its individual context. Ordinary
Raft messages, including snapshots, keep their existing HTTP acknowledgement
path. Shutdown closes admission, drains accepted work within the existing
runtime shutdown interval, and records a timeout if work remains.

The deterministic regression uses three real Raft runtimes. The leader steps a
heartbeat acknowledgement for the second context and produces both replies.
The fixture holds the first send, completes the second proof and cancels the
inbound task. The original code reached the test's 500 ms deadline after losing
the first reply. With the worker, both proofs reach their original runtimes with
their required applied indices. Queue tests cover rejection before retirement,
late proof isolation, draining a reservation across shutdown and explicit
diagnostics on incomplete shutdown.

In WSL, 62 grid host tests, 10 Raft ReadIndex tests, four protocol barrier tests
and the separate-process W10c, D2 isolation/restart and W10e checks passed.
W10c refused an uncertified mutation and retained GET at prefix 1. W10e reported
zero isolated old-owner lookups and zero duplicate applies. All-target Cargo
check and all-target/all-feature Clippy passed for both affected packages.

### Exact-SHA owner GET probe

The clean-source, uninstrumented reproduction issued 400 requests per cell
with roles stable across all 24 cells. The three owner scopes completed 9,600
GETs with zero refusals. The original rotating scope had 34 refusals in the
same workload. Each p99 is for successful requests and includes client-side
time behind another operation on that stream.

| Rotating owner cell | Original p99 | Queue p99 | Original refusals | Queue refusals |
| --- | ---: | ---: | ---: | ---: |
| 128 B C1 | 3.108 ms | 3.366 ms | 0 | 0 |
| 128 B C2 | 6.008 ms | 8.576 ms | 0 | 0 |
| 128 B C4 | 505.073 ms | 19.606 ms | 10 | 0 |
| 128 B C8 | 968.228 ms | 45.548 ms | 11 | 0 |
| 4096 B C1 | 11.575 ms | 3.165 ms | 0 | 0 |
| 4096 B C2 | 10.307 ms | 11.023 ms | 0 | 0 |
| 4096 B C4 | 506.788 ms | 42.728 ms | 9 | 0 |
| 4096 B C8 | 513.225 ms | 59.305 ms | 4 | 0 |

Pinned C1 p99 for 128 B was 1.821 ms through a leader owner and 10.666 ms
through a follower owner in this run. The pinned follower still delivered
590.1 GET/s. The p99 increase relative to the original follower run is a
reason to examine the HTTP path and its tail independently of refusal counts.

The records are in `~/od7-smoke/target/od7-read-egress/after-{rotating,leader,follower}`.
SHA-256 of the rotating `reads.json` is
`78d57b076b812a26a2b24b14570229aebb348f4e7c5ad2772a77098134bf9fcc`.

### Clean-source OD-7 runner

The same SHA was run with `cargo +1.94.0 xtask imap-od7-run`, 200 samples
per cell on persistent ext4 with no RTT emulation. The fixture completed all
12 named read cells. It selected a saturation estimate of 717.768 GET/s for
128 B owner reads and completed the `util_80` cell at 574.215 GET/s offered.

| Owner value bytes | In-flight 1 p99 | util_50 p99 | util_80 p99 |
| --- | ---: | ---: | ---: |
| 128 | 3.233 ms | 4.449 ms | 6.815 ms |
| 4096 | 2.678 ms | 9.952 ms | 8.781 ms |

Idle RTT p99 was 210.214 µs.
The 3 µs local input is diagnostic. The resulting owner budget is about 0.723 ms.
The runner saved 38 completed cells and stopped on peer `Unavailable` at
`bulk_group/owner/128 B/util_80`, offered at 2.554 groups/s. This reproduces
the bulk failure category from the earlier probe at a different load point.
The bulk single-in-flight and `util_50` p99s were 767.413 and 895.886 ms.

The runner's source and failure are recorded in
`~/od7-smoke/target/od7-read-egress/xtask-after/failure.json`, SHA-256
`df28f126645c4ef9ce87fc03a7f67ede3260c1ba178a75880475cddcb8125355`.

### Local TCP and ReadIndex grouping trials

The follow-up holds offered load fixed across four configurations, with two
runs per configuration and 600 requests per measured cell. The rotating
owner workload uses 401.430 and 642.287 GET/s for 128 B and 453.235 and 725.177
GET/s for 4096 B. The reference rates come from the earlier intervention and
are shared across comparable cells. The traces delimit each cell and record
HTTP preparation time, response version, accept events and delivery to the
peer's Raft step.

The socket trial enables `TCP_NODELAY` on the server's accepted cluster TCP
sockets. The follower's ordinary reqwest client already requests it on
outbound sockets. The grouping trial uses a 1 ms pulse and the latest
already-admitted Raft context. Raft's normal ordered advancement releases the
earlier admitted contexts on quorum. Local application checks, context
identity, term, ownership and deadlines are still checked per invocation.
The pulse is an experimental transport scheduling choice. The production
commit uses the regular Raft heartbeat path.

All 48 read cells completed. These are the ranges of the two observed p99s
in milliseconds. Each range summarizes two independent runs.

| Trial | 128 B C1 | 128 B util_50 | 128 B util_80 | 4096 B util_80 |
| --- | ---: | ---: | ---: | ---: |
| Queue control | 2.876–3.061 | 4.400–23.267 | 6.910–8.902 | 43.095–46.928 |
| TCP_NODELAY | 2.063–2.178 | 3.920–4.600 | 3.994–17.101 | 10.507–12.123 |
| Grouping pulse | 2.589–2.749 | 4.173–4.530 | 4.294–6.633 | 9.465–16.763 |
| TCP_NODELAY and grouping | 2.505–2.772 | 4.181–4.315 | 4.317–4.491 | 9.840–16.597 |

At 128 B C1 the two controls opened 2,570 and 2,567 cluster TCP sockets
during the measurement window. TCP_NODELAY reduced the counts to 781 and
754. The p99 to HTTP response headers among the sends that reached that
stage went from 48.39–48.54 ms to 1.07–1.08 ms. The stage is conditional
because the controls cancel more send futures. All observed response
versions were HTTP/1.1. HTTP preparation p99 at this point was at most
12.59 µs. Server-side quorum wait p99 went from 2.63–2.71 to 1.74–1.90 ms
for follower owners, and from 1.40–1.93 to 0.49–0.60 ms for leader owners.
The forwarded reply still had about 0.47 ms send-to-step median with
TCP_NODELAY. The results support enabling TCP_NODELAY on the cluster
listener. The 128 B `util_80` measurements show run-to-run variability at
the same offered rate.

Adding the pulse to TCP_NODELAY cut observed context heartbeat sends at
`util_80` from 1,210–1,222 to 1,060–1,064 at 128 B, and from 1,210–1,212 to
982–984 at 4096 B. This saves about 13% and 19% respectively. At 128 B
`util_50`, the saving was around 1%. The pulse raised C1 p99 in both
TCP_NODELAY comparisons. Its 4096 B `util_80` p99 improved in one run and
rose in the other. This fixed 1 ms pulse is useful as a measured fanout
tradeoff. A production batching decision needs stable gains under the
same offered load and a dedicated admission-to-quorum ordering proof.

The diagnostic artifacts are in
`~/od7-smoke/target/od7-read-egress/profile-*`. SHA-256 of the temporary
workspace patch is
`45ce4b904140a5054aa263f08a55a3966b16bc14aaf7923efae75cfe9bf4ee72`.
The trial used a local copy of the package-pinned `hydra-raft` solely to
switch the immediate heartbeat send in the grouping experiments.

### Isolated bulk refusal reproduction

A fresh three-member fixture ran only the 128 B owner-group workload.
It used the same 16-item groups, production HC/2 request path and saturation
search. The diagnostic SDK call retained per-item receipts before returning
the same first peer error as `batch()`. The later 200 single-in-flight samples
completed with 601.860 ms p99. During the saturation search, two batches
returned a peer `Unavailable` on partition 59 in epoch 3.

| Sequence | Item | Whole batch time | Receipt | Owner-side evidence |
| ---: | ---: | ---: | --- | --- |
| 174 | 6 | 770 ms | OutcomeUnknown | Mutation applied locally, acknowledgement unknown |
| 198 | 5 | 620 ms | NotApplied | Mutation refused before apply |

The traced run had no ReadIndex deadlines and no whole-batch placement failure.
The two SDK outcomes flatten to the same general `Unavailable` string. The
first leaves a mutation with unproven acknowledgement. The second reports a
pre-apply refusal. The trace identifies those boundaries on the same partition.
The exact backup/commit interruption behind the first receipt and the admission
condition behind the second remain unresolved.

The reproduction and raw per-member traces are in
`~/od7-smoke/target/od7-read-egress/bulk-targeted`. SHA-256 of its `run.json` is
`626be49a94396d82faa737166c63f12370f49ed0239c1a1ac2ee4b76843d3cf9` and of the
adjacent test log is
`10a598b4105ab02095718fad6a75e104cfeba83de7fd05b07cb62ac7c29bc876`.

### TCP_NODELAY on the production listener

Commit `236eea4d545e3fa06c441831d8ef555d192713b2` configures accepted cluster
sockets before plaintext HTTP or TLS. It uses axum-server's TCP acceptor
and adds no protocol variation. Grid-host tests, all-target check and
all-target/all-feature Clippy passed. Separate-process W10c and W10e passed
again on the clean SHA. The TLS owner probe completed all 24 cells with
0 refusals in 9,600 GETs.

| Rotating owner cell | Queue p99 | Queue + TCP_NODELAY p99 | Queue GET/s | Queue + TCP_NODELAY GET/s |
| --- | ---: | ---: | ---: | ---: |
| 128 B C1 | 3.366 ms | 2.262 ms | 598.3 | 1103.1 |
| 128 B C2 | 8.576 ms | 3.216 ms | 723.1 | 1284.7 |
| 128 B C4 | 19.606 ms | 5.018 ms | 799.9 | 1513.2 |
| 128 B C8 | 45.548 ms | 43.843 ms | 779.3 | 1433.6 |
| 4096 B C1 | 3.165 ms | 1.904 ms | 618.1 | 1082.4 |
| 4096 B C2 | 11.023 ms | 10.414 ms | 730.5 | 1055.0 |
| 4096 B C4 | 42.728 ms | 6.038 ms | 650.3 | 1391.8 |
| 4096 B C8 | 59.305 ms | 48.170 ms | 609.8 | 1275.4 |

Pinned C1 p99 at 128 B was 1.640 ms through a leader owner and 1.753 ms
through a follower owner. This result and the counterbalanced transport
trials support the C1 improvement. The multiplexed client still sees tens
of milliseconds at C8. The final probe outputs are in
`~/od7-smoke/target/od7-read-egress/tcp-{rotating,leader,follower}`. SHA-256
of the rotating `reads.json` is
`45d0e752e15cd98be29184fb57029c0e3efb5ce82e50c827778206d9fc0ea19b`.

A second clean-source run used 64 samples per cell as a smoke check on
`236eea4d545e3fa06c441831d8ef555d192713b2`. It completed all 48 cells and
wrote `report.json`. The 128 B owner single-in-flight and `util_80`
p99s were 1.533 and 3.984 ms. For the earlier failing 128 B owner bulk
point, `util_80` completed at 5.978 groups/s offered with 607.799 ms p99.
This is a different sample size from the 200-sample queue run.

The OD-7 evaluator rejected the smoke report at evidence admission because
it lacks the three required emulated RTTs and the minimum 10,000 samples
per required measurement. Idle RTT p99 was 255.622 µs. With the same
diagnostic 3 µs local input, the owner single-in-flight formula gives
0.814 ms, below both observed read payload p99s. OD-7 remains open.

The final report is in
`~/od7-smoke/target/od7-read-egress/xtask-tcp-smoke/report.json`, SHA-256
`46db32af2c65d888c9267c442d40e34ee4141f874ecff6dc0ee48c37750468bd`.
The workspace was restored after the temporary transport and bulk trials.
The production branch includes the bounded reply worker and TCP_NODELAY.

## 11. Follower ReadIndex HTTP exchange trials

The clean `e38ced8f6` controller ran three local WSL daemons with TLS,
persistent ext4, an agreed Raft roster and 1,500 GETs per cell. At C1,
the 128 B HC/2 p99 was 1.455 ms through the pinned leader and 1.935 ms
through the pinned follower. The follower's standalone reverse ReadIndex
message reached the peer step at 0.679 ms p99. All 24,000 GETs across
the two pinned controls completed.

The first prototype attached the actual `MsgReadIndexResp` to the original
forwarding HTTP response. A bounded waiter was keyed by source Raft ID and
the full ReadIndex context. Unmatched replies went to the existing daemon
worker. The follower checked the HTTP acknowledgement route, peer and
payload length and the reply envelope and exact context before stepping
it through ordinary Raft validation. Unit tests covered sibling isolation,
cancellation fallback and mismatched acknowledgements. Two paired follower
trials used the same binary and 1,500 GETs per cell. A rotating-owner trial
also completed without refusals.

| Follower C1 measure | Control range | Inline range |
| --- | ---: | ---: |
| 128 B client p99 | 1.953–2.056 ms | 2.033–2.046 ms |
| 128 B client p50 | 0.880–0.885 ms | 1.168–1.172 ms |
| 128 B throughput | 1012–1017 GET/s | 819–821 GET/s |
| 4096 B client p99 | 1.676–1.854 ms | 1.984–2.794 ms |

The first complete 128 B trace showed the reverse segment fall from
0.728 to 0.380 ms p99. On the same cell, the median from heartbeat send
to peer step rose from 78 to 492 µs. The client saw a longer quorum wait
and lower throughput. The first implementation retired its heartbeat
fanout as soon as the inline response was available. The paired result
does not support promoting that lifecycle. The next variants keep
context-bearing heartbeat work alive in the bounded transport worker
and measure ordinary and inline replies under that same ownership model.

### Independent quorum traffic

The second comparison ran two repeats of each variant on the same
TLS follower workload, 1,500 samples per cell. All 96,000 calls completed.
P99 figures below are ranges over the two repeats. The pinned follower
and both payloads were evaluated in each cell.

| Variant | 128 B C1 p99 | 128 B C1 GET/s | 4096 B C1 p99 | 4096 B C4 p99 |
| --- | ---: | ---: | ---: | ---: |
| Existing HTTP path | 1.789–1.871 ms | 1066–1100 | 1.688–2.060 ms | 8.173–11.829 ms |
| Independent heartbeat and acknowledgement | 1.237–1.313 ms | 1299–1344 | 1.537–1.788 ms | 3.881–4.256 ms |
| Independent work plus inline reply | 1.237–1.500 ms | 1124–1414 | 1.301–1.543 ms | 7.038–11.124 ms |
| Read the full bounded HTTP acknowledgement | 1.743–1.879 ms | 1095–1097 | 1.781–1.832 ms | 5.933–11.035 ms |

With independent delivery in the first repeat, the 128 B C1 p99 from
heartbeat acknowledgement send to the leader step fell from 0.661 to
0.221 ms. The forwarded ReadIndex send-to-step p99 fell from 0.620 to
0.204 ms. The 128 B C4 p99 remained variable across runs. Inline delivery
with stable heartbeat ownership recovered the performance lost in the
first prototype, with mixed incremental gains on top of independent
delivery. Reading the full HTTP body also gave mixed results.

The production change uses the existing bounded worker for heartbeat and
heartbeat acknowledgement messages carrying the same exact context as the
inbound ReadIndex message or heartbeat. It acquires a single batch permit
before stepping Raft. The HTTP acknowledgement can then complete once the
worker owns the output. The existing Raft wire messages, quorum rules and
per-invocation proof checks apply. Other outbound traffic, including
snapshots and ordinary heartbeats, follows the existing direct send path.

The WSL evidence is in `~/od7-smoke/target/od7-inline-reply`. SHA-256 for
`http-exchange-probe.patch` is
`7bc2d05c49273b31558d5982c7d44bb6b521a111deff920713bfcfcecf94e1a7`, and for
`independent-quorum-probe.patch` it is
`23bc136895d35416e2efd819e140e52064d98561c7817919a8025103d4c9a56a`.

### Clean production confirmation

Commit `58ce92f54f7d3519ff42b679fc0ff7531a9a5973` passed the deterministic
handoff regression. The test fails on the baseline because the leader
waits for the send before acknowledging the forwarded request. The fixed
test verifies admission before the state step, queues both heartbeat legs,
delivers the original proof and keeps non-contextual heartbeat handling
available with a full read queue. The earlier cancellation and late-reply
regressions passed again. The 63 grid host tests, 10 Raft ReadIndex tests,
four server barrier tests, all-target Cargo check and all-feature Clippy
passed. Separate-process W10c, owner isolation and W10e passed on the
clean commit. Isolation and stale-owner checks kept zero backing lookups.

Four real-daemon probes completed 48,000 GETs with zero refusals. Each
probe used 1,500 calls per cell.

| Owner selection | 128 B C1 p99 | 128 B C4 p99 | 4096 B C1 p99 |
| --- | ---: | ---: | ---: |
| Pinned leader with tracing | 1.058 ms | 2.787 ms | 1.038 ms |
| Pinned follower with tracing | 1.274 ms | 3.652 ms | 1.435 ms |
| Rotating with tracing | 1.249 ms | 3.031 ms | 1.422 ms |
| Rotating without tracing | 1.085 ms | 3.591 ms | 1.344 ms |

For the clean production follower's 128 B C1 cell, ReadIndex quorum
wait was 0.917 ms p99. The forwarded request and returned reply
send-to-step p99s were 0.199 and 0.279 ms. The untraced rotating workload
still reached 40.775 ms p99 at C8 for 128 B in this run. The improvement
is established for the local follower workload. OD-7 qualification
remains open and requires its admitted RTT profiles and sample counts.

The retained artifacts are in `~/od7-smoke/target/od7-inline-reply`.
SHA-256 for `production-follower/reads.json` is
`d4173f99651f3d6bcec2d18e00e4af5b495d4f09eb56555031c9b4f0b38ccd24`.
For `production-untraced/reads.json` it is
`a06d469f5539b179b7e76999adcdc783a6dc5a4b84a08a9b098955dc9c5c6218`.
The temporary inline and full-body variants were removed from the clone.

## 12. HC/2 stream comparison, bulk replay and OD-7 owner-read preflight

### Shared in-flight limit across HC/2 streams

The local WSL experiment pinned the same follower-owned 128 B key and ran
one or four authenticated HC/2 streams at 750 and 1,200 GET/s. Both stream
counts shared an in-flight limit of eight. Each cell issued 2,000 requests
per repeat, with the stream order reversed for the second repeat. The fixed
rates approximate 50% and 80% of the previous 1,500 GET/s reference. The OD-7
load points below use fresh saturation measurements for each RTT.

Commit `a063c6a269679e6b6e5095c6fa9b0945f81ac1bf` added opt-in SDK and daemon
timestamps. Commit `0fa6f8f8d1c6e83907da623034874dc0057b1b3e` added the
server-side tonic response poll marker. Both passes matched every traced call
by connection generation and correlation ID. All 32,000 calls were confirmed
without retry. Cross-process analysis found no negative intervals. The ranges
below are the p99 values of the two repeats from the second pass. SDK latency
starts at invocation and excludes load-generator wake and permit wait.

| Offered GET/s | Streams | SDK invocation p99 | SDK request poll to daemon dispatch p99 | Daemon response poll to SDK decode p99 |
| ---: | ---: | ---: | ---: | ---: |
| 750 | 1 | 3.638–3.771 ms | 1.221–1.285 ms | 1.901–1.911 ms |
| 750 | 4 | 1.902–2.181 ms | 0.287–0.288 ms | 0.279–0.315 ms |
| 1,200 | 1 | 4.427–7.195 ms | 2.998–6.038 ms | 1.268–1.284 ms |
| 1,200 | 4 | 4.780–5.051 ms | 0.260–0.616 ms | 3.960–3.963 ms |

At 1,200 GET/s the overlap with the previous invocation on the same stream
was 2.983–6.020 ms p99 for one stream. It accounted for nearly all of the
dispatch gap. The server awaits each dispatch before reading the next
invocation on that stream. The client submission queue stayed below 0.072 ms
p99. Four streams reduced the dispatch gap but gave mixed SDK p99 results
at the higher rate. With four streams at that rate, the daemon's response
queue to tonic poll was 0.122–0.215 ms p99. In the slowest 1% of the SDK
calls, the median time from that poll to SDK decode was 2.666–4.123 ms and
the median ReadIndex quorum wait was 0.581–1.125 ms. This locates the remaining
tail downstream of the server application queue. The separate contributions of HTTP/2, TLS, and task scheduling remain open.

SHA-256 for `paced-split/paced.json` is
`a46cdffde63366deb12e285d22ef5d9c5863222630d465461229422dc7af8e6d`.
SHA-256 for `client-split.tsv` is
`38f7277596fb42cc46a3eba96284c6b4ca0ed3e42ff5dc53cd91bf11f6b220d7`.

### Bulk apply, acknowledgement and prefix publication

The separate-process regression in `0fa6f8f8d1c6e83907da623034874dc0057b1b3e`
drops the owner's acknowledgement after the backup has returned a typed
apply success for the specified partition and version. For partition 108 in
epoch 3 the owner flushed version 2 locally and the backup applied it. The
owner recorded an ambiguous backup outcome and stopped before proposing a Raft prefix. The
bulk receipt returned `OutcomeUnknown` with `ReconnectIdempotent` for the
mutation. The sibling read succeeded and a subsequent certified GET still
returned the value at version 1.

After the fault was cleared, the same-ID retry kept version 2, confirmed the
backup and certified the prefix once. A third invocation with the same ID
returned the same receipt. The final GET returned the new value. The trace
allows repeated physical flushes of version 2 and shows one logical version
and one certification. This proves the ambiguous-acknowledgement mechanism
can produce the observed receipt and is recoverable. The exact cause of the
historical partition 59 failure remains unobserved.

The 64 grid tests, ten HC/2 tests, the new real-daemon regression and the
W10g bulk/listener regression passed. All-target Cargo check and strict
all-feature Clippy passed for the changed packages.

### Same-host RTT qualification

The network hook ran in a fresh WSL user and network namespace with loopback
enabled. It delayed the member transport ports while the HC/2 ports retained
their original configuration. The journals were on ext4. The separate
10,000-sample hook preflights observed idle RTT p50/p99 of 330/594,
699/1,156 and 1,606/2,309 us for configured RTT 200, 500 and 1,000 us.
A namespace test also verified that the host loopback qdisc was unchanged.

On `480847683f6efb2afd345a79266ab9935bbbb1c7`, the first 200 us owner-read
run reached the existing 1,024 in-flight limit. The harness panicked before
saving its completed cells. The 500 and 1,000 us runs finished and already
showed owner-read misses. The 128 B one-in-flight p99 values were 5.928 and
4.595 ms against calculated limits of 3.068 and 4.340 ms. Both paced cells
missed at each RTT.

Commit `91a84adfb8b575009fe1d6dae285eed13a2442ac` records the failed load point and
any service refusal. On overload the harness drains issued work and records
issued and completed request counts. The same shared measurement path now saves completed cells
to `run.json` and causes the runner to reject the failed profile. Paused-time
tests cover reaching the cap, completing every scheduled sample and preserving
service errors both with and without overload.

The repeated slice uses the same measurement group as the full runner.
For each configured RTT it measures 10,000 idle transport samples, searches
for saturation anew and requests 10,000 owner GETs at each of the three
load points. The formula for these read cells uses the measured idle RTT
p99 and gives a zero fsync contribution. The D1 `client-surface` tool measures
the local static-dispatch path on the same WSL host with one million warm-up
and sixteen million measured 128 B GETs at concurrency 1. Its receipt is
marked `local-quick`. The input is a diagnostic same-host floor and the
paired D1 admission is a separate requirement. An ignored copy of the
tool retained the profiler source and used the workspace's cached
non-serialization histogram dependency for the offline build.

The repeated `od7_member_read_preflight` used the default release build,
seed 75007 and the checked-in netem hook. All nine cells completed 10,000
requests each without a refusal. The local diagnostic p99 was 1 us. The
table compares each cell to `local_p99 + 2 × idle_rtt_p99 + 300 us`.

| Configured RTT | Measured idle RTT p99 | Saturation | Read limit | One in flight | util_50 | util_80 |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 200 us | 0.667 ms | 2,128 GET/s | 1.635 ms | 1.722 ms | 4.892 ms | 35.783 ms |
| 500 us | 1.168 ms | 1,498 GET/s | 2.637 ms | 2.854 ms | 6.477 ms | 4.688 ms |
| 1,000 us | 2.260 ms | 1,083 GET/s | 4.822 ms | 4.243 ms | 7.827 ms | 5.690 ms |

Eight cells exceeded the calculated limit. The one-in-flight cell at 1,000
us met the formula and exceeded the separate 2 ms reference ceiling. The
paced p99 includes delay from the scheduled send time. The different tails
across repeats warrant a stage-correlated capture in a paced RTT run before
assigning the residual delay to HTTP/2, TLS, or scheduler behavior.

The required owner-read group blocks the attempted qualification. The work
stopped at this prerequisite and OD-7 remains open. A complete single-host
report requires the remaining operations, endpoint and payload combinations,
RTT under write load, the journal fsync probe and the paired same-host D1
baseline.

The retained evidence is in
`~/od7-smoke/target/od7-stream-bulk-qualification`. In `final-read-slice`,
`read-preflight-evaluation.json` includes the rates, sample counts, exact
formula deltas and SHA-256 of each input. Its SHA-256 is
`f94d53cf566a63ca64451af9350af2b13dc33dae6974c1a58b2d139c8bc4a664`.
The SHA-256 of the local D1 diagnostic receipt `local-read-floor.json` is
`db5c0842927b1cdfb743622d7209452037c360d7eb35832573c98e049a40c701`.
