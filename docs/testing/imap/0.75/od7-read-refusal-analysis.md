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

> The earlier stand-specific material after this baseline stays in the full local copy. The portable history resumes at section 154. See [the consolidation record](#od7-v3-consolidation).

### 154. H4 on AX42 with the corrected operation clocks

<a id="h4-ax42-diagnostic"></a>

#### 154.1 Scope and registration before the first workload

On 15 December 2026 the release owner authorized the [§6.1 diagnostic](od7-h3-fixture-and-h2-process-plan.md#61-сначала-проверка-генератора-и-чистого-чтения) on AX42. This authorization covers the two generators, C1, pure 128 B owner GET, inter-member RTT of 200 µs, CPU measurements and the four-pair A/A test. The [registered protocol](od7-ax42-154/protocol-01.json) was frozen at 13:18:21 UTC with SHA-256 `baefed0a50f405a193eeecb21cca4c2dd8d1bfe5153e3ee6307afa917049d771`. Its source baseline is the modified working tree at `885302834d581280b0369402110bcd20e64b230f`. The [pipeline journal](od7-pipeline-status.md) records the input manifest and the implementation steps.

The first connection failed before a remote command ran. The subsequent read-only check found 968,286,208 bytes available on persistent ext4 and 33,217,728,512 on tmpfs. The existing supervisor was left running. A separate empty network namespace had only loopback, no default route and a distinct inode. Its temporary queue was removed and the host loopback remained `noqueue`. The space required for the remaining work plus a 64 MiB reserve on ext4 must be checked against a complete short run before admitting the full series.

The empty worker tests the dispatch path. Each real pair uses one fresh three-member cluster and a single preloaded key plan. C1 chains each slot to the preceding completion. The paced runs use the same per-ID offsets at 1,745.185762579507 GET/s for Tokio and the absolute Linux timer. A block has 12,288 IDs. The four GET pairs use ABBABAAB, BAABABBA, BAABABBA and ABBABAAB. The observation control varies the extra marks separately. In each A/A pair both arms use the same generator and the same instrumentation.

For every pair the reply p99 from schedule and from SDK entry must each agree for all GETs and for each follower separately. The test uses nearest rank, a nonzero reference and `20 × abs(B − A) ≤ A` on unrounded nanoseconds. A failed gate closes the dependent A/B comparison. No measured pair is replaced. Threshold counts at 877 and 888 µs use the historical endpoints from [§88.7](#887-owner-get-ab-with-stock-tcp_nodelay) for sensitivity analysis only. The [OD-7 budget](latency-budget.json), ADR-0024 and the 500 ms read cap remain in force. This registration makes no performance or qualification claim.

#### 154.2 Build and local calibration history

The first two source selections stopped locally on unrelated test material. The first AX42 `--no-run` archive lacked the supervisor workspace dependency. The second warm build verified 1,002 source files and compiled the dependencies. Its binaries were excluded from measurement. The first candidate archive verified 1,025 files and then failed to compile because two existing H2 modules refer to the shared test source `crates/hydracache/tests/support/fault_injector.rs`. No AX42 workload was issued by those builds.

Local checks caught an import error, an ambiguous field index and a Clippy finding in the queue counter check. The next local release harness completed all 4,096 empty operations. Its first owner GET attempt recorded 271 successful preload operations and zero measured blocks. Both capabilities probes failed at endpoint zero. The test had selected the public listener slice and generated a second test CA. The corrected probe uses the same CA as the cluster, its three member listeners and the existing node authentication path.

On local snapshot 03 the coordinator verified 4,096 empty operations and 4,096 marked owner GETs in four ABBA blocks per workload. Each measured GET had a matching request identity. Both sets of 48 fixture-to-member probes completed. The two raw manifest hashes were `c836c9b4219db887ae3c669e113eaf926a50035d18a9518b0b092c1df9310b00` and `2dd5fb60ff0a6f67d8b79e40815d56cec34463957727ec16fd1771ba0ade3af5`. These WSL runs exercised the fixture without network emulation. They contribute zero observations to the AX42 A/A tests.

#### 154.3 First AX42 calibration stopped before placement

Candidate 04 passed the three short WSL controls, including C1 with no extra marks. The AX42 build used 1,026 files. The first attempt on AX42 ran from 13:58:37 to 13:58:38 UTC. The test stopped with `grid thread is ambiguous` before assigning CPUs, enabling netem or issuing a measured ID. Several tasks shared the same shortened thread name. The controller had no placement acknowledgement, the process returned 101, and the sealed Rust verdict recorded zero attempted blocks. The host loopback stayed at `noqueue`. The C1 calibration and all longer slots were withheld.

The transferred archive contains 16 verified files with archive SHA-256 `0fabc9d288599bb48ef7d97470647129df926ba9673cfba36f30b8174e619de7`. The original checker required the absent `run.json` and returned 2. A separate replay of the failed process receipt, retained marks and verdict established a technical stop before any measurements. This attempt supplies neither a storage peak for a complete trial nor an A/A result. The historical placement procedure in §138 consumes a TID recorded by the reactor itself. Its thread-name check is only corroborating evidence.

#### 154.4 Placement and the nominal 200 µs RTT

The revised diagnostic records the native thread completing the grid drive and checks its PID, TID and start ticks against the task list. In two local GET trials each of the six daemons had two threads called `hydracache-grid` at entry. All six selected workers retained their identities. The next AX42 attempt verified the three worker identities, assigned CPU masks 1/2/3 and preloaded 271 entries. The restricted launch environment omitted the directory containing `tc`. The process returned 101 before any measured GET or netem installation. The controller retained 23 files in archive `2fbc3be51fe479701a095eca985dfb93c96cca84110b02a081d6aae27a7ad704`. The initial CPU mask readback cannot establish placement during load.

A separate empty namespace exposed a second issue. With the original hook requesting 100 µs per direction, the text display from `tc` said `99us`. The first check rejected it. The numeric field in the same capture was 0.000099968 seconds. The [readback rule](od7-ax42-154/netem-readback-01.json) was fixed before any measured AX42 block. The first three fields of `/proc/net/psched` were `000003e8 00000040 000f4240`. At 64 ns per tick, 100,000 ns is encoded as 1,562 whole ticks, or **99,968 ns per direction**. Only this specific numeric result, the clock basis, the original hook input, zero jitter and correlation, and the matching port filters establish the configuration. Reading the text alone would admit other values.

The repeat probe verified all nine tools and applied and cleared the hook twice without opening application sockets. Both reads gave 99,968 ns, six filter matches and zero delayed packets. Host and private loopback returned the expected `noqueue` state. The repeated probe has SHA-256 `a4deeae3901b025ca39c43e6bd6c7b75ebb0e3d4cbcc6e93c8c86575c0bd5e46`. The nominal RTT is 200 µs and the two encoded delays total 199,936 ns. Observed member TCP RTT and authenticated fixture-to-member elapsed time are separate measurements.

#### 154.5 Admitted calibration and empty-worker comparison

The final calibration used [protocol 01](od7-ax42-154/protocol-01.json), build 06 and passport SHA-256 `d3e3329e56f29d12c8e6b7964a7c5d16b231384d0185c746c31000c37bc04a7b`. The two four-block probes delivered 8,192 measured owner GETs in total. Both sets of 35 transferred files passed the archive checks. Peak observed ext4 growth was 3,289,088 bytes. Minimum free space was 964,620,288 bytes. The controller required 128 MiB of projected growth, 32 MiB to drain and 64 MiB of free space. A local projection of 6,375,980,600 bytes for the remaining campaign, including retained exports, temporary copies and reserve, fit within the 19,959,173,120 bytes available. Neither probe counts toward A/A.

The standalone empty C1 control gave 11,490 and 10,880 ns (−5.309%). The registration assigned it no gate. The eight empty paced A/A trials accounted for 393,216 IDs. The four Tokio deltas were +0.091%, +0.193%, +0.123% and −0.056%. The four Linux deltas were +0.171%, +0.047%, +0.196% and −0.341%. Both passed, admitting four fresh empty A/B trials. Each paired arm has 24,576 operations.

| Empty A/B pair | Tokio p99, ns | Linux p99, ns | Change | Generator CPU, Tokio / Linux, % of one core |
| --- | ---: | ---: | ---: | ---: |
| 1 | 1,947,260 | 70,317 | −96.389% | 2.556 / 4.332 |
| 2 | 1,916,967 | 70,325 | −96.331% | 2.343 / 4.403 |
| 3 | 1,924,123 | 70,408 | −96.341% | 2.343 / 4.332 |
| 4 | 1,934,142 | 70,328 | −96.364% | 2.414 / 4.403 |

In all four pairs the absolute timer reduced the empty worker's p99 from schedule to completion. The release-lateness p99 fell from 1,910,550–1,940,393 ns to 60,013–60,121 ns. Of 98,296 consecutive within-block release intervals per generator, 56,100 were shorter than 100 µs on Tokio and zero on Linux. CPU uses the generator process's user plus system ticks divided by measured block time including drain, with a 10 ms tick. The two timers offered the same scheduled IDs but delivered different burst patterns. This control measures the dispatcher without an RPC. The GET comparison requires independent admission.

#### 154.6 Owner GET observation controls and A/A admission

The source-06 ledger closed at 15:11:28 UTC. The 30 completed slots contain 2,121,728 measured IDs, comprising 638,976 empty operations and 1,482,752 owner GETs. Of these, 2,121,226 completed in the window and 502 during drain. The 178,296 warmup operations are separate. All measured IDs completed successfully. The owner GET pairs kept the 128 B value, seed 75007, 271 partitions, and matched placement, leadership and key order within each pair. The recorded PUT acknowledgement counters held steady across the GET windows. [Frozen counts and six-metric results](od7-ax42-154/summary-data.json)

The three observation controls compare marks off (A) with marks on (B) using the same generator. Each control and each owner GET A/A pair has 49,152 GETs per arm. The two p99 columns give the all-GET clocks in unrounded nanoseconds. The last metric is the signed change with the greatest absolute magnitude among the six checks. Follower slots identify physical members within the pair.

| Slot and control | Schedule to reply A → B, ns | SDK entry to reply A → B, ns | Largest absolute change and slice | Result |
| --- | ---: | ---: | --- | --- |
| 15 · C1 marks | 898,195 → 923,554 | 881,185 → 906,195 | +4.229% · follower 0, SDK | 6/6 within ±5% |
| 20 · Tokio marks | 7,652,793 → 7,688,610 | 6,991,129 → 7,057,838 | +0.954% · all, SDK | 6/6 within ±5% |
| 25 · Linux marks | 7,553,862 → 7,554,211 | 7,486,161 → 7,486,631 | −0.128% · follower 0, SDK | 6/6 within ±5% |
| 16 · C1 A/A 1 | 873,345 → 875,755 | 857,425 → 858,696 | +1.132% · follower 2, SDK | 6/6 pass |
| 17 · C1 A/A 2 | 890,585 → 886,885 | 873,995 → 870,575 | −2.651% · follower 0, SDK | 6/6 pass |
| 18 · C1 A/A 3 | 871,985 → 874,485 | 855,505 → 857,095 | +1.281% · follower 0, SDK | 6/6 pass |
| 19 · C1 A/A 4 | 872,925 → 874,255 | 856,716 → 858,255 | +1.186% · follower 2, schedule | 6/6 pass |
| 21 · Tokio A/A 1 | 7,603,041 → 7,593,516 | 6,844,391 → 6,909,330 | +5.134% · follower 0, SDK | **5/6 passed, pair failed** |
| 22 · Tokio A/A 2 | 7,161,297 → 7,198,239 | 6,550,246 → 6,623,145 | +1.113% · all, SDK | 6/6 pass |
| 23 · Tokio A/A 3 | 7,341,268 → 7,340,232 | 6,625,045 → 6,566,306 | −3.008% · follower 0, SDK | 6/6 pass |
| 24 · Tokio A/A 4 | 7,903,123 → 7,876,693 | 7,351,393 → 7,346,202 | +1.923% · follower 1, SDK | 6/6 pass |
| 26 · Linux A/A 1 | 7,563,252 → 7,567,349 | 7,498,549 → 7,501,272 | +0.054% · all, schedule | 6/6 pass |
| 27 · Linux A/A 2 | 6,426,937 → 7,516,186 | 6,370,991 → 7,449,618 | +16.948% · all, schedule | **4/6 passed, pair failed** |
| 28 · Linux A/A 3 | 8,135,786 → 8,134,670 | 8,067,935 → 8,066,835 | −0.039% · follower 0, SDK | 6/6 pass |
| 29 · Linux A/A 4 | 7,553,001 → 7,553,091 | 7,485,422 → 7,485,740 | −0.182% · follower 0, schedule | 6/6 pass |

All 18 observation-control comparisons fell within ±5%. The controls describe the observed effect of marking on these three pairs. A/A passed 4/4 for C1 and 3/4 each for Tokio and Linux. Overall, 69 of the 72 registered GET A/A checks passed. [All six comparisons per pair, denominators and archive hashes](od7-ax42-154/summary-data.json)

#### 154.7 The two failed A/A pairs

**Tokio, slot 21.** The follower in slot 0 had 18,320 GETs per arm. At nearest rank 18,137, SDK-to-reply p99 rose from 7,968,162 to 8,377,225 ns. The exact test failed because 20 × 409,063 = 8,181,260 > 7,968,162. The original ABBA and BAAB halves had 9,160 such GETs per arm and shifts of +3.56% and +6.41%. The registered gate used the full pair. The half-pair breakdown leaves the cause of the shift open. [Reproduction and source locations](od7-ax42-154/README.md)

**Linux, slot 27.** The all-GET p99s moved by +16.948% on the schedule clock and +16.930% on the SDK clock. Both members classified as followers passed on both clocks. Each arm routed 17,404 GETs to the leader in slot 0 and 18,136 and 13,612 to the followers in slots 1 and 2. At 49,152 GETs per arm the p99 is rank 48,661, leaving 491 observations above that position. At the post-run cut of 7 ms, both clocks had 485 IDs above the cut in A and 496 in B. Counts by slots 0/1/2 changed from 118/4/363 to 128/4/364. The schedule-clock pivot moved from slot 1 (block 2, ID 11,536) to slot 2 (block 0, ID 1,347). This explains the rank jump at the chosen cut. The reason for the extra late IDs remains open. [Rank replay](od7-ax42-154/README.md#closed-campaign-replay)

#### 154.8 Achieved rate, CPU and observed stages

These rates divide released or in-window completed IDs by the sum of the actual measured windows per arm. Drain completions are included in final outcomes. The paced schedule uses 1,745.185762579507 slots/s. For the four empty A/B pairs the actual release rates were 1,745.012–1,745.123/s for Tokio and 1,745.312–1,745.314/s for Linux. The GET A/A rates below describe each same-mode series separately.

| Owner GET A/A | Window per arm, s | Released/s | Completed within window/s | Generator CPU per in-window completion, user / system µs |
| --- | ---: | ---: | ---: | --- |
| C1 | 32.424–33.978 | 1,446.60–1,515.90 | 1,446.48–1,515.77 | 41.3–44.2 / 26.9–29.5 |
| Tokio | 28.163–28.165 | 1,745.12–1,745.25 | 1,744.36–1,744.52 | 39.5–41.5 / 26.7–29.5 |
| Linux | 28.162259–28.162298 | 1,745.312–1,745.315 | 1,744.74–1,744.85 | 47.2–48.2 / 35.2–36.8 |

The replay measures user and system CPU time separately for the generator and all three daemons during warmup, window and drain. Across the GET A/A arms, window CPU per completed GET in the window was 171.4–190.5 / 61.0–74.1 µs for the leader process and 86.5–123.3 / 26.0–40.3 µs for the individual follower processes. The denominator is the arm's completed count, and these are aggregate process costs. CPU ticks have 10 ms granularity. Short or overlapping samples limit drain estimates. Context switches for matched TIDs are available for warmup and for window plus drain together. The separate window and drain counts requested by the preregistration could not be recovered. The Linux timer thread counters are recorded separately. [CPU replay and phase data](od7-ax42-154/README.md#files-and-scope)

For the 17 owner GET trials, the p50 across 48 authenticated fixture-to-member probes per trial was 32,530–42,699 ns before netem and 246,167–251,116 ns with netem. On 15–25 matched reciprocal member connections per trial, the TCP_INFO smoothed RTT medians ranged from 144 to 218 µs in each state. The configured delay sums to 199,936 ns across the two directions. Probe elapsed time, connection SRTT and the configured delay are separate observations. Qualification RTT remains open. [Readiness and RTT replay](od7-ax42-154/README.md#closed-campaign-replay)

All 151,552 marked GETs join to their required client and server marks. In each of the three marked observation arms, gRPC request-stream poll to response decode was the largest non-overlapping client interval for all 491 IDs beyond the schedule-to-reply p99 rank. This interval includes multiple stages. The traces time the SDK and server boundaries on their respective clocks. Exact TCP send and receipt times remain unobserved. The readiness check returned 1,152 matching ready and live-quorum observations before warmup, at the window boundary and after drain. The period is 750 ms and the freshness limit is 3 s. The exact internal snapshot age and continuous in-window freshness remain unobserved. [Independent evidence and replay](od7-ax42-154/README.md#closed-campaign-replay)

#### 154.9 Sensitivity to time before SDK entry

For each historical threshold from §88.7, the replay counts IDs whose schedule-to-endpoint time exceeds the threshold and identifies the subset that falls within it when the same ID is timed from SDK entry. Reply and final completion are separate endpoints. This is a fixed-trace sensitivity calculation. With 49,152 IDs per arm, the all-GET allowance is 491 values above the threshold.

| Historical threshold | Tokio reply residual | Tokio completion residual | Linux reply residual | Linux completion residual |
| --- | ---: | ---: | ---: | ---: |
| 877 µs | 44,128–44,662 | 44,215–44,743 | 29,642–32,490 | 29,724–32,566 |
| 888 µs | 43,881–44,396 | 43,949–44,473 | 29,342–32,232 | 29,431–32,306 |

The ranges cover the eight A/A arms per paced generator. All eight paced pairs still exceed the corresponding allowance for both endpoints after the pre-SDK interval is excluded, for all GETs and for each follower. The fixed-trace result rules out explaining the full residual by release lateness alone. It leaves the cause of the residual and the choice of generator open. The thresholds are historical sensitivity cuts. The OD-7 qualification budget remains as registered. [Per-ID threshold replay and exact totals](od7-ax42-154/README.md#closed-campaign-replay)

#### 154.10 Evidence acceptance and stop decision

The reviewer recorded **ACCEPTED (ПРИНЯТО)** for the §6.1 diagnostic evidence. The coordinator accepted the same scope and the negative admission decision. The empty comparison completed. Slots 21 and 27 remain the recorded statistical failures, and the four dependent paced owner GET A/B slots **30–33 remain unissued**. The GET comparison, an effect of R1, a release generator choice and qualification remain open. OD-7 retains `closure=open`. [Reproducible closeout](od7-ax42-154/README.md)

The independent checks verified 30 primary archives. The local preservation tree outside the build directory has 2,529 verified files in seven ZIPs, bound by archive inventory SHA-256 `f801a53c34f0fbf4cb18f5d01030df6b04f10cb9136d6db283e7018e1f4f74bf`. The five-file documentation kit has manifest SHA-256 `9e61ead26a026acaf65bdd155211ec374b5405508abdd448a8cebbc7bfd6a42`. [Kit manifest](od7-ax42-154/SHA256SUMS) The native block JSON contains 2,712,120 selected server events. Writer receipts account for 4,296,746 lines before filtering, with zero reported drops. The full intermediate TSV files were cleared by the controller after checked transfer. Replay can validate the exported JSON and receipts. Recovery and recount of the full TSV streams are unavailable. [Archive inventory and verification](od7-ax42-154/README.md#archive-integrity)

The controller rechecked 38 transfer receipts and both measured ELF files before cleaning its scratch space. Final host loopback remained `noqueue`, the pre-existing supervisor retained its PID, and zero fixture processes remained. [Controller closeout](od7-ax42-154/README.md#files-and-scope)

The next offline analysis uses marked IDs to separate the gRPC poll-to-decode interval from follower ReadIndex behavior. H5 needs packet/ACK and frame boundaries tied to the same ID to test the delivery hypothesis. H6 needs comparable requests on the same follower, CPU and block, with ReadIndex and owner-read stages aligned by context. Those follow-ups require their own scope and controls for any new workload. [H5/H6 hypothesis plan](od7-hypothesis-verification-plan.md#6-чистое-чтение-самый-короткий-путь-к-проверке-бюджета)

<a id="h5-h6-offline"></a>
### 155. Offline H5/H6 replay of the AX42 owner GET traces

**Accepted for offline diagnosis.** The paced tails concentrate after the server's gRPC response poll. In the marked C1 arm, ReadIndex dominates 473 of 491 GETs beyond p99, and 480 of the 491 were routed to followers. The replay joined 147,456 successful 128-byte owner GETs in source-06 slots 15, 20 and 25. Each mode contributes one marked B arm of 49,152 GETs in blocks 1, 2, 4 and 7. Nearest-rank p99 is position 48,661, leaving 491 observations beyond it. Two H4 pairs failed admission, and owner GET A/B slots 30–33 remain unissued. [Replay](od7-h5-h6-155/README.md)

#### 155.1. Where time accumulates in the marked arms

For each block and server process, let `p` and `d` be the client gRPC request poll and decoded response, and `s` and `r` the server dispatch and gRPC response poll for the same ID. Translate server stamps to the client clock with an offset `δ`. Under a common monotonic rate and the observed causal order, `lo = max(p − s) ≤ δ ≤ hi = min(d − r)` over all joined IDs in that process and block. The pre-dispatch interval is `s + δ − p`, and the post-poll interval is `d − r − δ`. Their bounds share the same offset. All 36 intersections were nonempty and 33.330–40.499 µs wide. The gRPC marks bound application intervals. Wire timestamps, the frame carrying the response and its TCP ACK were unobserved. [Joined observations](od7-h5-h6-155/summary-data.json)

| Marked B arm | Schedule → reply p99, µs | Tail GETs owned by followers | Median post-poll bounds, µs | Median post lower bound / total | Median ReadIndex / total | Next unambiguous same-session request poll within 200 µs before decode |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| C1 | 923.554 | 480/491 | 14.389–53.499 | 1.29% | 84.33% | 0/491 |
| Tokio | 7,688.610 | 320/491 | 6,429.528–6,464.607 | 78.69% | 7.48% | 474/491 |
| Linux | 7,554.211 | 351/491 | 6,762.298–6,797.126 | 89.41% | 8.13% | 479/491 |

Shares are medians of same-ID fractions of schedule-to-reply time. The post-poll lower bound exceeds half of that time in every paced tail GET. A successor poll is definitely later when it follows `r + hi`. In Linux all 479 matched polls were the next planned same-owner ID in the block. The plan advanced by 13 IDs for 343 GETs across partitions 8, 36 and 247, and by 15 for 136 GETs on partition 146. At 1,745.185762579507 GET/s, these are planned gaps of about 7.45 and 8.60 ms. Decode followed the observed poll by 21.459–57.580 µs. In Tokio the observed successor matched the planned one in 263 of the 474 cases. The 12 Linux and 17 Tokio tail GETs with no possible later same-session poll in the marked block all had a post-poll lower bound above 30 ms. [Tail shares](od7-h5-h6-155/tail-shares.json) · [Plan and poll counts](od7-h5-h6-155/summary-data.json)

#### 155.2. Unmarked A/A controls and admission

The 12 unmarked pairs contributed 1,179,648 GETs. They expose SDK start and reply. Across the eight Linux arms, 3,828 of 3,928 schedule-to-reply tail GETs replied within 100 µs after the last later SDK start on the same endpoint, with zero matches on either neighboring endpoint. The Tokio counts were 3,525 on the same endpoint and 1,067/2,262 on the neighbors. With the first later start they were 2,848 and 0/0. C1 recorded no strictly later SDK start before reply. The windows are descriptive and were selected after inspecting the traces. [Unmarked controls](od7-h5-h6-155/controls.json)

Three of 72 checks exceeded ±5%. The strict later-start pattern requires both arms to have the same first later SDK-start ID on the same endpoint, more than 7 ms after the original SDK start. The slow reply must follow that later start by 0–100 µs, and the fast reply must precede it. In Tokio #21, follower slot 0 SDK-to-reply p99 rose from 7.968162 to 8.377225 ms (+5.134%). At the descriptive 7 ms cut, one of 50 discordant IDs matched the strict pattern. The Tokio source of variation remains unresolved.

In Linux #27, all-GET p99 rose from 6.426937 to 7.516186 ms from schedule (+16.948%) and from 6.370991 to 7.449618 ms from SDK entry (+16.930%). On either clock, 485 A and 496 B GETs exceeded 7 ms, crossing the 491-ID rank allowance. Of 65 discordant IDs, 27 exceeded only in A and 38 only in B. All 65 matched the strict pattern, with the first later start also matching the +15 planned ID. Of these, 64 were on partition 103. Slow replies followed the later start by 28.650–55.780 µs. Fast replies preceded it by 7.876–8.218 ms. Those IDs explain the rank change at the chosen cut. Their transport mechanism remains open. [Linux #27 matched rows](od7-h5-h6-155/linux-27-discordant.jsonl)

#### 155.3. Limits of changing one interval

Subtracting each ID's upper bound on server response poll to decode (`post_hi = d − r − lo`) gives the most favorable residual for removing that interval. The historical cuts allow 491 exceedances in the full arm. The two tables use different starting clocks.

| Mode | SDK → reply / done after subtracting post_hi at 877 µs | At 888 µs | SDK → reply residuals at 888 µs with poll before prior dispatch done | Server span plus lower bound to prior dispatch done >888 µs |
| --- | ---: | ---: | ---: | ---: |
| C1 | 399 / 408 | 360 / 374 | 0 | 307 |
| Tokio | 14,456 / 14,617 | 13,886 / 14,036 | 11,826 | 12,486 |
| Linux | 7,896 / 8,076 | 7,213 / 7,403 | 6,944 | 6,206 |

The last column counts the entire arm. It adds `r − s` to `max(0, previous_dispatch_done + lo − p)` on the same session, using disjoint intervals for the same GET. A positive predecessor bound establishes that the current request poll preceded completion of the previous dispatch. The incoming frame may have arrived after the previous dispatch ended. Readiness of its bytes and any wait after readiness remain unobserved. [Sensitivity and predecessor counts](od7-h5-h6-155/summary-data.json)

In C1, follower ReadIndex had a median of 624.080 µs across the arm and 853.425 µs for the 480 follower tail GETs. The corresponding leader medians were 319.634 and 752.767 µs. The follower tail medians were 12.860 µs before forwarding, 358.024 µs from the leader's first heartbeat send start to the ReadIndex-response send start, and 452.102 µs for the remaining same-ID duration. The remainder includes both directions and work outside the measured leader segment. Raft messages join by the exact invocation and ReadIndex context. A repeated heartbeat may follow GET completion, and the application send marks leave the decisive quorum ACK unknown. An intersection with an unbound same-process `index_done` interval is a readiness proxy. [Raft intervals and proxy counts](od7-h5-h6-155/integration.json) · [Role and interval medians](od7-h5-h6-155/summary-data.json)

| Mode | Schedule → reply / done, 877 µs, observed → matched ReadIndex | 888 µs, observed → matched ReadIndex |
| --- | ---: | ---: |
| C1 | 783 / 824 → 29 / 29 | 682 / 705 → 29 / 29 |
| Tokio | 49,086 / 49,087 → 49,078 / 49,080 | 49,079 / 49,084 → 49,071 / 49,073 |
| Linux | 38,347 / 38,574 → 38,012 / 38,374 | 37,417 / 37,650 → 36,706 / 37,038 |

Each substitution uses the median of up to five nearest ordinal controls from the inclusive 40th–60th percentile window of schedule-to-reply time for the same block, physical owner and attested grid CPU. It changes one interval on each target ID at or above `L − 50 µs` and keeps the full denominator. Removing donors with visible overlap from the fixed control window leaves the C1 result at 29. Of the 682 C1 schedule-to-reply exceedances at 888 µs, 98 had a repeated heartbeat and 48 had visible proxy overlap, with no intersection. Even resolving all 146 would leave at least 536, above the 491 allowance. Only one of the eight unmarked C1 A/A arms exceeded 888 µs at schedule-to-reply p99. All substitutions are fixed-trace sensitivity estimates. They leave the effects of changing the workload, client or server to a controlled trial. [Per-mode results](od7-h5-h6-155/summary-data.json) · [Combined proxy counts](od7-h5-h6-155/integration.json)

#### 155.4. Ordered follow-up and acceptance

1. Preserve the plan, seed, placement and same-session gaps. In a separately authorized diagnostic, join each ID to the response byte range, successful writes and reads, frame order and ACK. Separate earlier DATA, standalone WINDOW_UPDATE, no outstanding bytes and unresolved cases. §§81, 90 and 91 supply hypotheses from earlier traces.
2. Record request readiness relative to prior dispatch completion. For C1, add matched unmarked controls and measure leader receipt, the quorum-completing evidence, proof return, wake and successful read. Retain readiness update start, finish and snapshot age alongside separate window and drain counts.
3. After separate admission, test one factor with an observer control and four passing A/A pairs per variant under the existing ±5% six-metric rule. For a confirmed frame class, verify that the targeted diagnostic policy moves the ACK, later byte delivery and exceedance counts, then repeat without marks. Check C1 and continuous C4 at 128 B and 4 KiB. Queueing and ReadIndex changes require separate trials that preserve HC/2 order and the read barrier.

The independent replay passed 46 H5/H6 tests, 46 earlier H4 tests and 14 additional negative checks. The reviewer and coordinator accepted the offline evidence. Three verified preservation archives contain 233 files totaling 664,518,628 bytes. The archive inventory SHA-256 is `d6061ba96402f627c968b1dcc44695380032321a1c17f6c3ca7a15fb015d23de`. This stage added no product changes or measurements and issued no qualification or owner GET A/B authorization. OD‑7 remains `closure=open`. [Verification](od7-h5-h6-155/verification.json) · [Archive inventory](od7-h5-h6-155/archive-sha256.txt) · [Next steps](od7-h3-fixture-and-h2-process-plan.md#h5-h6-next) · [Replay](od7-h5-h6-155/README.md)

<a id="h5-h6-ax42"></a>
## 156. Stock-socket instrumentation for H5 and H6 on AX42

### 156.1 Scope and immutable inputs

The owner authorized diagnostic observations under [§6.1.1](od7-h3-fixture-and-h2-process-plan.md#h5-h6-next). The closed H4 roster and all earlier outcomes remain unchanged. Protocol SHA-256 `887481aa1357aa5300770a904f5a26df1fde087510ccdc54d2496d2ded90e302` fixes the order before measurement. Each row starts three new processes on the same host, uses a private loopback network, keeps the journal on ext4 and places evidence on tmpfs. The kernel reported 99,968 ns of configured delay per direction on the member ports. Public HC/2 traffic has no added delay. Socket settings, placement, readiness, the read barrier, ADR-0024 and the latency budget are unchanged.

Each pair compares A with B under the same generator. A has H4 markers off, B has them on. A plain launch disables the additional observers. The instrumented launch needs continuous TLS and transport metadata on both arms so that each byte range has an origin. H6 stage markers follow the B gate. The within-pair contrast therefore measures the incremental markers. Comparing matching arms across launches also includes process restart and any role change. Neither comparison is a causal test or a four-pair A/A admission.

The unchanged H4 source-06 build verified 1,028 source files. Diagnostic builds 01 and 02 failed on the SHA-256 formatter in the fixture, before any workload. Build 03 used the project's hex encoder and verified 1,707 files against input lock `809a62f740e015145ab549c7c020eae6a6aa576ccd188fa93fc772d666acf17f`. The two executable digests are `cd670e71b8f848a2a26d794a07860ee9684c10094d43639536ee8921397e6d3f` (server) and `5da8fd0186ba2a5a438f2862be7019a0296ced2aad5a9056fbb885e2636cb569` (harness). The locked Rust 1.94.0 build used private copies of the dependencies. All build logs, including both failures, were retrieved and verified.

### 156.2 Calibration

Scope `od7-156-01` stopped before the first block. The observer announced readiness on the second line of stderr and the controller checked only the first line. The exported 26 files preserve the refusal. Scope `od7-156-02` read the complete readiness message, ignored blank text separators and used the same binaries. Its Linux ABBA calibration completed 4,096 measured GETs plus 271 warmup operations per block. The export independently matched 82 file digests. The loopback observer accounted for 78,755 directional TCP records, zero kernel drops and zero unparsed records. The widest observed realtime-to-monotonic bridge was 990 ns. These timestamps locate traffic at the loopback observation point. They do not measure arrival in the receiving socket queue.

The maximum observed ext4 growth was 3,280,896 bytes. Scaling by 24 gives 78,741,504 bytes against a 128 MiB peak allowance plus a 32 MiB drain reserve and a 64 MiB free-space floor. The six-run local forecast including compressed transfers was 10,107,500,832 bytes with 17,977,057,280 free. The first calibration remains a technical stop. Neither calibration supplies samples for the six full observations.

### 156.3 Original observations and sensor checks

All six rows completed 98,304 measured GETs each. The six metrics are the nearest-rank p99 from schedule and SDK entry to primary reply for all owners and each physical follower within a pair. The table gives the two all-owner metrics in nanoseconds. The last column counts individual within-pair checks with positive A and `20 × abs(B − A) ≤ A` before rounding. This tally does not grant A/A admission.

| Registered row | Generator | Additional observers | Schedule A | Schedule B | SDK A | SDK B | Within 5% |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |
| 1 | C1 | Off | 887,965 | 914,844 | 868,165 | 895,855 | 4/6 |
| 2 | C1 | On | 990,673 | 1,009,942 | 962,353 | 985,682 | 6/6 |
| 3 | Linux | On, TCP incomplete | 9,283,932 | 9,284,804 | 9,214,198 | 9,215,068 | 6/6 |
| 4 | Linux | Off | 5,842,474 | 5,832,638 | 5,773,828 | 5,763,229 | 6/6 |
| 5 | Tokio | Off | 7,310,136 | 7,344,130 | 6,722,002 | 6,726,541 | 6/6 |
| 6 | Tokio | On, TCP incomplete | 7,578,354 | 7,915,072 | 7,111,145 | 7,238,343 | 6/6 |

Both failures in row 1 were on physical follower slot 0. Its schedule p99 moved from 920,224 to 968,763 ns and its SDK p99 from 902,144 to 949,353 ns. This result is retained without a repeat. The two C1 launches changed leader and 198 of 271 physical partition owners. The two Linux launches kept the leader but changed 179 owners. The same seed and partition cycle did not freeze the mapping across process restarts. The observed difference between launches cannot isolate the cost of the continuous observers.

### 156.4 Clock rejection and separate technical registration

The original loopback records are complete at the capture point. The realtime-to-monotonic conversion rejected 435 of 1,411,941 records in Linux block 4 (70 public, 365 member) and 525 of 1,416,913 in Tokio block 7 (74 public, 451 member). The 10 µs maximum was enforced on every packet. Both TCP analyses stop. The original measurements retain their native timings, application stages and independently bracketed ReadIndex records. An absent normalized packet cannot establish absence of an ACK.

A second protocol, SHA-256 `9ebcbc7f0ffe4754f73528913ebe0698bbaf0af8c690b73f0a1fb90071e06af8`, preregistered a separate recovery of Linux and a conditional Tokio recovery if its first capture had incomplete timestamps. Every 10 ms the sampler saves five consecutive clock readings and selects the narrowest bracket, with the earliest breaking a tie. The 10 µs width and 100 ms maximum gap still apply. The sampler preserves all five readings and the selected index. The same application binaries completed a fresh short Linux calibration with 80,742 usable TCP records and a widest bridge of 190 ns. No recovered result replaces an original row.

### 156.5 Recovered clocks, complete request prefixes and H5

The registry records 11 attempts and 794,624 measured GETs. One calibration stopped with zero GETs, two calibrations ran 4,096 each, six original observations ran 98,304 each, and two separately registered technical recoveries ran 98,304 each. The two original TCP technical stops are included in those six observations. The Linux and Tokio recoveries reused both build-03 ELFs and retained all 1,417,149 and 1,422,315 TCP records, respectively. Both had zero rejected clock conversions and zero observed drops, with widest accepted bridges of 300 and 280 ns. Both recoveries had 6/6 within-pair p99 checks and zero GET refusals. The original TCP failures still stand. [Attempt registry](od7-h5-h6-156/ax42-registry.json) · [Retained inputs and recovery protocol](od7-h5-h6-156/README.md)

| Technical recovery | Schedule A/B p99, ns | SDK A/B p99, ns |
| --- | ---: | ---: |
| Linux | 8,121,997 / 8,122,895 | 8,052,208 / 8,053,899 |
| Tokio | 7,845,872 / 7,888,325 | 7,154,364 / 7,244,553 |

The first TCP replay discarded the pending range when it saw an out-of-order segment ahead of the observed prefix. This omitted the covering-request witness for 34,761 Linux and 95,349 Tokio GETs across the two recovery pairs. The corrected reassembly keeps the observed ranges and records both the first packet covering the terminal byte and the point by which the complete prefix was present. Those boundaries differ for 3 Linux and 94 Tokio requests, including 2 in the Tokio tail. Independent reconstruction verified both request and reply ranges and the class counts. True gaps, shared TLS records and inconsistent ACK bounds still limit attribution. [Independent verification](od7-h5-h6-156/verification.md)

For each arm the schedule-to-reply tail consists of the 491 GETs after rank 48,661 of 49,152. The strict sequence requires the end of the current reply's positive write and the actual next poll in the same block and connection generation to precede an ACK covering previous reply DATA. The packet carrying that ACK contains the complete successor-request ciphertext range and precedes the first terminal packet of the current reply. For every strict ID, the lower bound on write completion to ACK exceeds half of schedule-to-reply time.

| Tail observations | Linux A | Linux B | Tokio A | Tokio B | C1 A | C1 B |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Fully resolved transfer | 491 | 491 | 420 | 396 | 491 | 491 |
| Previous reply DATA outstanding | 488 | 486 | 277 | 275 | 0 | 0 |
| Standalone WINDOW_UPDATE outstanding | 0 | 0 | 0 | 0 | 20 | 18 |
| No preceding bytes outstanding | 0 | 0 | 0 | 0 | 470 | 471 |
| Mixed DATA and WINDOW_UPDATE | 0 | 0 | 0 | 1 | 0 | 0 |
| Outstanding class unresolved | 3 | 5 | 214 | 215 | 1 | 2 |
| Strict DATA ACK carrying the full successor request | 474 | 470 | 169 | 150 | 0 | 0 |

| Median bounds on strict IDs, µs | Linux A | Linux B | Tokio A | Tokio B |
| --- | ---: | ---: | ---: | ---: |
| Positive write completed → covering prior ACK | 7,613.586–7,613.686 | 7,595.527–7,595.627 | 6,679.243–6,679.313 | 6,735.231–6,735.311 |
| Actual successor poll → covering prior ACK | 13.310–13.409 | 13.629–13.740 | 13.800–13.920 | 13.830–13.920 |
| Covering prior ACK → terminal reply TX | 5.950–6.150 | 6.011–6.220 | 7.020–7.260 | 6.620–6.820 |
| Actual successor poll → terminal reply TX | 19.370–19.460 | 19.770–19.870 | 20.920–21.000 | 21.460–21.571 |

Across the full recovery arms, transfers remained unresolved for 34/19 Linux and 7,048/7,685 Tokio GETs, predominantly because a TLS record carried several requests. Outstanding class is a separate determination about earlier bytes and remained unresolved for 493/521 Linux and 7,981/8,362 Tokio GETs. The strict counts describe the observed stock-socket sequence and leave the effect of an intervention open. C1 standalone WINDOW_UPDATE is a separate frame class. In the descriptive schedule-to-reply cohort above 7 ms, it accounts for 20/21 A and 18/20 B GETs. No GET in either cohort has a near successor poll. The median lower bound from completed positive write to covering ACK is 39.945/39.841 ms. The median upper bound from that ACK to terminal reply TX is 6.180/7.240 µs. [Per-ID result digests and summaries](od7-h5-h6-156/summary-data.json)

### 156.6 Physical owners, schedule gaps and actual order

No physical owner drift was seen within a pair. Across plain and instrumented launches, 198, 179 and 202 of the 271 partitions changed owners for C1, Linux and Tokio. The respective leader slots changed from 1 to 2, 0 to 0 and 0 to 2. For the original instrumented Linux observation, planned same-owner steps of 16–18 accounted for 479/476 tail GETs. The plain Linux plan had a maximum step of 12 and the recovery plan a maximum of 15. The corresponding instrumented/plain/recovery maxima for Tokio were 22/15/14. For strict Tokio IDs in the recovery, the actual successor matched the next planned same-owner ID in 168/169 and 148/150 cases. The plan describes spacing opportunities, and the recovered poll order establishes the sequence for a particular connection. A single restart or seed cannot isolate observer cost. [Owner gap inventory](od7-h5-h6-156/owner-gaps.json) · [Independent schedule and TCP replay](od7-h5-h6-156/verification.md)

### 156.7 Incoming-frame readiness, ReadIndex and reverse I/O

The application replay of the original Linux and Tokio observations reads no TCP clock bridge. The request message was complete at the h2 queue observation before the preceding measured dispatch ended in 12,411/12,612 Linux GETs and 16,482/16,648 Tokio GETs across the full A/B arms of 49,152 each. In the 491-ID tails the corresponding counts are 5/6 and 178/180. The same-ID interval from reply poll to decode exceeds half of schedule-to-reply in 491/491 Linux and 490/491 Tokio tail GETs in A/B order. Median shares are 91.402%/91.166% for Linux and 88.921%/88.464% for Tokio. The readiness mark is taken after DATA enters the h2 queue and before notification, independently of the application's next receive poll. It establishes readiness at that point. The time before that mark, including the instant the bytes reached the socket queue, remains unpartitioned when readiness follows the preceding dispatch. [Application-only results](od7-h5-h6-156/summary-data.json)

Independent H6 replay joined 249,856 B-arm paths: 49,152 in each of five instrumented full observations and 2,048 in each successful calibration. Each path is linked by block, physical slot, generation, correlation, term and exact ReadIndex context. The calibrated upper endpoint precedes drain completion and OFF. Original C1, Linux and Tokio leave at least 72.637, 115.814 and 110.944 ms to OFF. The recoveries leave 113.811 and 108.039 ms. A later change guards health publication at the OFF boundary and has local coverage only. Build 03 remains the measured build. [Independent verification](od7-h5-h6-156/verification.md) · [Frozen source comparison](od7-h5-h6-156/source-comparison.json)

In C1, followers own 455/491 of the tail. Owner-or-leader health overlaps occur in 110/491 tail GETs and 194/49,152 across all of B, with the tail included in the latter denominator. Overlap is an association. Median ReadIndex is 908.184 and 900.185 µs at follower slots 0 and 1. Its median same-owner/block excess over the middle controls is +239.861 and +225.046 µs. The leader excess is +45.914 µs. Both the leader stretch to decisive ACK and the HTTP return stretch increase in the tail. Replacing the complete ReadIndex duration on the same IDs with a matched control median leaves 723/1,058 historical exceedances at 877 µs and 313/393 at 888 µs for schedule-to-reply/done. The observed counts were 6,583/7,493 and 4,203/4,804. At 888 µs, replacing only the leader interval to decisive ACK leaves 2,717/3,206. Replacing the full reverse HTTP interval leaves 2,894–2,941/3,429–3,495. These substitutions use a fixed trace and the historical allowance of 491. The paced arms retain large residuals after the full-duration substitution. [ReadIndex and sensitivity replay](od7-h5-h6-156/summary-data.json)

Raft can advance earlier ReadIndex contexts in the same quorum ACK's batch. An earlier context therefore may be resolved by the ACK observed for the later context. The original C1, Linux and Tokio B arms contain 4, 87 and 458 such paths, with 1, 0 and 5 in their tails. The Linux and Tokio recoveries contain 69 and 459, with 0 and 4 in their tails. The joins preserve both context identities and the recorded advancement. Of the 455 C1 follower tail paths, 368 have a unique candidate for the reverse userspace read. The recovered Linux and Tokio counts are 196/346 and 334/389. These joins establish compatibility with the recorded I/O sequence for those subgroups. The loopback stamp measures observation at loopback, and unresolved reads and the exact instant of socket-queue arrival remain outside coverage. [H6 and I/O checks](od7-h5-h6-156/verification.md)

### 156.8 Resource limits and decision

Window user-plus-system CPU ticks for the generator and three servers were 3,038/3,156 (C1 plain), 3,456/3,636 (C1 instrumented), 3,379/3,531 (Linux instrumented), 3,034/3,128 (Linux plain), 3,076/3,186 (Tokio plain) and 3,439/3,625 (Tokio instrumented) in A/B order. The recovery totals were 3,378/3,532 and 3,416/3,573. These process totals exclude the observers. For plain runs, matched TID coverage separates warmup from combined window plus drain. Window and drain TID values separately are unavailable there. Process restarts and the role and owner differences limit attribution of CPU changes to instrumentation. [CPU and coverage](od7-h5-h6-156/cpu.json)

The reviewer and coordinator accepted §156 for diagnosis. Dependent owner GET A/B remains **BLOCKED**. The C1 plain 4/6 outcome, the two original TCP clock stops, coverage limits and the change in owner mapping are retained. The independent review found no same-generation poll-timestamp tie in the seven checked runs. The local follow-up is recorded in the review. The verified exports, rejected attempts, failed builds, decoder correction, technical recoveries and closeout are preserved. Cleanup rechecked 15 export receipts, kept the host loopback qdisc and supervisor intact, and left zero fixture processes. [Review](od7-h5-h6-156/review.md) · [Cleanup receipt](od7-h5-h6-156/cleanup.json) · [Evidence and reproduction](od7-h5-h6-156/README.md)

[§6.1.2](od7-h3-fixture-and-h2-process-plan.md#h5-h6-control) sets the next admission criteria for a separately registered control. It requires reproducible physical placement and request order, measured sensor impact and 4/4 A/A within the existing tolerance for every candidate variant. The DATA, C1 WINDOW_UPDATE and C1 ReadIndex questions require separate decisions. Continuous C4 checks precede any product decision. Qualification remains separate and OD‑7 retains `closure=open`.

<a id="od7-closure-response-157"></a>
### 157. Response to the closure plan addendum (section 11)

**16 December 2026. Decision after offline review.** Retire the proposed stock-socket frame census and the repeat of the failed generator comparison. The ACK-dependent delay of small public replies is sufficiently established to choose a socket-policy candidate. Its size depends on the actual connection sequence. **Reject a universal 573 µs/slot law. C1 remains unscored.** The policy choice belongs to the owner. No product change, new workload, qualification or repository publication took place. [Owner's addendum](od7-release-closure-plan.md#111-итог) · [Offline results](od7-local-157/replay.json) · [Next steps](#od7-157-order)

#### 157.1 Findings on the nine claims

| Claim | Verdict | Reason and evidence |
| --- | --- | --- |
| 11.1 | changed | §§90–91 establish the ordinary DATA hold and a successful intervention for the historical profile. [Q9](#od7-157-tail) finds 48 payload-free releases and five tails where even the entire post-poll interval is a minority. An end-to-end result remains useful for users, but cannot isolate server headroom. The alleged universal 11–13% residual and a causal shift of the body are unproved. |
| 11.2 | changed | The four strict counts and timings reproduce in the recovered series. The delivery shares come from different, original observations. An ACK can release several queued replies. The outstanding-byte class and the current transfer have different coverage. The claim about aggregate p99.9 is rejected by the observed ranks. [Q7 and Q9](#od7-157-tail) |
| 11.3 | rejected | The five ratios are descriptive. A maximum gap is not a p99 predictor. The pooled long-tail slope is 111.97 µs/slot, with large generator dependence. There is no controlled estimate of a four- or five-fold H3.2 effect. Keep uniform partition coverage. [Q8](#od7-157-regression) |
| 11.4 | rejected | The prediction that stability is impossible fails. The #27 identities and owner counts reproduce, using SDK times for #27. The ACK race is plausible there, not observed directly. Different launches confound instrumentation, placement and timing. Stable controls exist in §§88.6, 89 and [§154 replay](od7-local-157/replay.json). Retire those repeats for lack of decision value. |
| 11.5 | changed | The historical interventions have different cohorts. The common 0.97–1.02 ms range for §§92–118 and repository-wide NODELAY exclusivity are rejected. The two public HC/2 paths match the addendum. [Historical audit](#od7-157-history) |
| 11.6 | changed | Freeze a shipped policy before interpreting the cells. Stock results still measure that client and server combination. The mutation families remain hypotheses with different response shapes. A fixture-only override cannot represent the release. [Q12](#od7-157-mutations) |
| 11.7 | changed | §91.6 paired excess and §156.7 C1 follower costs reproduce. No matching absolute allowance exists for §156. Two RTTs are the contract's hop model. They do not measure the processing residual of a new paced run. [Q14](#od7-157-budget) |
| 11.8 | changed | Early readiness establishes overlap in the original series. Recovery counts change substantially, including on Linux. Neither a shift of the body nor irrelevance at p99 follows from overlap alone. Defer I7. [Queue replay](#od7-157-queue) |
| 11.9 | agreed | Withdraw the claimed 750 ms stall, the 3–4× server shortfall and a dominant serial-dispatch diagnosis. Health overlaps are real. No periodic causal effect or measured server-only deficit follows. Retain the timing exceptions in [Q9](#od7-157-tail). |

**Evidence boundary.** The local checks covered seven §154 ZIPs (2,529 files), three §155 ZIPs (233 files) and four §156 archives (1,282 files, 23 summary inputs). The native GET replay checked transfer, export, plan and block digests, placement, IDs, value hashes and rank boundaries. §155 is a reanalysis of §154. The two failed TCP clock joins in §156 (435 and 525 rejected records) remain failed. Their application evidence is usable. The technical repeats have their own denominators. No old score was replaced.

The [machine-readable replay](od7-local-157/replay.json) includes arm fits, clock-qualified counts, the five IDs, mutation controls, per-attempt budget inputs and historical digests. The [local replay archive](../../../../../od7-diagnostics-preserved/section-157-offline-20261216/replay-157.zip) includes the method, offline readers, extraction receipts and per-ID derived evidence. All 55 entries in its internal manifest were read back and checked. ZIP SHA-256 is `386341049e1b0a7fa5bf1fd06060063452dacd61364a55e8959a2711f3e83689`. It requires the separately preserved inputs. Earlier series have uneven local coverage. In particular, §90–91 were checked against the sealed summaries and available sources, without a new replay of the missing raw packet ledgers.

<a id="od7-157-history"></a>
#### 157.2 Historical controls and the current code — Q7 and Q10

**Q7. Yes for choosing a candidate.** §86 separated the last byte from application work. §90 located 6,032 holds in 12,288 sampled GETs, including 123/123 near p99. The releasing segment acknowledged the previous Value and carried the next GET. §91 intervened on client ACK timing with public NODELAY off. Across 6,144 sampled GETs per arm, holds went from 2,665 to zero, near-rank counts from 70/70 to 0/60. The ACK of the target itself is a later event. This supports Nagle interacting with delayed ACK in that configuration. §156 supplies timing and byte order on H3.2, without a new randomized policy comparison or a direct observation of the kernel branch. More stock frame classification is unnecessary for R7.

| Evidence | Recheck and qualification |
| --- | --- |
| §§15–27, public NODELAY | §§18–19 distinguish drained C8 (−91.015% to −90.702%) from continuous C8 (+5.9705% to +9.0948%). The 30–50 ms counts fell from 3,999 and 255 respectively to zero. The intervening placement and admission work matters. At 3,800/s with isolated reactors, §27 gives SDK p99 832.966–848.656 → 394.983–440.722 µs and worst A/A 0.464%. No general safety conclusion follows. |
| §81, standalone WINDOW_UPDATE | For the guarded follower-0 cohort of 196,608 per C1 arm, reads over 40 ms fell 48 → 0. In 16/48 treated events the ACK already preceded the call. C4 retained 22 of 67 long events. p99 moved both ways. This was a separate trigger. |
| §§86–89, NODELAY and timing | §87 gives −21.755% to −22.024% over all blocks, consistent with the rounded table. The prespecified unmarked result was −21.584% to −22.422%. Continuous C4 rose 4.218–7.466%, exceeding 5% in three of four clusters. Later stable controls do not undo that regression. |
| §§90–91, ordinary Value | Unmarked paced p99 improved 46.28–47.94% in 4/4. The aggregate across marked and unmarked blocks improved 46.18–47.45%. Continuous C4 ranged from −0.20% to +2.40%, increasing in three pairs. This admits the historical candidate for further study. |
| §§92–104, same ACK policy and different placement | §§92–99 gave 978.644–1,019.171 µs, §100 gave 918.468–932.101. In §101 all-owner scheduled p99 with shared reactors was 2,462.430–3,227.505 with 0/4 A/A. Dedicated reactors yielded 918.712–929.558 with 4/4. Rechecking 384 raw blocks across §§102–104 confirmed QUICKACK. §§102 and 103 gave 2,171.322–3,174.259 and 2,168.438–2,973.620. In §104 different warmups with the same measured mask gave 2,494.592–3,027.680 versus 909.644–914.753. |
| §§105–118 | After separate warmups §105 hard pinning changed p99 by −0.25% to +0.30%. §§105–111 and 113–117 span 897.144–931.918 µs in the checked read series. §112 reuses §111. §118 read p99 was 901.132–911.737 µs, mixed A/A 2,370.831–4,120.201. GET treatment says nothing about a QUICKACK call on a PUT reply. |

**Q10. Why §91 stopped.** [The original decision](#916-per-id-tcp-evidence-and-release-decision) recommended a Linux Rust-client candidate. The historical comparison passed its own regression test and missed its own absolute reference in every pair. The source kit used diagnostic hooks and a fixed connection registry. The SDK has no equivalent binding, reconnect lifetime, failure contract or standalone-control hook. The two interventions were never qualified together. These are engineering and evidence gaps. No recorded owner rejection of the idea was found.

| §91 paced B, µs | Scheduled p99, all blocks | Historical allowance | Paired excess | Excess |
| --- | ---: | ---: | ---: | ---: |
| 1 | 993.262 | 890.750 | 102.512 | 11.51% |
| 2 | 1,001.498 | 888.970 | 112.528 | 12.66% |
| 3 | 983.581 | 884.870 | 98.711 | 11.16% |
| 4 | 978.909 | 884.570 | 94.339 | 10.66% |

The upper percentage rounds to 12.7% at one decimal. The unmarked primary yields 973.007–995.149 µs, 10.00–11.94% over the paired references. Keep both definitions separate from a new saturation-derived `util_50`.

The current [public listener](../../../../crates/hydracache-server/src/hc2.rs#L1457) supplies a `TcpListenerStream` to `serve_with_incoming_shutdown` without an explicit accepted-socket NODELAY setting. The standard [SDK connection and response loop](../../../../crates/hydracache-client-hc2/src/grpc.rs#L102) uses `Endpoint::connect()` and exposes no socket handle there. The product tree contains no QUICKACK call. Commit `236eea4d5` concerns the [cluster acceptor](../../../../crates/hydracache-server/src/grid_host.rs#L618). [Redis TCP](../../../../crates/hydracache-server/src/redis_tcp.rs#L346) also uses NODELAY. Source inspection alone cannot read a live socket option.

<a id="od7-157-regression"></a>
#### 157.3 I4 and Q8 — how well does the slot model fit?

For each measured paced owner GET, use the actual plan for its launch. The key is run, block and ID. Verify partition, owner, endpoint and connection generation where observed. Define `k` as the forward distance to the next scheduled ID on that endpoint **within the block**. No wrap, imputation or cross-generation match. The period is `T = 1,000,000 / 1,745.185762579507 = 573.0049038 µs`. Fit `y = a + b k` by least squares with an intercept and equal weight per ID, where `y` is schedule to primary SDK reply in µs. RMSE is the square root of mean squared residual. The observations share launches and schedules. These are descriptive fits, without an independence assumption for inference.

The 10 long §154 pairs (eight A/A and two observation pairs) contribute 983,040 unique measured GETs. Four original and two recovery paced §156 pairs contribute 589,824. Exclude C1, no-ops, warmup and zero-issue stops. Each long arm has 49,152 IDs and 491 strictly above nearest rank 48,661, without a boundary tie. Three short calibration pairs add 12,288 GETs with 120 tails selected within their own arms. [Arm-level fits and strata](od7-local-157/replay.json)

| Population | IDs | Finite k | a, µs | b, µs/slot | RMSE, µs | R² |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| All measured, including calibrations | 1,585,152 | 1,584,732 | 870.61 | 477.32 | 928.24 | 0.6147 |
| All tails, including calibrations | 15,832 | 15,424 | 7,450.55 | **111.77** | 2,096.46 | 0.0631 |
| Long runs, all IDs | 1,572,864 | 1,572,480 | 872.08 | 477.91 | 926.45 | 0.6162 |
| Long tails, pooled | 15,712 | 15,336 | 7,448.25 | **111.97** | 2,080.87 | 0.0640 |
| Long tails, Linux | 7,856 | 7,672 | 670.90 | **537.49** | 388.66 | 0.9411 |
| Long tails, Tokio | 7,856 | 7,664 | 8,592.21 | **39.21** | 2,572.85 | 0.0072 |
| Long tails, §154 only | 9,820 | 9,587 | 7,344.73 | 117.35 | 1,732.96 | 0.1020 |
| Long tails, §156 only | 5,892 | 5,749 | 7,652.49 | 100.85 | 2,556.16 | 0.0326 |

With calibration included, the tail slopes by generator are 523.44 (Linux) and 39.48 (Tokio). Without selecting tails the two long-run slopes are 511.10 and 437.86. For the unadjusted prediction `kT`, long-tail median/p95 absolute error is 109.67/126.27 µs on Linux and 991.69/8,378.45 µs on Tokio. Tail truncation, different ranges of k and actual burst order matter.

For a matching successor, `y = kT + (next start − next scheduled) + (current reply − next start)` up to schedule rounding. The duration from server write return to the ACK also excludes work done before write return. Restricting to the planned successor being the actual next SDK entry and a reply 0–100 µs after it gives Linux 7,608 IDs, slope 572.13, RMSE 53.96, R² 0.9989. Tokio gives 5,497 IDs, 526.30, 506.40 and 0.8813. This selection favors agreement by construction. A separate strict byte-defined subset in §156 gives 517.60 over 944 Linux IDs (k 11–15, RMSE 123.11) and 124.74 over 319 Tokio IDs (k 11–14, RMSE 352.06). Neither a large slope nor a small one alone diagnoses the socket.

| Check on table 11.3 | Recovered gap information | Scheduled p99, µs | p99 / T |
| --- | --- | ---: | ---: |
| §91 unmarked A | Historical rotation, every third slot | 1,852.455–1,869.017 | 3.233–3.262 |
| §156 Linux plain, 02.4 | Maximum 12 | 5,832.638–5,842.474 | 10.18–10.20 |
| §155 marked Linux B, counted once in §154 | 343 at 13, 136 at 15, 12 terminal | 7,554.211 | 13.18 |
| §156 Linux recovery, 03.1 | Maximum 15 | 8,121.997–8,122.895 | 14.17–14.18 |
| §156 Linux instrumented, 02.3 | 479/476 at 16–18 | 9,283.932–9,284.804 | 16.20 |

**Within and across launches.** In §154 Linux #27 the 7 ms cut gives 485/496 IDs, with 27 A-only and 38 B-only. All 65 discordant IDs have k=15, 64 on partition 103. Relative to the next same-endpoint SDK start, the slow **SDK reply** was +28.650 to +55.780 µs and the fast reply −8,218.216 to −7,875.762 µs. These are not packet timestamps. Scheduled p99 moved 6,426.937 → 7,516.186 µs and SDK p99 6,370.991 → 7,449.618. Tokio #21 failed follower-0 SDK p99 at 7,968.162 → 8,377.225 µs. The #27 pattern does not resolve #21.

The [placement comparison](od7-h5-h6-156/owner-gaps.json) gives 198/179/202 changed primaries of 271 for C1/Linux/Tokio across plain and instrumented launches. Leader slots changed 1→2, 0→0, 0→2. No within-pair drift was found. Changing observers and mapping together prevents a causal attribution of 5.84 versus 9.28 ms. The historical rotation and H3.2 also differ in more than one factor.

<a id="od7-157-tail"></a>
#### 157.4 Q9 — which tails remain unexplained?

**No direct counterexample to an ACK-dependent delay was found among 1,964 long paced tails with usable packet evidence.** The other 13,748 long tails have no equivalent wire test. We cannot report zero unexplained across all launches. The stronger claims that every release carries the next GET and that the hold alone dominates every tail both fail.

| Recovered long observations, per 491 tails | Linux A | Linux B | Tokio A | Tokio B |
| --- | ---: | ---: | ---: | ---: |
| §156 previous reply DATA outstanding | 488 | 486 | 277 | 275 |
| Unresolved outstanding class | 3 | 5 | 214 | 215 |
| Mixed DATA and WINDOW_UPDATE | 0 | 0 | 0 | 1 |
| Unresolved transfer of current invocation | 0 | 0 | 71 | 95 |
| ACK of previous DATA with full next request | 474 | 470 | 169 | 150 |
| Strict median write return → ACK, lower bound, µs | 7,613.586 | 7,595.527 | 6,679.243 | 6,735.231 |
| Strict median ACK → terminal TX bounds, µs | 5.950–6.150 | 6.011–6.220 | 7.020–7.260 | 6.620–6.820 |
| ACK without payload | 12 | 12 | 12 | 12 |

**Byte test.** Rejoin the corrected [§156.5 prefixes](#1565-recovered-clocks-complete-request-prefixes-and-h5) to raw directions, sequence numbers and clock intervals. Locate the packet carrying the current response's last byte. In every case the preceding transmitted server prefix ends at this packet's start. The first cumulative reverse ACK reaching that exact end follows positive write completion and precedes this packet by 3.58–18.71 µs. The newly checked outstanding transmitted spans map to DATA. In 102 cases (6 Linux, 96 Tokio) the ACK covering the **whole earlier written range** followed transmission because its unsent suffix went out with the current reply. Those ranges had multiple frames, including one mixed range. In two Tokio cases the preceding packet had yet to leave at write entry. The observation establishes the later ordering, without asserting a particular state at entry.

Of 1,964 releases, 1,916 carried bytes. The exact complete-successor criterion holds for 1,263. Another 653 have payload without that proof. The remaining 48 have pure ACKs at block ends with no later measured poll, 24 per generator, eight per physical member per generator (leader 0 and followers 1 and 2). They are consistent with timer release. The 701 outside the strict definition cannot all be called unexplained. A shared record can limit attribution, but an unresolved outstanding range alone does not identify a shared TLS record. The write-to-ACK lower bound exceeds half of end-to-end time for **1,960/1,964** (979 Linux, 981 Tokio).

**Majority test across launches.** For the 5,892 distinct long tails with application timing, use exact H5 events where available and the causal bounds of §155 for H4-only events. The entire server reply poll → client decode interval exceeds half the latency in 5,887. For **five** it cannot explain a majority. The other 9,820 lack this bound. All five are followers, ready while the preceding dispatch was active. The next poll already occurred by response poll. These rows overlap the packet counts above.

| Series, arm | Block / ID | Slot / partition | Ready → dispatch, µs | Reply poll → decode, µs | Total, µs | Prior range |
| --- | --- | --- | ---: | ---: | ---: | --- |
| 02.6 Tokio A | 0 / 11176 | 0 / 73 | 1,991.835 | 3,886.042 | 8,386.738 | TCP clock rejected |
| 03.1 Linux B | 1 / 9922 | 1 / 232 | 2,552.975 | 4,529.271 | 9,292.785 | Previous DATA |
| 03.1 Linux B | 1 / 9923 | 1 / 263 | 3,300.492 | 3,614.026 | 8,713.941 | Unresolved, queued suffix |
| 03.1 Linux B | 7 / 1691 | 2 / 73 | 3,263.082 | 3,925.471 | 8,149.997 | Unresolved |
| 03.2 Tokio A | 6 / 5431 | 1 / 185 | 3,206.044 | 3,575.417 | 8,286.233 | Unresolved |

Four still have the ACK → TX order. The fifth has application timing only. The evidence supports a queue contribution and cannot establish absence of a hold.

**Timing screens, not additional failures.** Of 15,712, 376 lack a planned successor (184 Linux, 192 Tokio, 120 leaders and 256 followers). Also 376 have no later SDK entry on that endpoint, with 374 IDs common to the two sets. The planned-terminal group spans 40.134–45.772 ms. Among IDs with a later SDK entry, 2,136 replies arrive over 100 µs after that start (64 Linux, 2,072 Tokio, 692 leaders and 1,444 followers, physical slots 370/868/898). Of these, 2,134 have finite k (64 Linux and 2,070 Tokio). Reordered and batched starts defeat the simple proximity screen. Even with finite k, 29 Tokio tails exceed 20 ms. Including calibrations gives 408 missing k and 2,155 late by that screen. No such proxy substitutes for the ACK join.

**Short calibration cross-check.** The two §156 Linux calibrations supply 40 tails each. All 80 have the same ordering on the transmitted DATA prefix, with more than half of total time between write return and ACK. They add 10 and 12 pure ACKs respectively, including five at leaders and 17 at followers in total. Two earlier writes in the second calibration had a co-sent suffix. No complete-successor classification is assigned to these older calibration ledgers. The 40 §154 calibration tails have application timing only. With calibration included the broad wire check therefore has **0 contradictions in 2,044**, 70 pure ACKs, and 13,788 of 15,832 tails without equivalent packet proof. All 120 calibration tails pass the application majority test, leaving the same five exceptions among 6,012 observable tails.

<a id="od7-157-queue"></a>
#### 157.5 Queue, C1 and follower evidence

In the **original** 02.3 and 02.6 instrumented application ledgers, median reply-poll-to-decode shares were 91.402/91.166% for Linux and 88.921/88.464% for Tokio. Counts above half were 491/491 and 490/491 respectively in A/B order, out of 491 each. These percentages cannot be paired per ID with the recovered strict TCP counts. [Original and recovered observations](od7-h5-h6-156/summary-data.json)

| Ready before prior dispatch completed | Original A/B, each of 49,152 | Original tails A/B, each of 491 | Recovery tails A/B, each of 491 |
| --- | ---: | ---: | ---: |
| Linux | 12,411/12,612 (25.25/25.66%) | 5/6 | 189/191 |
| Tokio | 16,482/16,648 (33.53/33.87%) | 178/180 | 107/130 |

The h2 queue marker establishes a complete message by that time. A later marker cannot date the first socket arrival. This is exposure to serial dispatch. A change to latency quantiles requires an intervention. Keep stream order and mutation barriers.

In C1, 21/20 instrumented GETs exceeded 7 ms. Standalone WINDOW_UPDATE accounts for 20/18. All 38 corresponding ACKs carried no payload. Median lower bounds from write completion to ACK were 39.945/39.841 ms, median upper bounds from ACK to TX 6.180/7.240 µs. A timer is consistent with the wait, without establishing a universal Linux minimum. At 49,152 observations, p99.9 is rank 49,103 with 49 observations above that rank. Plain A/B p99.9 was 1.607/1.658 ms, instrumented 2.532/3.142 ms. The latter p99.99 reached 41.680/41.192 ms. Track event counts as well as percentiles.

For instrumented C1 B, the same-owner and same-block [ReadIndex join](#1567-incoming-frame-readiness-readindex-and-reverse-io) gives 222 and 233 follower tails at slots 0 and 1, 36 leader tails at slot 2. Median ReadIndex and median excess over matched middle reads in µs were 908.184 (+239.861), 900.185 (+225.046) and 383.793 (+45.914). Both the leader interval to decisive ACK and the HTTP return grow. Health overlaps occurred in 110/491 tails and 194/49,152 overall, including those tails. At the historical 888 µs cut, full ReadIndex substitution leaves 313/393 schedule-to-reply/done exceedances from 4,203/4,804. Substituting only the leader interval leaves 2,717/3,206, and only reverse HTTP leaves 2,894–2,941/3,429–3,495. This is sensitivity on a fixed trace. It supports a C1 investigation and cannot establish the remaining paced cost under a new policy.

<a id="od7-157-mutations"></a>
#### 157.6 I4 and Q12 — write, conditional and bulk

**No mutation cell has the byte-level proof required to confirm or exclude this hold.** The most exposed candidates are the eight paced cells each for `write` (PUT/DELETE) and `conditional` (CAS/remove-if-value), covering both routes, 128 B and 4 KiB, `util_50` and `util_80`. Small [point responses](../../../../crates/hydracache-server/src/hc2.rs#L1232) share the public stream. Non-owner forwarding still returns to the original public endpoint. Input size does not determine reply size. The eight paced [bulk_group](../../../../crates/hydracache-server/src/hc2_bulk.rs#L154) cells have weaker support because the 16-item result and receipts may span segments. At `inflight_1` the next fixture call cannot trigger the current response. A timer or a control frame remains possible. An ACK can also accompany a request prefix. A Value-only policy cannot be presumed to cover mutation results.

* In §§119, 120, 127 and 138 the [offline search](od7-local-157/replay.json) joined 25,088 mixed PUTs and examined 44,040,192 GETs. After the backup journal flush, 0/25,088 PUT replies fell within 0–100 µs after the **first** same-endpoint GET SDK entry. Allow **any** later entry and the counts are 1,248/25,088 (4.97%) overall and 12/252 (4.76%) in PUT tails. There is no tail enrichment in this screen. The flush precedes public transmission, SDK entry differs from a packet, and the mixed runs treated GET Values. These are inadequate for a negative wire finding.
* The [§146 local control](od7-local-146/README.md) has 272 primary calls per point family, 68 additional restoring PUTs and one 16-item bulk call per route. [§147](od7-local-147/README.md) and [§148](od7-local-148/README.md) each have 125 background DELETEs at 25/s, peak active one. No later SDK call overlaps an earlier reply in those controls. In 12 synthetic 10,000-slot plans, same-endpoint median/p99/max gaps are 3/8/9 for point families and 3/4/5 for bulk. These are opportunity counts.
* The early §§9–10 partial-cell records and bulk failures supply no equivalent local packet ledger. Their original worker archives were unavailable for replay. A future admitted trace needs response write, prior transmitted range, reverse ACK, actual next same-connection request and target TX by ID. Keep restoring PUTs, retries and per-item receipts separate.

<a id="od7-157-budget"></a>
#### 157.7 Q14 — read allowance by §156 attempt

**C1 has no admissible absolute verdict.** For owner reads the [contract](latency-budget.json) is `p99 ≤ L + 2R + 300 µs`, with `L` the paired same-host D1 static-dispatch local p99 and `R` the authenticated idle 64-byte member-to-member p99. The read flush coefficient is zero. Full qualification still requires the journal probe and at least 10,000 RTT samples per condition, idle and under load. [Budget evaluator](../../../../crates/xtask/src/imap_latency_budget_075.rs#L671) · [Per-attempt inputs](od7-local-157/replay.json)

None of the 11 attempts supplies a matching L and R. Attempt 01 stopped before measurement. For each of the other ten, the table gives the exact break-even input and a deliberately inadmissible sensitivity check. `P = 300 + 2 × p99(active capabilities)`. The last column compares the **same plain C1** 887.965/914.844 µs with each P at L=0. Only 02.1 even shares its launch. Cross-run substitution and zero local time have no scoring authority.

| Attempt and observed profile | Schedule p99 A/B, µs | Required L + 2R A/B, µs | P, µs | Plain C1 A/B ≤ P |
| --- | ---: | ---: | ---: | --- |
| 01 calibration stopped | — | — | — | unknown |
| 02.0 Linux calibration | 6,440.276 / 6,422.943 | 6,140.276 / 6,122.943 | 1,007.768 | yes / yes |
| 02.1 C1 plain | 887.965 / 914.844 | **587.965 / 614.844** | 1,037.648 | yes / yes |
| 02.2 C1 instrumented | 990.673 / 1,009.942 | 690.673 / 709.942 | 1,317.402 | yes / yes |
| 02.3 Linux instrumented | 9,283.932 / 9,284.804 | 8,983.932 / 8,984.804 | 1,063.088 | yes / yes |
| 02.4 Linux plain | 5,842.474 / 5,832.638 | 5,542.474 / 5,532.638 | 1,230.764 | yes / yes |
| 02.5 Tokio plain | 7,310.136 / 7,344.130 | 7,010.136 / 7,044.130 | 1,127.386 | yes / yes |
| 02.6 Tokio instrumented | 7,578.354 / 7,915.072 | 7,278.354 / 7,615.072 | 1,105.226 | yes / yes |
| 03.0 Linux calibration | 6,987.933 / 6,992.703 | 6,687.933 / 6,692.703 | 991.548 | yes / yes |
| 03.1 Linux recovery | 8,121.997 / 8,122.895 | 7,821.997 / 7,822.895 | 1,033.826 | yes / yes |
| 03.2 Tokio recovery | 7,845.872 / 7,888.325 | 7,545.872 / 7,588.325 | 881.510 | no / no |

The active capabilities exchange had 48 fixture-to-member calls with 0/34 B request/response before the workload. It is the wrong route, size, count and timing. For 02.1 it gives 368.824 µs. Substituting the largest socket SRTT of 288 µs instead gives `876 + L`, and configured delay gives `699.872 + L`. None measures R. Even the last row's proxy would need another 6.455/33.334 µs to cover the plain pair. These conflicting proxies explain why no absolute pass can be issued.

Only **02.1 A** has both the additional observers and H4 markers off. B has H4 markers on. At a historical 888 µs cut A clears by 0.035 µs with 491 exceedances and B misses by 26.844 µs with 691 (491 allowed). A same-run `L + 2R ≥ 587.965 µs` would cover A, and 614.844 would cover both. The plain pair separately passed only four of six repeatability metrics. No pooling of A and B, historical allowance or ±5% tolerance can supply the missing absolute inputs.

<a id="od7-157-design"></a>
#### 157.8 Q11 — I1(a) design only, pending R7

**Estimate.** Allow 2–4 engineering days for a Linux connection handle, Value path, counters and focused tests, then 3–5 more for the decrypted control-frame path, integration tests and documentation. Total 5–9 engineering days assuming supported transport hooks and no dependency fork. This excludes performance campaigns. If connection identity or a supported plaintext boundary cannot be guaranteed, return that part to design review. Do not silently drop WINDOW_UPDATE or ship a private dependency patch.

1. **Connection ownership.** At [adapter connect](../../../../crates/hydracache-client-hc2/src/grpc.rs#L102) use a per-connection connector for the connected TCP stream before mTLS. Obtain a safe owned duplicate via `AsFd` and `try_clone_to_owned` and retain a socket handle for the option only. Bind the response reader to the exact transport generation that opened its stream. Avoid a process-global registry, a cached raw descriptor number or a mutable “latest connection” pointer. On close, failed open, reconnect or task cancellation, retire the binding and drop the duplicate with the transport. Verify that a stale reader cannot affect a replacement or keep the retired connection open. Preserve DNS, connect/request deadlines, flow control, message limits and backpressure.
2. **Value.** On Linux only, on every successful decoded `Invocation.Result::Value`, re-arm `TcpStreamExt::set_quickack(true)` on that socket before awaiting [inbound delivery](../../../../crates/hydracache-client-hc2/src/grpc.rs#L141). Do not apply it to unrelated responses. The option is transient. A successful call does not prove that the ACK moved. This proposed hook is later than the §91 h2 DATA observer. Test the timing difference, including several Values arriving in one read.
3. **Standalone WINDOW_UPDATE.** A TCP connector sees ciphertext. The tonic message reader never receives this h2 control frame (`h2` 0.4.19, `proto/connection.rs` lines 547–588). Use a supported read observer **after** TLS decryption and **before** h2 consumption, preserving the CA, peer identity, SNI, ALPN, client certificate and timeouts with exactly one TLS layer. Track frame headers, lengths and boundaries across reads, without recording payloads or changing the bytes. For §81 parity, re-arm once immediately upon a plaintext read containing only one or more complete WINDOW_UPDATE frames. Count and skip mixed and split reads for this policy, retaining parser alignment. Re-arming after every individual frame, including a split or mixed one, is a different intervention requiring explicit R7 scope. It cannot inherit the §81 result.
4. **Failure and compatibility.** For each trigger expose attempts, successes, failures (`quickack_failures_total`), unbound and skipped counts. Keep a client-owned counter across reconnects and a rate-limited warning with operation and OS error class. An option failure cannot change a delivered result or cause a retry. Fail the diagnostic assertion on missing bindings or errors. Use a separate accessor or compatible metrics extension after checking the [public snapshot](../../../../crates/hydracache-client-hc2/src/types.rs#L395) and [adapter boundary](../../../../crates/hydracache-client-hc2/src/adapter.rs#L12). Document Linux Rust-client scope and fallback in the [feature matrix](../../../FEATURE_MATRIX.md). No change to wire, journal or persisted formats is designed, hence no entry under the current [compatibility register](../../../COMPAT.md#hydracache-compatibility-register) if those invariants hold. R9 is separate.
5. **Reuse and tests.** Take the §91 `quick91.rs` option wrapper, counter pattern and tests (lines 34–54 and 62–90), `legacy/od7_stage.rs` Value selection (187–209), `score91.py` call reconciliation and the packet checks. Read `build91.py` lines 12–32 as evidence of diagnostic dependency changes. Take the standalone frame cases from §81 `quick81.rs` lines 5–31, 40–60 and 70–76. Test two concurrent transports, reconnect and descriptor reuse, close and cancellation, callback order under a full inbound channel, multiple Values, non-Values, single/coalesced/mixed/split control reads, forced option failure and warning throttling, non-Linux bypass, mTLS validation and byte-for-byte unchanged messages. Exercise both triggers individually and together. Run SDK tests, builds with and without tracing, Clippy, compatibility checks and independent replay of call counts before requesting H4′. No I1 code was written.

<a id="od7-157-map"></a>
#### 157.9 Q13 — reproducible placement

The [fixture roster](../../../../crates/hydracache-server/tests/hc2_daemon_process.rs#L2657) derives member names from reserved addresses, tries up to 16 rosters and checks coverage. Rendezvous placement therefore changes even with seed 75007. Waiting for stability within one launch cannot reproduce the previous mapping. Keep [H3.2 scheduling](../../../../crates/hydracache-server/tests/support/imap_od7_schedule.rs#L62). In a fresh isolated namespace reserve the same 12-port roster and identity-to-physical-slot order. Fail closed if unavailable. Use fresh journals. Before admitting work, wait for stable ownership and the preregistered leader slot. Check a canonical digest of all 271 ordered primary/backup slot assignments, roster and leader. Separately bind CPU placement, build, seed, ordered keys, endpoint sequence and k histogram including terminals. Verify at start, block boundaries and end. Record terms and generations for each run, checking stability within it without forcing Raft state or demanding the same random epoch across restarts. Preserve and stop on mismatches, including order ambiguity. Record actual poll successors too.

Estimate 1–2 engineering days for fixture and receipts plus one for independent restart, swapped-role, stale-map and port-conflict controls. A map-independent schedule would change offered order and require new uniformity, route, bulk and receipt checks, roughly 3–5 days. Prefer the fixed roster for continuity. A digest alone detects drift but cannot prevent it.

#### 157.10 Proposals and owner decisions

Verdicts apply to the recommendation under review. They grant no approval to implement, run or publish.

| Proposal | Verdict | Reason and boundary |
| --- | --- | --- |
| I1 | changed | Prefer (a) for evaluation in two observable parts, pending R7. §§81 and 91 tested different triggers. Public NODELAY (b) has the continuous-load risk in §§19 and 87. Combination (c) inherits it without evidence. Coalescing plus NODELAY (d) is a possible 0.76 study with no proved packet or latency benefit. [Q11](#od7-157-design) |
| I2 | changed | Test all four predictions on a fixed map after approval. Set denominators and thresholds before seeing results. A miss can reflect coverage, implementation, burst order or instability. It does not by itself prove a second mechanism. [H4′](od7-h3-fixture-and-h2-process-plan.md#od7-h4-prime) |
| I3 | agreed | Freeze the physical roster and check the actual map and gaps on every launch. [Q13](#od7-157-map) |
| I4 | agreed | Completed offline. The universal slope prediction is rejected. Mutation evidence remains inconclusive. [Q8](#od7-157-regression) · [Q12](#od7-157-mutations) |
| I5 | agreed | Use a fresh ladder and the official read workload first in diagnostic mode. The [existing runner](../../../../crates/xtask/src/imap_od7_run_075.rs#L110) runs the full matrix. It cannot be used as a single-cell shortcut. |
| I6 | changed | Gate on the new read residual. Control reactor warmup and placement first (§§101–105). The [grid worker](../../../../crates/hydracache-server/src/grid_host.rs#L4191) reads snapshot, voters and leader after a successful step, not unconditionally for every inbound message. [Raft state access](../../../../crates/hydracache-cluster-raft/src/lib.rs#L1566) and [voter enumeration](../../../../crates/hydracache-cluster-raft/src/lib.rs#L1611) are measurable candidates. §156.7 already shows batched context advancement. Prove incremental benefit and preserve each read proof before proposing further batching. |
| I7 | agreed | Decide after I5, default defer to 0.76. [Queue overlap](#od7-157-queue) alone does not justify concurrent dispatch. Preserve mutation barriers and ordering. |
| I8 | agreed | Retire the stock census, repeat stock A/A and slots 30–33 from the active queue. Preserve all original failures. No causal A/B claim without admission of both variants. [§157.3](#od7-157-regression) |
| I9 | changed | The pre-edit report had 10,876 lines, the fixture plan 134,659 bytes and the log 141,348 bytes. Plan gated A5 groups and an indexed E3 split preserving anchors and evidence hashes. Neither committing nor splitting the historical report is part of this review. [Order](#od7-157-order) |

| Decision | Verdict | Recommendation to the owner |
| --- | --- | --- |
| R7 | changed | Decide the Linux Rust SDK scope, default, exact control-frame trigger and rollout of (a). Keep (d) exploratory. Separate Value and standalone controls before assessing the combined candidate. [Q11](#od7-157-design) |
| R8 | changed | Retire 30–33. Nominate the Linux absolute timer provisionally. The four empty-operation A/B changes were −96.331% to −96.389% from schedule to completion. GET A/A was 4/4 C1, 3/4 Linux and 3/4 Tokio. No head-to-head GET winner is established. [Replay](od7-local-157/replay.json) |
| R9 | changed | Preserve the existing RTT definition. Decide the 64-byte direction and an authenticated, side-effect-free member exchange. Review wire compatibility and versioning before any new RPC. No capabilities, SRTT or emulation substitution. [Q14](#od7-157-budget) |
| R10 | changed | Decide from I5 paired with its own inputs. Consider placement, then separate ReadIndex experiments. A release exception would require an explicit owner decision and would leave OD-7 open. No automatic 11–13% allowance. [§157.5](#od7-157-queue) |
| R11 | agreed | Select fixed placement with a matching digest, leader and schedule. Reject drift. [Q13](#od7-157-map) |
| R12 | agreed | Decide explicitly whether to extend final-proposal waiting. Only [PUT selects it](../../../../crates/hydracache-server/src/imap_value_plane.rs#L1400). After installation a failed [final try-lock](../../../../crates/hydracache-server/src/imap_value_plane.rs#L1511) on other mutations can be ambiguous. Earlier contention may still be pre-apply. Keep current scope until separately decided and tested. |

<a id="od7-157-order"></a>
#### 157.11 Agreed work order and stop conditions

1. Preserve the A5 separation of §137 plus R1, fixture v2, xtask gate and documents. Require the relevant tests and review per group. Commit only with separate permission. Keep E3 restructuring separate. I4 is complete within the above limits.
2. Obtain R7 before any I1 work. In parallel settle R8, R9, R11 and R12, prepare I3 and the D1–D3 multi-host decisions, hardware and launcher. Distinguish the D1 client-RTT decision from the same-host D1 local benchmark required by the formula.
3. After local review, request separate H4′ authorization. Fix the roster and H3.2 workload. Check weakened gap dependence, rare strict piggybacks, disappearance of the C1 WINDOW_UPDATE pauses and Linux 4/4 A/A on all six metrics within ±5% per variant. Check sensor effects, clocks, call counts, CPU, throughput, unmarked results and continuous C4. Stop the dependent branch on failure. Historical controls remain descriptive.
4. After H4′ run I5 only as separately authorized diagnostics, with fresh saturation, 128 B and 4 KiB owner reads at `inflight_1`, `util_50` and `util_80`, then forwarding and the RTT matrix. Use actual same-run budget inputs. From I5 choose R10, I6 or I7 where necessary before freezing the build. Recheck any changed candidate.
5. B4 full single-host qualification requires explicit authorization and all entry checks. D4 follows an accepted B4 on the matching build and a separate multi-host admission. Retain every failed attempt. No budget or architectural change, no relaxation of the four-pair ±5% gate, `MAX_READ_WAIT = 500 ms`, ADR-0024 or the 64 MiB free-space reserve. OD-7 remains `closure=open`.

The previous next step at the end of §156.8 is superseded. The [execution plan, §§6.1.2–6.1.4](od7-h3-fixture-and-h2-process-plan.md#h5-h6-control), [hypotheses and priorities](od7-hypothesis-verification-plan.md#od7-revision-157) and [pipeline handoff](od7-pipeline-status.md#od7-status-157) record the cancellations, additions and owner gates.

<a id="od7-i1-i3-local"></a>
### 158. Local verification of Linux QUICKACK and fixed owners (I1 and I3)

**16 December 2026.** The owner approved [R7 option (a)](#od7-157-design) and [R11 with a fixed map](#od7-157-map). The approval covers implementation and local verification. **Local decision — accept I1(a) and I3 for the next diagnostic design.** The optimized local run completed 2,048/2,048 reads. The earlier debug run remains failed. No external campaign or qualification ran. These tests do not establish an earlier on-wire ACK, a p99 improvement or an OD-7 pass.

#### 158.1 Scope and evidence

The input was the working tree on `885302834d581280b0369402110bcd20e64b230f` with earlier uncommitted changes. A pre-edit snapshot covered 134 relevant files. Before building, all 443 files in the selected §§141–157 evidence sets (3,192,725,937 bytes) were copied to secondary storage and read back with SHA-256 verification. Removing 420 matched expanded copies released 9,428,228,131 bytes. No original archive was deleted. The [method and replay instructions](od7-local-158/README.md) include the restoration procedure. The [receipt](od7-local-158/verification.json) identifies the evidence, failed attempts, registration and binaries.

#### 158.2 I1(a) and the two independent triggers

The [Linux Rust adapter](../../../../crates/hydracache-client-hc2/src/grpc.rs) defaults to `ValueAndWindowUpdate`. It also supports `Disabled`, `Value` and `WindowUpdate`. Other systems retain the standard tonic mTLS connection. The [connector](../../../../crates/hydracache-client-hc2/src/grpc_quickack/linux.rs) keeps a safely duplicated descriptor on the individual connection. It supplies one authenticated TLS stream to tonic with the original HTTPS origin. It checks the peer and h2 negotiation before handing over that stream. The decrypted reader observes frame boundaries without retaining payloads. The HC/2 handshake now has [an owner during cancellation](../../../../crates/hydracache-client-hc2/src/client.rs).

| Trigger | Admission to the option call | Local check |
| --- | --- | --- |
| Invocation Value | One call for each decoded Value of the expected protocol and connection generation, before waiting for inbound capacity | Two distinct Values returned in reverse correlation order in one DATA frame retained their bytes and expiries. Three Values across two connections led to three successful calls. A blocked channel, mutation responses, stale generations and disabled policy were checked separately. |
| Control read | One call per decrypted read consisting solely of one or more complete WINDOW_UPDATE frames | Two separately delivered grants yielded two successes with the control trigger alone and two with both triggers. A coalesced pair triggered once. All internal split points, mixed reads, invalid increments and following-frame alignment were checked. |

[Live TLS tests](../../../../crates/hydracache-client-hc2/tests/quickack_transport.rs) rejected a different server name, a different CA and missing h2 negotiation. [Binding tests](../../../../crates/hydracache-client-hc2/src/grpc_quickack/linux/tests.rs) verified actual numeric descriptor reuse, concurrent sockets, stale-reader isolation and retirement. A forced option failure and an unavailable descriptor each preserved delivery. The [per-trigger counts](../../../../crates/hydracache-client-hc2/src/grpc_quickack.rs) distinguish attempts, successes, failures, unbound and skipped observations. Warnings are limited independently. A real daemon can coalesce its control frames. Only the scripted standalone-grant test prescribes an exact control-call count.

The first joint build selected two TLS providers in the interop peer. It exited after its readiness line, before a client could connect. The separately built peer restored the process check. With the verified retained generation-5 executable, current daemon and interop peer configured, Linux passed **27/27** default and **29/29** traced SDK tests, including the [rolling replacement](../../../../crates/hydracache-client-hc2/tests/grpc_process.rs), with no runtime skips. Windows passed 12/12 and 14/14 unit plus recovery checks and one separate process interop test. The Linux SDK library checked on Rust 1.88.0. SDK and fixture Clippy passed with warnings denied on Rust 1.94.0. Both compatibility manifest checks passed. The full cross-language matrix was not rerun. No protocol, journal, persisted format or public server socket policy changed.

#### 158.3 I3 registration and rejection controls

The [fixed fixture](../../../../crates/hydracache-server/tests/support/imap_od7_fixed_owners.rs) registers 12 ports and a physical slot order, predicts the ordinary bootstrap leader and computes rendezvous primary/backup slots for all 271 partitions before starting any daemon. The expected leader was slot 2. Primary counts in slot order were 81, 64 and 126. Backup counts were 118, 138 and 15. The canonical map digest was `363bba488fc35932aedfdc7a9f0a22e8f87c2c358ad3f772700cb05dfe907852`. A separate registration binds build hashes, CPU masks, seed 75007, ordered keys, endpoints, block schedules, per-endpoint k histograms and terminal IDs. Both local profiles had planned terminals [1020, 1015, 1023] and 1,021 nonterminal links. The map digest excludes runtime terms and generations.

Each restart pair used three fresh processes per launch, independent journals and a loopback-only network namespace for the pair. A separate namespace hosted the GET smoke. [Three member views](../../../../crates/hydracache-server/tests/support/imap_od7_fixed_owners_observation.rs) must agree on authority. Each partition must have one primary and one different backup. Within each run the authority and generations must remain stable and observation sequences cannot move backwards. Two launch checks per registration verified the map at five boundaries each without issuing preload PUTs or workload GETs. The smoke checks both plans before its first preload. It checks each profile again before preload, before issuance and after drain, then both at the final boundary.

An occupied port, swapped roles, a changed leader, term, epoch, member generation, backward sequence, changed keys, endpoint, terminal and k all caused rejection. Two additional process controls used copies of the reference. Changing the harness digest stopped the first launch without starting the second. Changing only a terminal in the last profile stopped the smoke before its first PUT or GET. No election, member role or client deadline was forced.

#### 158.4 Attempts and independent replay

The first debug registration and both restarts passed. The temporary Linux build directory disappeared on subsystem restart before that smoke could start. The next series used a persistent build directory and a fresh registration. All attempts were kept.

| Build and local profile | GET outcomes | Value successes by physical slot | Actual poll successors different from schedule |
| --- | --- | --- | --- |
| Debug 02, C1 | 1,024 successes | 307 / 243 / 474 | 0 |
| Debug 02, paced | 715 successes, 309 deadlines | 173 / 176 / 366 | 277 |
| Optimized 03, C1 | 1,024 successes | 307 / 243 / 474 | 0 |
| Optimized 03, paced | 1,024 successes | 307 / 243 / 474 | 36 |

**Debug 02 remains failed.** Of the 309 deadlines, 255 were local and 54 came from the peer. The first failure reaped was ID 580. The lowest failed ID was 574. The original diagnostic called its poll missing or ambiguous. Independent replay found all 1,024 request poll timestamps, including both IDs. The 309 incomplete stage chains matched exactly the 309 failed RPCs. The outstanding count reached 955. The 715 delivered Values reconciled with option calls, which is insufficient for the planned 1,024. The first failed attempt remains sealed and the strict reader rejects it.

**Optimized 03.** This separate run used the [§153 build profile](od7-local-153/README.md), a new registration, no concurrent compilation and unchanged workload deadlines, rate and seed. Both profiles released and reaped all IDs. Each verified 271 preload PUTs outside its window, zero measured mutations and 1,024 successful Value calls with zero failures, missing bindings or skipped Values. Among paced GETs, 12 successors in slot 0 and 24 in slot 2 differed from plan. Twelve links went to a lower ID. All terminals were unchanged. In these two read windows there were **zero standalone WINDOW_UPDATE calls**. The controlled grants above establish operation of that trigger. The runs differ in build and surrounding load, so the improvement in completion alone cannot attribute the debug failures to compilation, socket policy or placement.

**Review corrections.** [The poll receipt](../../../../crates/hydracache-server/tests/support/imap_od7_fixed_owners_polls.rs) now distinguishes missing polls, invalid identities, incomplete and out-of-order stage chains. It retains submit, poll, decode and completion times. The [local runner](../../../../crates/hydracache-server/tests/support/imap_od7_h4.rs) gives the primary GET failure precedence and saves secondary errors. CPU and [option-count snapshots](../../../../crates/hydracache-server/tests/support/imap_od7_ack_receipt.rs) precede sorting and writing receipts. Both counter snapshots must be settled. The restart check reserves space before each attempt and stops after a failure. The paired fixture leaves SDK stages off in plain arms and warmups. It records actual successors in explicitly marked measurements. The separate local smoke uses the observer in both profiles. The paired execution path was compiled and its instrumentation gate unit-tested only.

**Independent acceptance.** Replay reconstructed all 271 pairs at ten restart and nine smoke boundaries, verified the 26-file smoke seal, all 2,048 SDK stage chains and the per-slot counts. Direct executable hashes matched registration `59d423ca99454dd27a11980ae17b708a3a5646f232b7c65fcc7875dc5745aff0`. The OD-7 fixture subset passed 46 tests without tracing and 57 on the optimized traced build. Both excluded one explicitly ignored synthetic export. The first SDK log reader also rejected the final reconnect logs because it assumed zero standalone grants. The corrected independent check requires three Values, settled, error-free control counts on ordinary reconnects and exactly two calls in each scripted grant test. The original reader and rejections are preserved. Independent review closed the five initial findings and the subsequent error-classification finding. Acceptance covers local behavior and evidence only.

#### 158.5 Next decision

Keep [H4′](od7-h3-fixture-and-h2-process-plan.md#od7-h4-prime) blocked pending R8, preregistered variants and thresholds, validation of launcher and reader compatibility, and separate owner authorization. Use a fresh registration for each build and require matching physical assignments and schedules. The local smoke provides no 200 µs measurement, packet attribution, C4 result or four-pair A/A verdict. R9 and R12 remain separate. R10 follows I5. Preserve ADR-0024, `MAX_READ_WAIT = 500 ms`, the 64 MiB free reserve, the existing latency formula and the four-pair ±5% gate. OD-7 remains `closure=open`. [Execution plan](od7-h3-fixture-and-h2-process-plan.md#h5-h6-control) · [Hypotheses](od7-hypothesis-verification-plan.md#od7-revision-157) · [Pipeline](od7-pipeline-status.md#od7-status-158)

<a id="od7-local-159"></a>
### 159. Local transport controls, balanced ownership and independent replay before H4′

16 December 2026. **Accepted for local implementation and evidence only.** All five policies ran on both build profiles. A separate local calibration exercised the Linux absolute timer. The three campaigns completed 40,960 measured owner GETs and 5,420 warm-up GETs. No request in those windows missed its deadline. The observed variability is too large to infer a performance benefit, a regression or a release result. H4′ is still blocked.

[Registered procedure](od7-local-159/PROTOCOL.md) · [Changes and replay](od7-local-159/README.md) · [Results by profile, endpoint and ID](od7-local-159/results.json) · [Digests and test inventory](od7-local-159/verification.json) · [Pipeline](od7-pipeline-status.md#od7-status-159)

<a id="od7-159-controls"></a>
#### 159.1. What changed after the review of §158

| Question | Change and evidence | Limit |
| --- | --- | --- |
| Can the SDK return to tonic? | The [adapter](../../../../crates/hydracache-client-hc2/src/grpc.rs) now exposes an explicit [Standard policy](../../../../crates/hydracache-client-hc2/src/grpc_quickack.rs). A uses tonic mTLS, without a duplicated descriptor or frame observer. B retains the observed connector with QUICKACK disabled. C enables Value, D enables eligible standalone WINDOW_UPDATE reads and E enables both. E remains the Linux default. Other platforms use Standard. Policy changes detach counters. No connection error selects another transport. | A uses the pre-§158 connector configuration in the current SDK. It shares the current cancellation code. No historical binary was benchmarked. A versus B includes connector, descriptor and observation costs together. |
| Are the mTLS paths equivalent? | The source comparison in `sdk/source-review.json` covers the pinned tonic and rustls versions, provider selection, trust roots, client identity, name verification and h2. [Transport tests](../../../../crates/hydracache-client-hc2/tests/quickack_transport.rs) exercise successful and rejected handshakes, reconnection, generation changes and trigger accounting. | A preserves the original TCP connect timeout without a separate TLS handshake cap. B–E also bound the handshake. Error timing and connection lifetime need separate treatment. A failed authentication never triggers a fallback. |
| Does the Value trigger miss absent keys? | A GET miss produces a Value carrying `found=false`. Both hit and miss reach the Value trigger in C and E. Mutation replies and RPC errors do not. | R7(a) is unchanged. Extending it to other replies requires evidence from those families and an owner decision. |
| Can the launcher or reader silently change the policy? | [The local controller](../../../../scripts/imap/od7_local_variants.py) registers all A–E inputs before issue. The [fixture](../../../../crates/hydracache-server/tests/support/imap_od7_h4.rs) and [window receipts](../../../../crates/hydracache-server/tests/support/imap_od7_ack_receipt.rs) bind schema 2 to the selected policy, three adapters, placement, exact window and counter history. A real E registration replayed as B produced only a rejection receipt before preload. | The historical external launcher still uses its own format. A local schema 2 pass cannot authorize an external campaign. |

**Two corrections to the review.** Recomputing readiness to dispatch for the five follower exceptions in [§157.4](#od7-157-tail) yields 23.75–40.04% of end-to-end time. The five rows do not establish majority queue time. The large placement difference in §§101–104 also needs the warm-up control in [§105](#1054-interpretation-and-evidence). Keep placement and warm-up fixed and record both. These data do not establish a dedicated-core deployment requirement.

<a id="od7-159-map"></a>
#### 159.2. I3.1 and I2.0. Registration, placement and order

The [map search](od7-local-159/placement.json) used role counts before timing. Both primary and backup counts are 91/90/90, with 44–46 assignments per directed pair. The leader emerged in slot 2. The ordered map digest is `710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77`. Its status is a tested local candidate. Preserve the earlier map and its failures.

With seed 75007 the 1,024 planned GETs reached slots 0/1/2 in counts of 347/340/337. The leader share fell from 474/1,024 (46.29%) to 337/1,024 (32.91%). The terminal IDs were 1020/1023/1021. The planned same-endpoint gap k had p99 10 and maximum 15. The 4,125/4,081/4,082 counts for 12,288 GETs are a projection. The new distribution reduces the earlier weighting imbalance. Its effect on p99 has not been measured under controlled placement changes.

Each smoke campaign verified all 271 ordered primary/backup pairs, 45 observation boundaries across five policies and ten boundaries across two fresh E launches. All eleven embedded negative controls passed per profile. Process CPU masks were shared across logical CPUs 0–7. Every policy used fresh processes and connections. The two profiles used separately hashed executables. The release calibration used the same binaries as release smoke. The launch registrations, plans and actual poll successors are stored separately. C1 had zero successor changes. The paced counts below compare the next measured request on the same connection in poll order with its scheduled successor, including terminal changes.

<a id="od7-159-results"></a>
#### 159.3. I1.2 and I1.3. Successful completion and unstable timing

Each cell contains 1,024 successful GETs of 128 bytes after 271 preload writes outside the window. All p99 values here use nearest rank from the scheduled time to the primary reply, in milliseconds. C1 releases the next request after completion. The paced smoke uses its existing Tokio dispatcher at 1,745.185762579507 GET/s. All runs used isolated loopback without injected member RTT. The peak and changed-successor columns refer to paced only.

| Policy | Release C1 | Release paced | Peak | Changed | Debug C1 | Debug paced | Peak | Changed |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| A · Standard | 1.655 | 7.228 | 10 | 55 | 15.634 | 3,592.846 | 807 | 171 |
| B · Disabled | 6.204 | 9.642 | 15 | 57 | 16.672 | 2,826.029 | 862 | 198 |
| C · Value | 2.812 | 126.362 | 149 | 48 | 38.070 | 3,530.365 | 894 | 226 |
| D · WindowUpdate | 1.693 | 9.837 | 12 | 68 | 17.183 | 4,022.459 | 893 | 161 |
| E · ValueAndWindowUpdate | 3.984 | 551.572 | 558 | 113 | 15.153 | 1,682.551 | 752 | 116 |

The release E observation deserves investigation. Its paced p99 reached 551.572 ms with 558 active requests. The same policy had the lowest observed debug paced p99 of this series. One A→E sequence per profile cannot separate policy from drift, queue buildup, resource contention or instrumentation. No pair passed or failed the official ±5% test here. No performance ranking is authorized.

**The 309 earlier failures.** The preserved §158 debug run had 255 locally reported deadlines and 54 peer refusals with deadline status. Its affected IDs lay between 574 and 1023, with 134/67/108 failures by slot. Their p99 was 24.498 ms from schedule to SDK entry and 5,044.577 ms from SDK entry to outcome. Each of the ten new paced windows completed all 309 corresponding schedule positions. The partition sequence and scheduled times match. Only 65 of those positions kept the same owner slot number. Even a matching number does not identify the same physical member. The earlier failure remains unexplained. The per-ID comparison is in [the replay tables](od7-local-159/results.json) under `historical_debug_by_id`.

<a id="od7-159-calibration"></a>
#### 159.4. Linux timer calibration and the location of elapsed time

Each release policy ran four 1,024-GET blocks on the absolute Linux timer, each following 271 warm-up GETs. The inner ABBA labels mean plain, marked, marked, plain. Each row here is one fixed transport policy. Pooling is limited to the two like-labelled blocks of that row. The [paired verifier](od7-local-159/replay.py) accepted the five local calibrations and checked all forty warm-up and measurement windows. No comparison to Tokio follows from this different fixture.

| Policy | Plain p99, ms | Marked p99, ms | Dispatch to gRPC poll, % of tail time in the two marked blocks |
| --- | ---: | ---: | ---: |
| A | 234.066 | 671.037 | 0.478 / 0.459 |
| B | 1,448.009 | 1,723.567 | 0.285 / 0.167 |
| C | 550.909 | 597.583 | 0.691 / 0.546 |
| D | 8.816 | 46.303 | 3.102 / 3.260 |
| E | 212.290 | 196.678 | 1.075 / 1.036 |

**Exploratory analysis added after collection.** All 10,240 marked observations joined by slot, generation and correlation. In each marked block take ranks 1014–1024 by schedule to reply. This yields 110 observations keyed by policy, block and ID. Percentages divide the sum of durations for the same eleven observations by their summed schedule-to-reply time in that block. The analysis uses process-local intervals. It never subtracts client timestamps from server timestamps.

The interval from server dispatch to handing the reply to the gRPC stream accounts for 0.167–3.260% of tail time. The remainder inside client stream poll to decode after subtracting that server interval accounts for 94.697–99.665% of total tail time. At each selected poll, between 1 and 284 earlier measured GETs of that block on the same endpoint and generation were still awaiting decode. This count uses `earlier.poll < current.poll < earlier.decode`. It measures client-visible overlap. The server poll marker precedes any proof of wire delivery. The residual includes time on both sides of the measured server interval. Queue location, scheduler delay, transmission and ACK timing remain unresolved. Keep admission, actual connection order and delivery evidence in H4′ before considering a change to ReadIndex.

Across the 40,960 measured GETs, C and E recorded one successful Value call per GET, 16,384 calls in total. B and D skipped the Value trigger, and A had zero counters. No measured GET window recorded a WINDOW_UPDATE call. Controlled SDK inputs produced two successful calls in each of D and E. These demonstrate the trigger path only. Neither socket option success nor this calibration measures an ACK on the wire.

<a id="od7-159-review"></a>
#### 159.5. Independent checks and handoff

| Check | Result and retained limitations |
| --- | --- |
| Linux SDK | 28/28 default and 30/30 traced, including live process and retained-generation tests. Peer binary hashes matched before and after the accepted runs. SDK all-target/all-feature Clippy, traced fixture Clippy and the SDK library check on Rust 1.88 passed. |
| Windows SDK | Selected suites passed 12/12 and 14/14. Clippy and both manifest checks passed. The first sandboxed build failed with OS error 623. The repeat is retained separately. |
| Process fixture | 60 passed in each traced profile and 48 passed without tracing. One synthetic H3.4 export was explicitly ignored in each filtered suite. No repository-wide milestone or full interop matrix was run. |
| Readers and controller | 25/25 paired-reader tests including archived formats, 17/17 independent reader tests and 4/4 controller tests. Live E→B rejection occurred before issue. The independent reviewer verified 460 manifest entries and 60 counter windows. |
| Corrections before acceptance | Three review findings were closed. Bind each counter receipt to the exact window and check continuity. Reject mixed campaign roots or missing provenance. Preserve a genuine deadline failure while refusing extra errors or drift. Earlier incomplete audits, parser failures and reruns remain separate in the archive. |
| Reproduction | The [sealed archive and instructions](od7-local-159/README.md) cover 848 files. Full extraction verified their hashes. Replaying both profiles, all five calibrations, SDK logs and the descriptive calculations reproduced the records. The on-machine executable hash checks preceded cleanup. |

**Decision.** Accept I1.1–I1.3, I2.0 and I3.1 at local scope. Retain the five policies, both maps and all failures. The old external launcher needs a compatible registration and evidence path. Agree R8, the fixed map and CPU placement, interleaved order, numerical predictions, observer controls and stop conditions before a separate authorization for [H4′](od7-h3-fixture-and-h2-process-plan.md#od7-h4-prime). Require continuous C4 coverage and four independent pairs with all six p99 comparisons within ±5% for every candidate. Review [R9](od7-local-159/R9.md) in parallel. I5 needs fresh saturation and valid D1 and R9 inputs. R10 follows I5. R12 remains separate. Preserve ADR-0024, `MAX_READ_WAIT = 500 ms`, the persistent journal, both durable witnesses, the 64 MiB free reserve and the unchanged latency budget. No external run, qualification, commit or push. OD-7 remains `closure=open`.

[Execution plan](od7-h3-fixture-and-h2-process-plan.md#od7-local-variants) · [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-159) · [Current decisions](od7-pipeline-status.md#od7-status-159)

<a id="od7-prime-160"></a>
### 160. H4′ with the approved absolute Linux timer

16 December 2026. The owner selected R8 and authorized diagnostics on the dedicated single-machine test system. The Linux absolute timer is the paced generator. C1 remains a separate single-outstanding control. R7(a), R11, the existing budget, ADR-0024, `MAX_READ_WAIT = 500 ms`, both durable witnesses and the 64 MiB free reserve are unchanged. Qualification and publication are outside this run. [Registered method](od7-local-160/PROTOCOL.md) · [Pipeline](od7-pipeline-status.md#od7-status-160) · [Execution plan](od7-h3-fixture-and-h2-process-plan.md#od7-h4-prime)

#### 160.1. Admission and early stops

The architecture review found four dedicated logical CPUs. Housekeeping used 0 and 5–7, the three reactors used 1, 2 and 3, and the Linux timer used 4. A separate 350 ms contention check on each dedicated core recorded 174.03–178.50 ms of runnable wait, positive runtime and 58–73 timeslices. The system-wide scheduler setting stayed unchanged. The network preflight verified six directed filters inside a private namespace, 99,968 ns of configured delay per direction after quantization, and an unchanged host loopback configuration. These checks do not measure the R9 application payload.

The final traced release build checked 1,037 pinned inputs. The fixture suite passed 64 tests with one explicitly ignored H3.4 export and 49 filtered tests. The external schema 2 launcher registers all policy-specific references before load, verifies the same two binary hashes before each run and binds both the registration and evidence manifest to the harness log. The [scheduler witness](../../../../crates/hydracache-server/tests/support/imap_od7_ax42_cpu.rs) samples each admitted TID before issue, at the end of issue and after drain. The independent reader checks actual CPU, thread incarnation, migration count and cumulative scheduler counters, including the timer through drain.

| Attempt set | Outcome | Disposition |
| --- | --- | --- |
| `prime-01` | Registration stopped before any GET. The inherited kernel mask still named offline CPUs through 15. | Apply the same explicit 0,5–7 mask at registration and launch. Preserve the rejected reference. |
| `prime-02` | Timer control completed. All 4,096 E paced GETs and 1,084 warm-up GETs completed. The original reader rejected the first warm-up because the timer thread existed before clock capture. | Preserve the failure. The prepared timer has to exist for its initial CPU sample. Verify that sample before the clock bridge, every ticket after the bridge and thread identity through drain. The producer's last ticket precedes the final live thread sample. Keep the historical ordering check on other profiles. The offline replay passed all eight windows. No result from this scope substitutes for a later row. |
| `prime-03` | Fresh registration. The timer control and all ten short owner runs passed. | The rate now uses actual release timestamps for both kinds of work. Require live traffic samples, both views of the six filters, the quantized delay, storage accounting and replay before cleanup. |

#### 160.2. Short calibration

All 40,960 measured GETs and 10,840 warm-up GETs completed. The separate timer control issued 4,096 measured no-ops. The review matched all 11 records, 80 CPU windows and 40 process identities across owner runs. Of 58 active network snapshots, 17 were wholly inside measured windows. Every owner launch had at least one such snapshot. Minimum free storage above forecast, drain and the protected reserve was 715,186,176 bytes. The launcher forecast for a full run uses 24 times the short measured count and a further factor of two for growth, with separate allowances for transfer and extraction.

Each entry below gives the schedule-to-reply nearest-rank p99 in milliseconds for the unmarked and marked halves of one short ABBA run. There were 2,048 observations in each half. These rows size the full experiment and test the measurement path. They do not establish A/A repeatability, observer equivalence or a causal policy effect.

| Policy | Linux unmarked | Linux marked | C1 unmarked | C1 marked |
| --- | ---: | ---: | ---: | ---: |
| A · Standard | 5.824 | 5.280 | 0.886 | 0.953 |
| B · Disabled | 5.835 | 5.273 | 0.881 | 0.923 |
| C · Value | 1.362 | 1.363 | 0.869 | 0.914 |
| D · WindowUpdate | 5.836 | 5.286 | 0.874 | 0.910 |
| E · Both | 1.285 | 1.323 | 0.877 | 0.911 |

C and E accounted for 16,384 successful Value calls. No measured short window recorded a WINDOW_UPDATE call. The numerical separation in paced GETs follows the enabled Value trigger in this sample. Its size, reproducibility, ACK timing and the role of standalone control reads require separate evidence. [Calibration results](od7-local-160/calibration.json)

<a id="od7-160-plain"></a>
#### 160.3. Plain controls and the first stops

The full registration `obs-01` fixed 20 attempts before issue, alternating paced Linux and C1 within each policy. Traversal 1 uses A through E with `ABBABAAB`. Traversal 2 uses E through A with `BAABABBA`. Inside each process A means unmarked and B means marked. The policy stays fixed for that process. Every complete arm contains 49,152 GETs, including 16,500 at follower 0 and 16,324 at follower 1. Both populations enter the all-owner distribution together with the leader's 16,328 GETs. Every block has 1,024 warm-up GETs and 12,288 measured GETs.

A technical verification covers the evidence, operation outcomes, placement, network and rate. A separate [decision reader](../../../../scripts/imap/od7-h4-prime/decision.py) applies all six unrounded p99 limits, CPU growth and applicable predictions. At 100 ticks per second the conservative CPU check allows a tick of rounding uncertainty per user or system counter difference, 32 ticks per arm across four processes and four measured blocks. It requires `5 × (marked + 32) ≤ 6 × (unmarked − 32)`. The mirror measures drift. Neither direction can replace a failure in the other. The two traversals measure the influence of marking. No observation here is one of the four unmarked A/A pairs.

**Early exclusions.** In A/C1 the first traversal's follower 0 p99 rose from 905,293 to 953,142 ns from schedule and from 886,993 to 936,072 ns from SDK entry. These changes of 5.29% and 5.53% fail the two-sided limit despite a passing all-owner result. In C/Linux the all-owner and follower 0 clocks both failed. The all-owner schedule p99 rose from 1.318 to 1.390 ms. The two tail slopes were −21.38 and −11.49 µs per slot and the all-finite slopes were −4.29 and −4.33. All four passed the half-period check. No measured C/Linux GET in this traversal took 40 ms. The slope result survives as a description of these requests. The marker failure prevents a causal comparison. In D/Linux the all-owner schedule p99 fell from 5.835 to 5.281 ms. Both all-owner clocks failed the same absolute-difference test.

**Same positions in C1.** A, B and C each had 13 GETs above 40 ms in traversal 1. The (block, ID, physical slot) triples agreed exactly across all three policies. None was the final request to its owner in a block. All four marked pauses in each run spent at least 40 ms between request polling and response decoding. In B and C the SDK counted 14 skipped WINDOW_UPDATE triggers, ten unmarked and four marked. Each slow GET occurred in a block and on a slot with such a count. Two skipped triggers on slot 2 in block 0 accompanied one slow GET. The counter alone cannot match a trigger to an ID, locate an ACK or measure write-to-transmit delay. The 18 A/Linux and 19 B/Linux GETs above 40 ms in the same traversal were all last requests to their endpoints. Keep those terminals in the tail denominator even though their next-slot distance is undefined.

<a id="od7-160-window-coverage"></a>
#### 160.4. WINDOW_UPDATE exposure and a change of rank

**C1.** Each of the four D and E runs recorded the same successful WINDOW_UPDATE calls per block. The eight measured counts were `4, 1, 0, 0, 0, 3, 3, 3`. Warm-up added `0, 0, 3, 4, 4, 1, 1, 1`. There were 14 calls in each set. Measured calls split 10 unmarked and 4 marked under `ABBABAAB`, then 4 unmarked and 10 marked under `BAABABBA`. With that observed block distribution, complementary marked halves offer only 14 calls between them. Meeting the registered minimum of ten in **each** traversal would require at least 20. Warm-up, unmarked windows and the reverse traversal cannot supply the missing evidence. The classification of each plaintext read, ACK order and the full transmit prefix still require separate observations.

Across the four complete C1 runs in D and E there were no schedule-to-reply latencies of 25 ms or more. This is consistent with the proposed mechanism. It cannot prove the absence of a linked 25 ms write-to-transmission delay. D/C1 passed the marker p99 limits in both traversals. In E/C1 one first-traversal limit also failed. Follower 0 SDK p99 rose from 881,545 to 926,654 ns, a 5.12% increase. The other direction passed. Both D/C1 and E/C1 stop at the registered minimum. For another design, first size independent exposure on an excluded pilot and register longer or additional balanced blocks with fixed duration, cohort and stopping rules. Do not extend an existing arm until the desired count appears.

**Paced D.** The [rank audit](../../../../scripts/imap/od7-h4-prime/ranks.py) placed rank 48,661 at k=10 without markers and k=9 with markers in the first traversal. The adjacent rank on either side had the same respective k. The p99 gap was 553,714 ns. In the reverse traversal all six p99 comparisons passed. Both schedule ranks were at k=10, 5,832,135 and 5,832,089 ns. A fixed sequence of keys does not fix which gap occupies a given latency rank. The first loss of equivalence stands. This observation alone does not distinguish an observer-induced change from run-to-run variation.

<a id="od7-160-observations"></a>
#### 160.5. Both plain traversals

All 20 registered attempts returned complete results, 1,966,080 measured GETs plus 163,840 warm-up GETs. The independent gzip replay and the main reduction agreed on all 20 decisions. The second pass through the main reader rebuilt the cached reductions from the underlying rows before generating the next roster. The two executable identities, fixed physical owners, sample timestamps, 320 CPU windows, 2,323 active network snapshots and 7–9 wholly contained network samples per measured window were checked. Each export remained above the protected disk floor, with a minimum 614,117,376 bytes above forecast, drain and reserve. Paced release rates ranged from 1,745.1704 to 1,745.1821 GET/s. Per-arm p99 release lag was 62.186–62.533 µs. CPU growth due to marking ranged from 2.45% to 4.98%. The largest rounding-adjusted upper bound was 7.22% rounded up.

Table values are schedule-to-reply p99 in milliseconds, unmarked / marked. The passing comparisons column gives the two counts of passing p99 comparisons out of six in chronological order. Counts never pool across attempts. In all, 105 of 120 comparisons met the ±5% test. The next step requires **all six twice** as well as each applicable prediction.

| SDK policy | Mode | Forward | Reverse | Passing comparisons | Disposition |
| --- | --- | ---: | ---: | ---: | --- |
| A · Standard | Linux | 5.8347 / 5.8358 | 5.8320 / 5.8373 | 6 + 6 | Eligible for unmarked A/A |
| A | C1 | 0.8782 / 0.8989 | 0.8779 / 0.9041 | 4 + 6 | Stop on follower 0, both clocks forward |
| B · Disabled | Linux | 5.8329 / 5.8320 | 5.8342 / 5.8369 | 6 + 6 | Eligible for observer calibration |
| B | C1 | 0.8760 / 0.8878 | 0.8662 / 0.8970 | 6 + 4 | Stop on follower 0, both clocks in reverse |
| C · Value | Linux | 1.3180 / 1.3900 | 1.3038 / 1.3690 | 2 + 2 | Stop on all owners and follower 0, both clocks twice |
| C | C1 | 0.8821 / 0.8970 | 0.8770 / 0.9061 | 6 + 6 | Eligible for observer calibration |
| D · WindowUpdate | Linux | 5.8348 / 5.2810 | 5.8321 / 5.8321 | 4 + 6 | Stop on the two all-owner clocks forward |
| D | C1 | 0.8761 / 0.8916 | 0.8760 / 0.8882 | 6 + 6 | Insufficient measured control reads forward |
| E · Both | Linux | 1.3166 / 1.3682 | 1.3109 / 1.3717 | 6 + 6 | Eligible for observer calibration |
| E | C1 | 0.8683 / 0.8931 | 0.8815 / 0.9050 | 5 + 6 | Insufficient control reads and follower 0 SDK shift forward |

**Rank precision.** The reverse C/Linux all-owner schedule comparison missed by 33.9 ns beyond the allowed 5%. Its values were 1,303,782 and 1,369,005 ns. Integer comparison gives `20 × 65,223 = 1,304,460 > 1,303,782` despite a displayed change of 5.00% to two decimals. The only all-owner tie spanning the cut was in the unmarked reverse C/C1 arm, two 876,978 ns values. The tie does not enter a paced fit.

**Paced fits.** There were 49,140 finite planned distances and 12 terminal IDs per arm. The observed successor matched the planned one at every marked ID. The table shows extrema across four separate fits per column, in µs per slot. The 491 tail positions include terminals. A missing successor is never assigned distance zero.

| Policy | All finite k | Finite k in the tail | Terminal positions in the tail per arm |
| --- | ---: | ---: | ---: |
| A | 463.75 to 523.75 | 527.50 to 571.21 | 8–9 |
| B | 456.72 to 516.04 | 541.30 to 571.17 | 8–11 |
| C | −4.33 to −3.74 | −21.38 to −2.19 | 0–1 |
| D | 407.60 to 488.89 | 500.68 to 551.91 | 8–10 |
| E | −4.56 to −4.18 | −20.30 to −4.15 | 0 |

All 16 slope checks in C and E passed. The same result for slope can coexist with different marker eligibility. All 108 paced GETs over 40 ms were terminal and belonged to A, B or D. All 78 C1 GETs over 40 ms were nonterminal. The 13 positions identified in §160.3 repeated in both traversals of A, B and C. Across the 39 marked C1 pauses the poll-to-decode interval was 40.145–42.066 ms. There were no additional GETs from 25 through 40 ms. The fixture counted 786,432 successful Value calls and 104 successful WINDOW_UPDATE calls. Invocation counts do not prove the transmission order.

Only A/Linux, B/Linux, C/C1 and E/Linux remain eligible. The [transition rules](od7-local-160/DECISIONS.md) keep A on the standard transport and require separate calibration in E/Linux, B/Linux and C/C1 before paired profile controls. B/C1 cannot serve as a causal baseline for C/C1. Earlier estimates and the diagnostic admission are separate from release qualification.

[Complete decisions and p99](od7-local-160/observations.json) · [Independent replay and drift](od7-local-160/independent.json) · [Slow GETs, ranks and control reads](od7-local-160/context.json) · [Input bindings](od7-local-160/crosscheck.json)

<a id="od7-160-wire"></a>
#### 160.6. Calibrating the separate observer build

The [observer](../../../../scripts/imap/od7-h4-prime/observe_README.md) adds timing and correlation to a separate source copy. B–E retain their Linux connector and trigger selection. A stays on the standard transport and never enters this build. The overlay records each nonempty plaintext read, checks frame boundaries independently and joins only the test connections to TCP and response events. These changes apply to the diagnostic build alone. The instrumented release build passed 64 fixture tests with one ignored export. Its build receipt has SHA-256 `dd164443b2e725d9c74ed72324796eea05915be7d6a4a37ae286d232f5009343`.

**Registration stop.** No GET was issued in `wire-01`. Serializing the input with sorted keys changed the order of the dictionaries used to generate the runner. Its reconstructed byte hash failed the registration check. Keeping the original failure, we added a round-trip regression and canonicalized the input before generating both the profile and repeatability runners. The new registration `wire-02` passed the same byte check.

**Three short controls.** All 12,288 measured and 3,252 warmup GETs completed. Independent extraction reproduced the decoded GET, ACK and WINDOW_UPDATE streams from all three archives. All 248,232 TCP observations passed clock projection with five brackets and a maximum accepted width of 240 ns. Neither collector reported loss. The intervals for final write to prefix transmission were wider, up to 51.639 µs. They overlap in 2,009 E, 487 B and 2,047 C marked replies. No ordering is inferred from those overlaps.

| Cell | Marked GETs | Strict successor ACK | Potentially strict | Excluded | Unmarked / marked schedule p99, ms |
| --- | ---: | ---: | ---: | ---: | ---: |
| E/Linux | 2,048 | 0 | 0 | 2,048 | 1.3890 / 1.9615 |
| B/Linux | 2,048 | 1,501 | 27 | 520 | 5.8340 / 5.8521 |
| C/C1 | 2,048 | 0 | 0 | 2,048 | 1.0061 / 1.0235 |

For B, 1,527 GETs had earlier reply data outstanding, 495 had none and 26 had an unresolved prior-byte class. The last 26 and one case with earlier data account for all 27 potentially strict cases. E and C had no outstanding prior range. The previous-range ACK was inapplicable there and the current response ACK was present for all 6,144 marked GETs across the three controls. Each control recorded 2,090 positive plaintext reads and no eligible standalone WINDOW_UPDATE read.

The [calibration and independent bounds](od7-local-160/observer-calibration.json) support a projected 906,258,552 raw bytes per full attempt. The registered forecast allows 1,468,006,400 bytes of temporary memory-backed storage, 256 MiB of persistent working space plus 64 MiB to drain and a separate 64 MiB reserve. Short counts over all marked GETs and short p99 shifts cannot establish the registered 491-GET tail criterion or observer neutrality. The next comparison uses fresh adjacent plain and instrumented runs under the [predeclared rules](od7-local-160/DECISIONS.md).

<a id="od7-160-placement-stop"></a>
#### 160.7. First paired control and the C/C1 placement stop

**B/Linux forward.** Each build completed 98,304 measured and 8,192 warmup GETs. All six marker checks passed in each build. Both between-build comparisons also passed all six checks. The maximum absolute p99 shifts across the two builds were 0.1984% unmarked and 0.2347% marked. The conservative upper bounds on CPU growth were 5.382% and 7.901% respectively. The second reader reproduced all four instrumented streams from the archived inputs, including the 491 tail positions. Of these, 462 were strict successor ACKs, seven were potentially strict and 22 were excluded. There were no gaps or ties at the cut. In this direction B reproduces the registered baseline.

**C/C1 forward.** The next plain process exited before preloading. The reported missing final CPU handshake was a consequence of this early exit. The [initial placement check](../../../../crates/hydracache-server/tests/support/imap_od7_fixed_owners.rs#L631) observed leader slot 0 in term 1 at epoch 3. The registered slot was 2. All three member views agreed and all 271 primary/backup pairs matched. The leader is part of the map digest. The evidence explains the rejection but does not establish why this election selected a different member. The [failure receipt](od7-local-160/placement-stop.json) records zero of eight blocks started, no warmup or measured GETs and an unchanged host network. All 22 exported files were recovered and checked before disposing of the retained private journal. This is a technical stop, with no C/C1 latency result from this pair.

**Continuity.** The first registration was closed. Its first B pair remains the only forward B result. The failed C plain attempt was retained, its instrumented counterpart and both reverse C attempts were withheld. After independent review the [continuation](../../../../scripts/imap/od7-h4-prime/continuation.py) sealed the 104 original files outside the expanded exports, the failed transfer, the disposal receipt and the prior decision. The new registration contains only previously unissued, independent positions 2, 3 and 5 in zero-based order. They are E forward (P then I), E reverse (I then P) and B reverse (I then P). All six registered references and every attempt field except scope and local ordinal match the originals. The [A/A admission reader](../../../../scripts/imap/od7-h4-prime/aa_campaign.py) requires both distinct dispositions per cell. C/C1 cannot re-enter through this continuation.

<a id="od7-160-follower"></a>
#### 160.8. The E/Linux marker stop

The fresh plain E/Linux forward control finished all eight blocks. The marked arm failed two of six p99 tests. Both misses were on physical follower 1. In each arm that follower served 16,324 requests, with nearest-rank p99 at position 16,161. The [follower replay](od7-local-160/e_follower.py) rechecked the same set of 4,081 IDs per block, stable placement, readiness, successful warmup and the absence of writes. [Exact ranks, block metrics and tail IDs](od7-local-160/e-follower.json)

| Follower 1 interval | Unmarked p99, ns | Marked p99, ns | Relative shift |
| --- | ---: | ---: | ---: |
| Schedule to reply | 1,302,712 | 1,396,901 | +7.230% |
| SDK start to reply | 1,238,310 | 1,330,849 | +7.473% |
| Schedule to SDK start, descriptive | 74,285 | 74,349 | +0.086% |

The lowest marked block p99 exceeded the highest unmarked block p99 for both reply intervals. From schedule the respective bounds were 1,357,628 and 1,333,382 ns. From SDK start they were 1,293,019 and 1,268,070 ns. One measured block had a multi-ID release burst under 100 µs. All drains ended within 0.827 ms. On the 163 positions above the marked SDK rank, request poll to response decode accounted for 260,341,187 of 262,122,303 ns inside the SDK (99.32%). These are sums on the same IDs. The unmarked arm has no corresponding poll and decode events. A separate causal attribution of the increase to an SDK, server or network interval is unavailable.

CPU rose from 3,006 to 3,104 ticks and passed the upper bound. Slopes for all finite k and the tail were −4.21 and −13.90 µs per slot unmarked, −4.54 and −14.73 marked. All four passed. The two follower failures still stop this cell. The instrumented forward run and both reverse runs stayed unissued. Consequently the E/Linux full strict-ACK fraction is unknown. Its short calibration and the small pooled p99 shifts cannot substitute for either the missing witness or the failed marker check. E is excluded from A/A, B→E and the related C4 branch.

<a id="od7-160-profiles"></a>
#### 160.9. Reverse B/Linux, same-ID intervals and A/A eligibility

The reverse B control used I then P. The largest between-build p99 changes in absolute value were 0.184% unmarked and 0.223% marked. The upper CPU growth estimates were 5.728% and 7.311%. Both builds passed their own marker checks. Both directions therefore passed all 24 between-build and 24 within-build p99 checks and all eight CPU bounds. Including the E marker stop, five full processes completed 491,520 measured GETs plus 40,960 warmups. The [joint ledger](od7-local-160/profiles.json) preserves all six original positions, their five completed profiles, the pre-load failure and six withheld profiles.

| B/Linux on I | Forward | Reverse |
| --- | ---: | ---: |
| Accepted / rejected TCP clock projections | 1,418,246 / 0 | 1,419,404 / 0 |
| Strict / potentially strict / excluded in the 491 | 462 / 7 / 22 | 465 / 6 / 20 |
| Marked GETs above 40 ms | 11 | 10 |
| Eligible standalone control reads / calls under B | 3 / 0 | 9 / 0 |
| Poll to dispatch, share of summed tail poll-to-decode time | 1.172% | 1.287% |
| Reply poll to decode, same denominator | 90.978% | 90.829% |
| Median lower bound on final write to prefix TX | 5.322 ms | 5.323 ms |
| p99 lower bound on final write to prefix TX | 40.003 ms | 39.936 ms |

Both marked arms had 49,152 GETs. In each, all 491 tail IDs had a complete application trace, a positive lower bound on the write-to-prefix interval, zero sensor gaps and no boundary tie. The two independent directions exceed the B baseline requirement of more than 24 strict cases each. The long interval is substantially after the server offers its response to gRPC. The observed data establish the baseline in B. They do not measure an E counterfactual or attribute every delay to a single cause. [Interval definitions and replay](od7-local-160/SEGMENTS.md) · [Forward IDs](od7-local-160/segments-forward.json) · [Reverse IDs](od7-local-160/segments-reverse.json)

Only A/Linux and B/Linux have the prerequisites for unmarked A/A. The independent audit matched the original transfer identities, both registrations, all status transitions, counts, CPU deltas and profile decisions. The new registration has eight attempts in the process order A B, B A, B A, A B. The other 32 positions are withheld. The [conditional follow-up](od7-local-160/FOLLOWUP.md) was fixed before these A/A observations. It distinguishes a possible A→B comparison of the two transports with the option inactive from an assessment of QUICKACK, which has no eligible candidate here.

<a id="od7-160-aa"></a>
#### 160.10. Unmarked A/A

Only A and B on Linux were eligible. All eight real pairs completed with 786,432 measured GETs plus 65,536 warmups. Each pair passed six integer checks on 49,152 GETs per arm including 16,500 at follower 0 and 16,324 at follower 1. The table shows the schedule-to-reply p99 in ns for the two internal arms. The maximum absolute percentage in each row is over all six comparisons, including the SDK clock.

| Policy | Round | First arm | Second arm | Maximum absolute change |
| --- | ---: | ---: | ---: | ---: |
| A | 1 | 5,834,842 | 5,836,907 | 0.0440% |
| A | 2 | 5,834,806 | 5,834,536 | 0.0302% |
| A | 3 | 5,807,711 | 5,837,501 | 0.5381% |
| A | 4 | 5,835,288 | 5,833,831 | 0.0306% |
| B | 1 | 5,834,426 | 5,833,030 | 0.0378% |
| B | 2 | 5,834,822 | 5,836,930 | 0.0538% |
| B | 3 | 5,835,302 | 5,837,151 | 0.0374% |
| B | 4 | 5,837,375 | 5,833,049 | 0.0763% |

A passed 4/4 and B passed 4/4 with no replacements. The largest deviation occurred on the all-owner SDK clock in A round 3. These 48 checks establish within-policy repeatability in the two admitted cells. They leave the other 32 planned positions withheld and cannot establish a latency budget verdict.

[All 40 dispositions and exact counts](od7-local-160/repeatability.json) · [Fresh Linux comparison](../../../../scripts/imap/od7-h4-prime/comparison/README.md) · [Continuous C4 controls](../../../../scripts/imap/od7-h4-prime/c4/README.md)

<a id="od7-160-comparison"></a>
#### 160.11. Fresh Linux comparison with QUICKACK disabled

Independent replay of all eight A/A archives reproduced the 40 dispositions and all 48 ranks. The approved follow-up was restricted to A→B. A broken relative link was fixed before comparison registration by adding one parent-directory component. The earlier document and both hashes are archived. The schedule, populations and criteria did not change.

Four new processes ran in order A, B, B, A on the plain build. Each ran eight unmarked blocks. All 393,216 measured GETs plus 32,768 warmups completed. The four aggregates below match internal arms within the same traversal. The denominator for change is always policy A (standard transport). B uses the new transport with the option disabled. Each schedule p99 is in ns over all 49,152 GETs. CPU uses the sum of user and system ticks for the four processes per successful GET.

| Traversal | Internal arm | A | B | B minus A | CPU per GET change |
| --- | --- | ---: | ---: | ---: | ---: |
| Forward | A | 5,836,477 | 5,834,081 | −0.0411% | +0.7321% |
| Forward | B | 5,833,539 | 5,836,334 | +0.0479% | +0.7976% |
| Reverse | A | 5,827,277 | 5,836,476 | +0.1579% | +0.3002% |
| Reverse | B | 5,836,290 | 5,835,316 | −0.0167% | +0.2333% |

The all-owner schedule differences changed sign in both matched arms. Their changes between traversals were +0.1989 and −0.0646 percentage points. The maximum absolute difference across all 24 p99 comparisons was 0.1764%. The corresponding within-policy drift reached 0.1847% in A and 0.0440% in B. CPU increases were seven to 24 ticks, each smaller than the conservative 32-tick uncertainty allowance on a single arm. There is no consistent directional change in schedule p99 here. No transport equivalence margin or Linux effect threshold was registered. The data cannot isolate the cost of the frame parser or measure the effect of enabling QUICKACK.

The independent reader matched both sets of 98,304 measured identities by block, ID, key, partition and owner, reproduced every difference, and rejected exchanged archives. All 64 CPU windows were present. Issued rates across the 32 measured blocks ranged from 1,745.168 to 1,745.179 GET/s. [All effects, drift and source hashes](od7-local-160/comparison.json)

<a id="od7-160-closed"></a>
#### 160.12. Continuous C4 calibration

The two successful Linux A/A cells permitted a separate diagnostic comparison of transports A and B on four continuously replenished slots. None of the C1 cells had both prerequisites. Those controls remain withheld at both sizes. C4 has its own schedule and cannot establish the C1 or QUICKACK claims.

**Fixture and controls.** A separate build was derived from the exact plain source archive. The [installer](../../../../scripts/imap/od7-h4-prime/c4/fixture_install.py) changes four server test support files in a disposable copy. The other 1,033 files, including product and SDK sources, match the plain input. Both local and release checks passed 66 fixture tests, including the registration and refill controls, with one ignored H3.4 export. Reintroducing the old loop that collected all ready responses before refilling broke the continuity test. The new build receipt has SHA-256 `27887bdf7901520a49a51a54d43076e1e60573d11a4df2d1b0a8e4e445e919d4`. Its binary pair is separate from the paced pair.

Each phase issues four initial requests with scheduled time zero. From the fifth request onward each collected completion is immediately followed in the event sequence by one release. That GET is charged from its predecessor's full completion time. Four final completions drain the window. The [reader](../../../../scripts/imap/od7-h4-prime/c4/reader.py) checks this sequence and independently verifies value length and digest, every ID, the size-bound reference, owner roles, CPU windows, network and ranks. The network sampler interval is 100 ms in C4 to cover short windows. All C4 arms have marks disabled.

**Short checks.** All four processes completed 16,384 measured and 4,336 warmup GETs in total. The independent replay matched 32 CPU windows and all refill sequences. There were 122 live network snapshots and at least three inside every measured window. The maximum raw export was 3,759,918 bytes, retained temporary storage 3,932,160 bytes and observed persistent consumption 14,487,552 bytes. The [calibration and forecast](od7-local-160/c4-calibration.json) retain 256 MiB for persistent work, 64 MiB for drain, a separate 64 MiB free reserve, 512 MiB of projected temporary space beyond its reserve and 1,536 MiB locally. A short change of +4.9869% on one 4 KiB arm has only 2,048 GETs per side. It has no standing in the full verdict.

<a id="od7-160-closed-results"></a>
#### 160.13. Full continuous C4 comparison

**Pass for A→B at both sizes.** All eight processes completed, with 786,432 measured GETs and 65,536 warmups. Each of the 64 measured blocks issued 12,288 GETs with continuous refill followed by a four-slot drain. The longest drain was 42.281358 ms. The record includes 128 CPU windows and 4,177 live network samples. There were no replacements or withheld C4 positions in this registration.

The table follows the actual order of pairs. Within each pair, the baseline is always policy A, even when policy B ran first. The matched internal arms each contain 49,152 GETs per policy. The decision uses the all-owner schedule-to-reply p99 in ns, with the one-sided integer test `20 × (B − A) ≤ A` and a positive baseline. CPU ticks cover the four processes. The change per GET uses equal counts on both sides.

| Bytes | Traversal | Arm | Policy A | Policy B | p99 change | CPU ticks A / B | CPU change |
| ---: | --- | --- | ---: | ---: | ---: | ---: | ---: |
| 128 | Forward | A | 4,835,379 | 4,842,168 | +0.1404% | 2,783 / 2,796 | +0.4671% |
| 128 | Forward | B | 4,814,619 | 4,809,998 | −0.0960% | 2,787 / 2,804 | +0.6100% |
| 4,096 | Forward | A | 7,035,124 | 7,153,413 | +1.6814% | 3,249 / 3,231 | −0.5540% |
| 4,096 | Forward | B | 7,139,792 | 7,101,113 | −0.5417% | 3,245 / 3,248 | +0.0924% |
| 4,096 | Reverse | A | 7,133,041 | 7,196,439 | +0.8888% | 3,212 / 3,232 | +0.6227% |
| 4,096 | Reverse | B | 6,957,214 | 7,204,899 | +3.5601% | 3,218 / 3,234 | +0.4972% |
| 128 | Reverse | A | 4,819,235 | 4,821,425 | +0.0454% | 2,804 / 2,787 | −0.6063% |
| 128 | Reverse | B | 4,831,725 | 4,822,715 | −0.1865% | 2,808 / 2,770 | −1.3533% |

All eight primary comparisons passed. At 4 KiB the largest rise occurred in the reverse B arm. Between traversals that arm's baseline fell by 2.5572% while the candidate rose by 1.4615%. The largest increase on any of the descriptive clocks was +3.6875% for all owners from SDK start on the same arm. CPU differences ranged from −38 to +20 ticks and changed sign. The result meets the registered diagnostic limit for these two transports with the option inactive. It does not settle the effect of enabling QUICKACK, the C1 controls or the absolute read budget.

[All clocks, followers, CPU and receipts](od7-local-160/c4.json) · [Registered populations and stopping rule](od7-local-160/FOLLOWUP.md#непрерывный-c4)

<a id="od7-160-disposition"></a>
#### 160.14. Diagnostic decision and handoff

**Partial result. H4′ does not admit the socket policy to I5.** The owner-approved R8 timer was used throughout the paced measurements. The original 200 µs configuration, the balanced physical map and the measured placement were controls. This result is limited to the tested topology, binaries and fixed rate. The absolute read budget remains undecided.

| Registered question | Evidence and decision |
| --- | --- |
| Does the dependence on planned distance weaken? | Yes for the registered C and E fits. All 16 slopes passed. In the two plain unmarked traversals E had schedule p99 of 1.3166 and 1.3109 ms, B had 5.8329 and 5.8342 ms. These are observations before the comparison gate. |
| Are strict cases rare under the combined policy? | Open. The two full B controls show 462 and 465 strict cases out of 491 apiece. The E follower 1 marker shifts of +7.230% and +7.473% stopped the paired measurement before the instrumented run. Neither a short capture nor the slope can supply the missing E denominator. |
| Did the C1 stalls after a separate WINDOW_UPDATE disappear? | Open. The D and E forward marked arms had only four WINDOW_UPDATE calls each, too few to establish ten qualifying reads per arm. C/C1 stopped on placement. An absence of long samples under D and E cannot establish the registered claim. |
| Are the policies repeatable? | A/Linux and B/Linux each passed four of four. All eight other cells were withheld. The fresh A→B measurements concern the transport with QUICKACK disabled. They give no B→E effect estimate. |

**Next action.** Retain the failed controls. Reproduce the marker penalty locally with independent switches for SDK events and server events, and verify the full recorder again. Exercise the leader mismatch before warmup. Size a fresh C1 registration for adequate exposure in each marked arm without extending a window after observing it. A new external series needs its own registration and authorization. Keep the 64-byte member RTT decision and the local reference separate from the fixed-rate observations. No changes were made to product behavior, the latency budget, the read cap, the two durable witnesses, ADR-0024, A/A ±5% or the storage reserve. No I5, B4, D4, commit or push.

[Next controls](od7-h3-fixture-and-h2-process-plan.md#od7-160-next) · [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-160) · [Pipeline state](od7-pipeline-status.md#od7-status-160) · [Offline kit](od7-local-160/README.md)

<a id="od7-160-preserved"></a>
#### 160.15. Audit, accounting and preservation

The [accounting ledger](od7-local-160/accounting.json) covers all 66 issued attempts, including early stops. In 62 GET runs with completed windows, 428 measured blocks accounted for **4,493,312 measured GETs plus 387,068 warmups**. Each of these windows completed its planned requests with zero terminal failures. This volume includes the failed E/Linux marker comparison. Successful replies do not grant eligibility. The ledger separately retains two superseded calibration attempts, one timer-only control and the C/C1 placement stop before warmup. Unissued decisions remain in their stage registries. No latency distribution combines these populations.

The independent reviewer recomputed 384 p99 values from 32 observation, A/A and Linux comparison attempts. The [full C4 replay](od7-local-160/c4-independent.json) matched all eight original exports, including 786,176 measured refills, 65,280 warmup refills and 512 final completions across the measured and warmup windows. The tester's first readback wrapper used the wrong name for its own status field. Its failed log and corrected comparison are both retained. No measurement was rerun to repair a reader.

All 70 transfers were checked against the originating manifests, including four build exports. All three measured binary pairs were archived and restored before the corresponding temporary directories were released. The final receipts report no remaining fixture process or recorded namespace task, and the original supervisor remained active and unchanged.

The 11 ZIP parts contain 2,760 distinct file paths. A fresh restore checked all 6,219 exported files across the 70 transfers and reproduced the complete accounting ledger. All parts and the external list were read back from a separate copy. The SHA-256 of `SHA256SUMS` is `46350808e969801b055fff632cecb26d3b25fb4866e5f899858a511004422598`. Recomputing the E follower breakdown and both B tail analyses from that restore reproduced all three published JSON files byte for byte. [Integrity manifest](od7-local-160/verification.json) · [Offline procedure](od7-local-160/README.md)

**Final review.** Independent review of the restored set matched all 66 attempts and all 70 transfers. Recalculation of the 96 full C4 p99 values, CPU deltas, refills and drains reproduced the eight primary decisions. The review accepted the diagnostic record with the stops in §160.14 intact.

<a id="od7-repeat-161"></a>
### 161. H4′ follow-up after the marker and placement stops

17 December 2026. The owner authorized a new diagnostic series after local checks. The [registered follow-up](od7-local-161/PROTOCOL.md) keeps the absolute Linux timer and the physical map. It separates client stages, server events with a minimal identity link and both sources together. In C1 the block length is fixed before sampling. The earlier attempts, including the E/Linux follower 1 marker failure and the C/C1 pre-warmup stop, stay closed. No result from this section is a qualification receipt.

<a id="od7-161-local"></a>
#### 161.1. Independent baseline and local acceptance

The [independent reconstruction](od7-local-161/historical.json) used six original §160 exports. On E/Linux follower 1, each arm contained 16,324 requests. At rank 16,161 the schedule p99 rose from 1,302,712 to 1,396,901 ns (+7.2302%) and the SDK p99 from 1,238,310 to 1,330,849 ns (+7.4730%). Schedule to SDK start rose by 64 ns (+0.0862%). The C/C1 stop had the correct 271 primary/backup pairs and leader 0 instead of 2. There were no blocks or preload. D and E in C1 had the same four and ten marked WINDOW_UPDATE calls across the two traversals. With 28 calls per 106,496 GETs including warmup, scaling to 139,264 GETs suggests about 36.6 calls in the whole run. The acceptance unit remains a separate eligible read within **each measured marked arm**.

The [fixture installer](../../../../scripts/imap/od7-h4-prime/repeat/fixture_install.py) applied only to independent copies of the exact §160 inputs. It starts slot 2 first, then 0 and 1, while preserving vector indexing by physical slot. The existing pre-load check still requires leader 2. Start order alone cannot guarantee election. In the server-only control a minimal SDK record binds each ID to the connection generation and correlation number without stage timestamps. That record contributes to the cost of the control. Both the environment and the registered plan specify the sensor mode, with no stages in the warmups or internal A arms. [Reader](../../../../scripts/imap/od7-h4-prime/repeat/reader.py) · [C1 and Linux observer](../../../../scripts/imap/od7-h4-prime/repeat/reader_observer.py)

The unchanged fixture passed 64 tests. Both final traced Linux inputs passed 68 tests each with one ignored H3.4 export and 49 filtered tests apiece. Both passed Clippy with warnings denied. The first Cargo command had two positional filters. The corrected invocation passed both filters to the test harness. Earlier Clippy runs rejected duplicate dispatch branches and a constant assertion in the old observer. We combined the identical plain branches and moved the Linux-only check into a constant block in the disposable observer. The failed logs are retained. The installer, reader and sequence suites passed 3, 12 and 4 tests. The tester independently passed 12 synthetic and 7 implementation checks. Three locally reconstructed receipts covered both sources, SDK alone and server events with identities. Negative controls rejected the wrong leader, a changed mode, an empty server export, a foreign generation and a hidden warmup identity. The B/Linux positive control rejects 24 strict cases and accepts 25. These local checks authorize diagnosis only. [Local record](od7-local-161/local.json)

The resource check found four isolated cores, a separate housekeeping set and no other fixture process. Four 350 ms controls recorded 176.096–177.396 ms of runnable wait with 58–87 slices. The persistent volume had 908 MiB free and the temporary volume had more than 30 GiB free before both builds. The protected 64 MiB free floor, 64 MiB drain allowance and independent temporary reserve apply on every run. The diagnostic network still requires six directed filters at 99,968 ns per direction. No inference about the R9 application RTT follows from that configuration.

<a id="od7-161-sampling"></a>
#### 161.2. First registration and network sampling stop

The two [release builds](od7-local-161/builds.json) checked 1,038 and 1,273 input files. Each had its own temporary directory and binary pair. The first plain calibration had seven registered positions. Slot zero was the E/Linux SDK-only control. All 4,096 measured and 1,084 warmup GETs completed. The two marked blocks each produced 347, 340 and 337 SDK identities on slots 0, 1 and 2. Server stages were absent. This is a technical stop.

All seven live network snapshots missed the four measured windows. The median spacing was 1,003.658 ms, compared with window durations of 586.244–586.249 ms. The tester reproduced the gap from the original archive and verified the clocks, phase identity, six p99 values and both 127-tick CPU totals. Neither the short p99 shifts nor the CPU uncertainty determined this stop. The missing in-window observations did. We retained the [failed attempt and six unissued positions](od7-local-161/sampler-stop.json) outside all subsequent populations.

The [sampling amendment](od7-local-161/SAMPLING.md) applies a 100 ms delay after a snapshot on short P and I calibrations. Collection itself adds to this interval. Full runs retain the one-second delay. All stages must now have at least one complete sample inside **every** measured window. The additional negative control removes the sample from one window in each profile and rejects incomplete coverage. The updated 20 local controls passed. After substituting the registration name, the first and second short controllers differ only in the sampling delay. Both original build receipts are unchanged.

<a id="od7-161-calibration"></a>
#### 161.3. Short controls and full registration

A fresh [seven-position registration](od7-local-161/calibration.json) completed 28,672 measured GETs plus 7,588 warmups. Every measured block contained five to seven complete live snapshots, 177 in all from 375 snapshots. The two lighter E/Linux modes separated SDK timing from server timing with its required ID bridge. Only the five full modes may advance to the instrumented build. Short controls establish coverage and sizing. They do not measure admissible overhead.

The full plain registration `82f6394c0c9960c175c56aca384ddde82637899b992b00fe0e3a75347a8c0daf` matches the offline schedule. All 224 warmup and measurement windows bind the source mask, logical operation count and owner map to the same leader slot. The forward order is E/Linux SDK, server, both, B/Linux both, then B, D and E on C1 with both sources. The second traversal reverses those positions and flips the internal arm order. Each measured C1 block has 16,384 GETs. The forecast of 346,779,744 bytes for the largest plain export fits the 2 GiB local allowance including the three-copy margin.

<a id="od7-161-forward"></a>
#### 161.4. Forward E/Linux controls and the first binding stop

The independent reader and the reviewer reproduced the first two source comparisons. The [block replay](od7-local-161/marker_effect.py) checks the owner slot of each operation ID in every measured block, including the third comparison. The same 12,288 IDs per block went to the same physical owners in all three modes. Each row compares the marked arm with its own unmarked arm on the **same socket policy**. Each pair of percentages gives the shift in nearest-rank p99 from schedule and from SDK start, respectively.

| Sources | All | Follower 0 | Follower 1 | CPU ticks, off → on | p99 in tolerance |
| --- | ---: | ---: | ---: | ---: | ---: |
| SDK | +0.322%, +0.254% | +1.303%, +1.325% | −3.351%, −2.647% | 2,999 → 2,994 | 6/6 |
| Server with ID bridge | +5.320%, +5.671% | +6.511%, +6.713% | +4.636%, +4.918% | 3,001 → 3,093 | 2/6 |
| Both | +4.566%, +4.644% | +3.581%, +4.225% | **+5.311%, +5.296%** | 3,001 → 3,093 | 4/6 |

With both sources, physical follower 1 again fails both checks from [§160.8](#od7-160-follower). Among 16,324 observations per arm, rank 16,161 moved from 1,295,636 to 1,364,452 ns from schedule and from 1,231,919 to 1,297,157 ns from SDK start. The descriptive p99 from schedule to SDK start fell from 74,592 to 74,317 ns. Even the lowest marked block p99 inside the SDK exceeded the highest unmarked block by 740 ns. From schedule the block ranges overlapped by 989 ns. These ranks can select different requests.

The server path with its ID bridge already exceeds the tolerance on its own. Its additional 92 CPU ticks split into +1 for the generator and +26, +26 and +39 for physical members 0–2. With both sources those deltas were +3, +23, +19 and +47. All three CPU bounds and all 12 slope checks passed. The second traversal remains a drift control. The first full-mode miss permanently withholds E/Linux from instrumented observation, A/A and a Linux B→E effect estimate in this registration. The shift cannot identify the cost of a single server event or establish the rate of strict ACK cases for E.

<a id="od7-161-c1-forward"></a>
#### 161.5. Forward B/Linux and C1 controls

B/Linux passed all six checks. Its schedule p99 over all owners was 5.8363 ms off and 5.8331 ms on. All six changes were below 0.060% in magnitude. This permits testing the positive control if its reverse also passes.

Each C1 arm finished 65,536 measured GETs. In the last two columns, each pair describes the unmarked and marked arms. The SDK intervals are descriptive. A slow SDK response does not itself link a WINDOW_UPDATE, an ACK and the transmission of a response.

| Policy | p99 in tolerance | CPU ticks | Marked WINDOW_UPDATE successes | SDK responses ≥25 ms | SDK p99.99 in ms |
| --- | ---: | ---: | ---: | ---: | ---: |
| B | 6/6 | 3,999 → 4,125 | Disabled | 25 / 17 | 41.087 / 40.975 |
| D | 6/6 | 3,975 → 4,142 | 18 | 0 / 0 | 1.884 / 1.992 |
| E | 4/6 | 3,992 → 4,198 | 18 | 0 / 0 | 1.911 / 1.994 |

E/C1 had sufficient successful calls for the plain count check. On follower 0, with 22,020 GETs per arm, schedule p99 increased from 916,729 to 965,118 ns (+5.278%). SDK p99 increased from 898,449 to 948,969 ns (+5.623%). Both exceed the limit even though the corresponding all-owner changes are +2.431% and +2.603%. The CPU bound passed. This stops E/C1. We cannot count its 18 successes as 18 independently linked reads. The E policy now lacks a comparison path in either mode, including follow-up C4. The independent B and D controls retain their own decisions. No reverse run can replace a forward failure.

<a id="od7-161-plain"></a>
#### 161.6. Mirrored observations and eligibility

All 14 full plain positions completed. The [registered decisions](od7-local-161/observations.json) cover 1,572,864 measured and 114,688 warmup GETs. The tester replayed the 14 compressed exports, recomputed all six p99 values per position, CPU, timing, call counts and the eligible set with zero discrepancies. Of 1,777 live samples, 983 lay fully inside measured windows. Each of the 112 measured windows had at least one. All 14 CPU comparisons and all 24 E/Linux slopes passed. The largest absolute slope was 26.052 µs per slot. Fourteen of 84 p99 checks missed. A single miss is binding.

| Cell | Forward and reverse p99 checks passed | Reverse schedule p99 in ms, off → on | Reverse CPU ticks, off → on | Decision |
| --- | ---: | ---: | ---: | --- |
| E/Linux SDK | 6 + 6 | 1.3223 → 1.3232 | 3,017 → 3,025 | Diagnostic only |
| E/Linux server with ID bridge | 2 + 4 | 1.3163 → 1.3729 | 3,012 → 3,111 | Follower 0 missed twice |
| E/Linux both | 4 + 3 | 1.3036 → 1.3693 | 3,016 → 3,108 | Follower 1 missed twice |
| B/Linux both | 6 + 6 | 5.8330 → 5.8360 | 2,996 → 3,099 | Advance |
| B/C1 both | 6 + 5 | 0.8804 → 0.9050 | 4,003 → 4,140 | Follower 1 missed in reverse |
| D/C1 both | 6 + 6 | 0.8770 → 0.8984 | 4,026 → 4,153 | Advance |
| E/C1 both | 4 + 6 | 0.8813 → 0.8996 | 4,010 → 4,137 | Follower 0 missed forward |

The [per-block results](od7-local-161/marker-effect.json) reproduce all 84 comparisons and verify a single owner sequence per mode across positions. With SDK-only marks the CPU deltas were −5 and +8 ticks. Server events with the ID bridge added 92 and 99 ticks. Both sources added 92 ticks in each traversal. In reverse, server events with the bridge shifted follower 0 by +6.340% and +6.366%. With both sources follower 1 shifted by +6.606% and +6.763%, and the pooled schedule p99 by +5.036%. This points to the server event path as a useful place to reduce measurement cost. The affected follower differs by mask. Neither the ID bridge alone nor the order of specific server events was isolated.

In reverse B/C1, follower 1 SDK p99 moved from 881,967 to 927,146 ns (+5.123%). This excludes the C1 positive control from the instrumented series. There were 17 and 25 SDK intervals of at least 25 ms in the two reverse B arms, for 84 across both traversals. Both reverse D and E recorded 28 marked WINDOW_UPDATE successes apiece. Neither D nor E showed a 25 ms SDK interval over its 262,144 measured GETs. Even a clean D replay cannot establish the registered B/C1 linkage. The new placement order kept leader 2 throughout all 14 positions. This provides a successful control for this series without quantifying how often an election would otherwise differ.

<a id="od7-161-instrument"></a>
#### 161.7. Instrumented calibration and paired registration

Only B/Linux and D/C1 remained eligible. Their [short instrumented controls](od7-local-161/observer-calibration.json) finished all 8,192 measured and 2,168 warmup GETs. An independent replay checked both exports, including their decoded streams. All eight measured windows had six or seven complete probes, 52 of 118 live samples in total. Neither short control is evidence about the long-tail fraction or the number of qualifying control reads in a full arm.

The measured raw exports were 37,400,410 and 36,327,814 bytes. The larger scaled estimate was 32 × 36,327,814 = 1,162,490,048 bytes. Three copies fit the 4 GiB instrumented limit. The reserved temporary space was 1,900,019,712 bytes with independent free-space checks. The persistent working allowance remained 256 MiB with a separate 64 MiB drain allowance and a protected 64 MiB reserve.

The eight positions bind the [plain](od7-local-161/builds.json) registration `28318f188948461dc835f00390d85c5f54806a293d5eb6004051adb71eeff1a2` and instrumented registration `6823099919cb5c4b8caf826d3c97ccf9163d58e9ac6a5d54347778386aaa90f7` to 128 warmup and measurement windows. The order is B/Linux P→I, D/C1 P→I, D/C1 I→P, B/Linux I→P. P is the baseline in both directions. Each position must pass its own marker check before comparing like arms across builds. A failed gate withholds subsequent dependent positions.

<a id="od7-161-incident"></a>
#### 161.8. Forward pair and leader stop

The [forward B/Linux pair](od7-local-161/forward-pair.json) passed its two internal marker checks and all 12 same-arm comparisons between builds. CPU moved from 3,037 to 3,085 ticks unmarked and from 3,134 to 3,271 marked. Both upper bounds passed with the 32-tick uncertainty on each side. The largest like-arm p99 shift was +0.258%. Each build contributed 98,304 measured GETs. Every measured block contained seven complete network probes.

The independent decoder replay matched the stored event streams after decompression. Of 491 observations above rank 48,661 in the instrumented marked arm, **467 were strict, six potentially strict and 18 excluded**. There were no sensor gap incidents. This establishes the forward B/Linux positive control for the registered ACK criterion.

**Technical stop in position 2.** The first paired D/C1 plain attempt selected leader 0 even though the fixture invoked process creation for slot 2 first. The [initial placement evidence](od7-local-161/placement-stop.json) shows that the 271 primary/backup pairs exactly match. The effective placement digest differs because the leader is part of it. The fixture rejected that placement before preload or warmup. Exit code 101, zero of eight blocks, zero measured GETs and no server rows. The controller's missing final grid handshake follows from this early exit. The underlying cause of the election outcome is unknown. All 22 exported files were independently verified. Prioritizing startup does not guarantee a particular election.

Positions 3–7 were never issued in this registration. All D/C1 positions are closed. The tester and reviewer verified the original exports, and the reviewer accepted an independent registration for the two outstanding B/Linux controls under [the technical stop rule](od7-local-161/PROTOCOL.md) and [the earlier continuity decision](od7-local-160/DECISIONS.md). These are the original logical positions 6 and 7, I then P. The five unissued positions stay in the first ledger. No measured row may be replaced. The elapsed gap precludes treating both traversals as one uninterrupted sequence. Admission to A/A still requires both directional comparisons and a replay of both registrations.

<a id="od7-161-order"></a>
#### 161.9. What the launch order proves

The [replay of 27 initial placements](od7-local-161/placement_order.py) ends at the rejected D/C1 attempt. In all 27 triples the three main threads had equal start ticks. A finer timestamp records an attestation after a successful grid drive cycle. [Observed order by attempt](od7-local-161/placement-order.json) shows that the earliest such witness belonged to slot 0 six times, slot 1 thirteen times and slot 2 eight times. The chosen leader was slot 2 in 26 cases.

At the rejected placement, the grid witnesses arrived in order 1, 2, 0 at relative times 0, 780,918 and 995,415 ns. The initial leader was 0 in term 1, epoch 3. Seven other triples had the same witness order and elected slot 2. This observation cannot distinguish listening readiness, delivery of the first election messages or the outcome of an individual vote. These 27 triples cover multiple profiles and window sizes. They provide no estimate of the probability of a different election.

The [startup sequence](../../../../crates/hydracache-server/src/grid_host.rs#L280) starts the drive and cluster transport before the explicit campaign. The [bootstrap choice](../../../../crates/hydracache-server/src/grid_host.rs#L1541) uses the minimum voter ID. The local path does not wait for proof that all three transports are ready. The [test overlay](../../../../scripts/imap/od7-h4-prime/repeat/fixture_install.py) changes invocation order. It cannot certify readiness or guarantee an election outcome. A local test should timestamp listener readiness, first outbound message, delivery, votes and transition to leader on each process, then vary startup delays in a fixed schedule. Retain the same leader check before any warmup.

<a id="od7-161-server"></a>
#### 161.10. What to change in the next local observation control

The [independent volume replay](od7-local-161/event_volume.py) checks each marked block against its export manifest. The [counts before and after filtering](od7-local-161/event-volume.json) include background events. Dividing by the GET count describes the aggregate work over the window. It does not imply a fixed number of events per request.

| E/Linux marked arm | Measured GETs | Server records written | Exported rows | Exported send events | Dropped |
| --- | ---: | ---: | ---: | ---: | ---: |
| Server, forward | 49,152 | 1,382,738 | 872,442 | 528,264 | 0 |
| Server, reverse | 49,152 | 1,382,836 | 872,494 | 528,314 | 0 |
| Both, forward | 49,152 | 1,382,662 | 872,376 | 528,194 | 0 |
| Both, reverse | 49,152 | 1,382,614 | 872,358 | 528,180 | 0 |

Roughly 28.13 server records were written per measured GET and 60.55% of exported rows were send events. The [trace writer](../../../../crates/hydracache-cluster-raft/src/od7_read_trace.rs#L145) acquires the capture lock before formatting records. [Selection of exported rows](../../../../crates/hydracache-server/tests/support/imap_od7_ax42_support.rs#L1311) occurs later. Discarding more rows at export would leave the original in-window formatting cost. These measurements do not apportion latency to individual event types.

A useful local experiment is a bounded, preallocated buffer of typed records in a disposable diagnostic build. Retain the original monotonic timestamp, request identity, epoch, role, correlation and ordering. Serialize after drain with collection disabled. On a deterministic input compare the event multiset, required ordering, joins, counters and derived verdicts. Overflow, duplicate or missing events and a late event from the previous epoch must all prevent admission. Keep the existing implementation as the control. Test startup separately before combining the two changes. No such change was made to the measured builds.

<a id="od7-161-mirror"></a>
#### 161.11. Independent continuation of B/Linux

The [continuation rule](od7-local-161/CONTINUATION.md) binds the first three exports, their two checked copies, the journal disposal and the unissued positions. Two local previews initially failed to distinguish the observed leader digest from the expected one and to preserve the original field order for hashing. The [continuation reader](../../../../scripts/imap/od7-h4-prime/repeat/followup/resume.py) now verifies both digests in their original encoding. The eight continuation tests, 11 A/A controls, review and real archived preview passed. The new registration `401eff2d65303dda5501bd35af27adefe61e5e013dcd7564eabb10cf89df995c` preserves the old reference files byte for byte. Only scope and local position changed. The reverse sequence began 632.066 seconds after the forward sequence finished.

[Both registrations and all logical positions](od7-local-161/profiles.json) were checked together. The reverse I→P run passed both marker controls. CPU in baseline P versus I was 3,021 → 3,083 ticks off and 3,126 → 3,246 on. All 12 reverse p99 comparisons passed. The largest absolute change in reverse was 0.202%. Across the two traversals the like-arm comparisons passed 24/24 and all four CPU bounds. The B/Linux positive control replicated.

| Instrumented marked B/Linux | Strict | Potentially strict | Excluded | Population | Sensor gap incidents |
| --- | ---: | ---: | ---: | ---: | ---: |
| Forward | 467 | 6 | 18 | 491 | 0 |
| Reverse | 469 | 4 | 18 | 491 | 0 |

Only B/Linux met the prerequisites for [four fresh A/A rounds](../../../../scripts/imap/od7-h4-prime/repeat/followup/aa.py). Their physical registration `5b1ee06bfb3e22fd5726309ad1ea4a10041cfb6a45b22aee982a12077f1ceb93` fixes the original plain build, 49,152 GETs per arm, all sensors off and the orders `ABBABAAB`, `BAABABBA`, `BAABABBA`, `ABBABAAB`. None of the four other full-source cells has an eligible round.

<a id="od7-161-aa"></a>
#### 161.12. Repeatability without markers

The independent replay covered [all four B/Linux rounds](od7-local-161/aa.json) from the compressed exports. All 393,216 measured and 32,768 warmup GETs succeeded. Both arms used the same policy with QUICKACK disabled. All sensors were off. All 28 placement checks per round found leader 2 and the same 271 primary/backup pairs. Every measured block contained seven complete network probes.

| Round | Order | Schedule p99, ns, arm A | Schedule p99, ns, arm B | Largest absolute shift across six p99 | CPU ticks, A / B |
| --- | --- | ---: | ---: | ---: | ---: |
| 1 | ABBABAAB | 5,836,685 | 5,835,716 | 0.043663% | 3,017 / 3,016 |
| 2 | BAABABBA | 5,821,647 | 5,833,860 | 0.226665% | 3,008 / 3,007 |
| 3 | BAABABBA | 5,824,800 | 5,835,003 | 0.175165% | 3,016 / 3,028 |
| 4 | ABBABAAB | 5,835,689 | 5,827,998 | 0.153464% | 3,040 / 3,038 |

**B/Linux passed 4/4 with all 24 checks in tolerance.** The 16 possible rounds for the other four cells were withheld before registration. The result establishes repeatability of this particular control at its fixed load. It gives no effect estimate for enabling QUICKACK and no absolute budget verdict.

<a id="od7-161-decision"></a>
#### 161.13. Diagnostic decision and handoff

**Partial result. The B/Linux control is accepted. The effect of enabling QUICKACK remains open.** The independent checks cover the frozen set of [33 physical attempts](od7-local-161/accounting.json). Of these, 25 passed their specific checks, six completed with a measured p99 miss and two stopped on technical evidence. The 216 executed blocks yielded 2,400,256 measured GETs plus 191,064 warmups. These totals include the initial 4,096 measured and 1,084 warmup GETs excluded for missing in-window samples. The placement stop contributed zero GETs. Numbers from earlier sections are outside these denominators.

| Question | Decision |
| --- | --- |
| Can the unmodified measurement trace be used for E? | No. Both Linux traversals missed the follower 1 limit with full observation. The forward E/C1 missed the follower 0 limit. The lighter SDK-only control cannot certify the full path. |
| Does packet evidence reproduce the B/Linux mechanism? | Yes, in both full observations. The strict lower counts were 467 and 469 of 491. The full E/Linux fractions remain unmeasured. |
| Did longer C1 windows solve the coverage problem? | They supplied 18 and 28 marked calls for each of D and E. Distinct qualifying reads and their causal ordering relative to ACK and TX remain unproved. B/C1 failed its reverse marker check, D/C1 stopped on placement and E/C1 failed forward. |
| Does prioritizing process creation fix placement? | No. Slot 0 was elected once with all 271 owner pairs intact. The observation does not establish a specific election race. |
| Is the socket policy ready for I5? | No. Neither mode has the required B and E admissions. The unmarked B→E comparison, follow-up C1 and continuous C4 at both sizes were withheld. No effect size, deployment requirement, absolute budget decision or qualification follows. |

The [implementation plan](od7-h3-fixture-and-h2-process-plan.md#od7-161-next), [hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-161) and [pipeline ledger](od7-pipeline-status.md#od7-status-161) give the next two local controls. Check the cost of retaining server events and the readiness of transports before the first election independently. Keep the existing source and startup checks as controls. Preserve R7(a), R8, R11, the four-pair ±5% test, the 500 ms read bound, ADR-0024, the protected 64 MiB reserve and the original budget. R9 and valid local and member measurements remain separate prerequisites for an absolute read decision.

<a id="od7-161-archive"></a>
#### 161.14. Acceptance, preservation and closure

**Accepted as a partial diagnostic result.** The independent reviewer streamed 35 source archives and reproduced 264 nearest-rank p99 values from 22 full attempts, two arms and six metrics. The tester independently verified the observation decisions, both B/Linux profile comparisons, both strict classifications and the four A/A rounds. [Checks and input hashes](od7-local-161/checks.json)

There are 44 physically registered positions across the original and subsequent registrations. Of these, 33 launched and 11 remained unissued in their original registrations. Two of those 11 were separately registered and launched in the mirror. They are already counted among the 33. The 16 possible A/A rounds screened out before registration are separate. The first calibration stop and the D/C1 election stop each have a separate journal receipt in addition to the 31 ordinary receipts.

The [recovery guide](od7-local-161/README.md) and [verification inventory](od7-local-161/verification.json) cover ten archive parts totalling 1,170,142,665 bytes. Their checksum list has SHA-256 `4e5b160e98a4f2d56862afb7792454d0f16f441c3ac6c661d075e46edfc0664a`. All parts and the list were read back from the second copy. A fresh combined restore checked 1,344 unique entries, then expanded 35 primary exports with 3,208 files. The attempt census, marker ranks, server volume and placement order all matched. The first supplemental admission replay needed nine synthetic inputs that the ordinary restore leaves inside its nested test archive. After verifying and restoring those inputs, both the mirror and A/A decisions reproduced from the recovered evidence.

Both binary pairs were saved and checked before releasing the two temporary instances. Cleanup verified 30 exports in the plain instance and five in the instrumented one. Both receipts report the same active supervisor state before and after, zero remaining fixture processes and zero tasks in the recorded namespaces. This stage made no product or contract change and ran no qualification. No commit or push was made.

<a id="od7-local-162"></a>
### 162. Local recorder and election experiments after section 161

17 December 2026. [Task](od7-h3-fixture-and-h2-process-plan.md#od7-161-next) · [Registered local protocol](od7-local-162/PROTOCOL.md) · [Pipeline](od7-pipeline-status.md#od7-status-162)

#### 162.1 Scope and evidence

The architect and the independent tester reproduced the six E/Linux observations and the 27 starts from [§161](#od7-repeat-161). The two passes gave 6+6 of six ranks inside the tolerance for SDK, 2+4 for server plus identity linkage and 4+3 for both. In four marked arms 196,608 measured GETs generated 5,530,850 raw rows. The historical export retains 3,489,670 of those, including 2,112,952 send events. It cannot reconstruct every historical raw row. The new local archives retain the unfiltered TSV separately for each member.

Each disposable tree starts from the same 1,038 pinned files. The [local entry](../../../../scripts/imap/od7-h4-prime/repeat/local/install_local.py) limits the diagnostic to loopback. Three real member processes share a machine with the generator. There is no 200 µs delay injection or exclusive allocation of physical cores. The controller checks identities and affinities before and after the GETs. It checks all 271 owner pairs, the prescribed leader and the registered work. The native schedule digest includes the isolation flag and sensor metadata. The [independent comparison](../../../../scripts/imap/od7-h4-prime/repeat/local/audit/historical_schedule.py) reconstructs each original digest with its own dispatch fields and identical slots. The off control uses the both reference with both arms unmarked and the A/A stage. No §161 position was reissued.

<a id="od7-162-start"></a>
#### 162.2 Can election traffic precede a listener?

Four starts used the original 2 → 0 → 1 process order. One listener at a time was delayed by 400 ms. A strict witness requires a unique vote submission and return, a connection error without an HTTP response and both timestamps before the recipient begins binding. In the passive runs, slot 2 received two such errors for slot 0, on PreVote and Vote, 404.081 and 402.063 ms before bind. Its Vote to slot 1 failed 46.242 ms before bind. Two repeated PreVote groups in the slot 1 delay run remain ambiguous. All four passive runs still elected slot 2 in term 1.

Only after those witnesses had been verified did a second series wait for all three listeners before allowing the first Raft tick and the explicit campaign. Each entry below is a fresh start. The counts cover recorded vote returns in the four ordinary cases, excluding missing-member and missing-witness controls.

| Delay | Passive strict failures | Passive leader / term | First barrier leader / term | First barrier HTTP 200 returns |
| --- | ---: | --- | --- | ---: |
| None | 0 | 2 / 1 | 2 / 1 | 8 |
| Slot 0 | 2 | 2 / 1 | 2 / 1 | 12 |
| Slot 1 | 1 | 2 / 1 | 0 / 1 | 20 |
| Slot 2 | 0 | 2 / 1 | 0 / 3 | 36 |

All 76 observed returns under the first barrier were successful. Two runs nevertheless failed the initial leader check. Those refusals exited before the normal recorder close on all three members, so the traces for the two rejected starts are prefixes. Omitting member 0 stopped the harness, and omitting the first tick witness for slot 1 failed admission after stable ownership. All ten runs recorded zero preload, warm-up and measured GETs. The [archive reader](../../../../scripts/imap/od7-h4-prime/repeat/local/replay_start.py) checks the native verdict independently of the timeline. These results establish that early connection attempts are possible. They do not establish why the earlier D/C1 start in §161 elected slot 0.

The first barrier waited **after** the interval had delivered its first deadline. In the two rejected starts slot 0 waited 399.554 and 402.544 ms. Its first outgoing PreVote followed its first recorded Raft tick by only 611 and 239 µs, respectively. A 50 ms interval can accumulate expired deadlines during that wait. This first observer only recorded the first tick, so it cannot count the catch-up calls.

<a id="od7-162-timer"></a>
#### 162.3 Moving the listener wait before interval creation

The [supplemental registration](od7-local-162/STARTUP-TIMER.md) used the same [timer observer](../../../../scripts/imap/od7-h4-prime/repeat/local/startup_v2/install.py) in a fresh control and a fresh candidate. Only the grid host Rust source differed. S1 waits after the first interval poll. S2 waits before creating that interval. Both retain the 50 ms grid, voting rules, explicit campaign gate, predetermined map and process order. The original ten starts are separate.

The observer brackets the timer origin and records the actual deadline offset, entry and return of the first 16 Raft ticks per member. A deadline counts when the latest possible origin plus its offset was at or before that member's barrier release, and the corresponding call returned. This excludes the immediate first tick. All 384 ordinary calls returned successfully. No timing interval straddled the decision boundary.

| Delay before bind | S1 expired deadlines by slot | S2 expired deadlines by slot | S1 and S2 stable leader / term |
| --- | --- | --- | --- |
| None | 0 / 0 / 0 | 0 / 0 / 0 | 2 / 1 |
| 400 ms on 0 | 8 / 8 / 8 | 0 / 0 / 0 | 2 / 1 |
| 400 ms on 1 | 8 / 8 / 8 | 0 / 0 / 0 | 2 / 1 |
| 400 ms on 2 | 8 / 8 / 8 | 0 / 0 / 0 | 2 / 1 |

**Accept S2 as a local control.** The count fell from 72 to zero, as did the number of consecutive call gaps below 25 ms. All eight ordinary starts passed initial, stable and post-drain ownership. All eight rejected each of 271 individual primary/backup swaps, the two alternative leaders and a term change through [the original comparator on a cloned observation](../../../../scripts/imap/od7-h4-prime/repeat/local/owner_controls.py). The restored observation passed. With member 0 omitted, both other members timed out at the barrier without ticking or campaigning. Suppressing only the first tick witness on slot 1 caused the expected refusal despite 16 real successful returns on each member. No start performed preload or a GET. [Per-start evidence](od7-local-162/startup.json)

The expired deadlines are reproducible. The two leader changes in §162.2 did not recur with the new observer even at the old wait position. The data cannot attribute those changes, or the choice in §161, to timer placement. A future start must still reject any mismatch.

<a id="od7-162-recorder"></a>
#### 162.4 Recorder integrity and observation cost

The [recorder](../../../../scripts/imap/od7-h4-prime/repeat/local/buffer/README.md) timestamps typed events at source, serializes writers and drain under a lock, and formats the TSV after collection closes. Each process can hold one million rows. A send may outlive collection. A completion carrying an old epoch leaves a persistent fault marker. The controller checks for that marker after exit and records each member’s selected mode at both placement boundaries. A two-writer control produced the same 128 invocation events in the two modes. A stale completion failed without changing the saved TSV. Both modes use the same release binary pair.

Three functional controls each completed 4,096 measured and 1,084 warm-up GETs outside the matrix. Of 16 full-size positions, **14 completed and two reached the original 1,024 in-flight limit**. The complete positions account for 1,376,256 measured GETs plus 114,688 warm-ups. Including successful work in the two stopped positions gives 1,510,864 measured GETs and 126,976 warm-ups. Partial positions contribute no ranks or comparisons.

| Position | Last block, zero based | First refused ID | Releases / reaps in that measurement | Successful Value calls by slot |
| --- | ---: | ---: | ---: | --- |
| T03, SDK, original | 4 | 7,669 | 7,670 / 7,669 | 2,576 / 2,547 / 2,546 |
| T12, server, original | 6 | 4,059 | 4,060 / 4,059 | 1,365 / 1,348 / 1,346 |

At T03 the block issue mentions incomplete capture or repeated request stages. All 7,669 successful IDs had one SDK row each. At T12 the issue reports a QUICKACK mismatch. In both stopped windows the Value deltas equal the actual successes by slot, with zero failed, unbound or skipped calls. The receipt required all 12,288. In the last T12 block there are 4,059 internal server chains but no final client identity list. Counts by slot cannot replace a client-ID join.

Across the 28 server-marked blocks of the complete positions, the [reader](../../../../scripts/imap/od7-h4-prime/repeat/local/audit/local_audit.py) checked 9,661,940 raw rows and 344,064 request-to-ReadIndex joins. The 1,844,222 send starts balanced finishes and 49,741 cancellations by member, context, message type and endpoints. This does not uniquely pair overlapping sends with identical fields. All 224 complete warm-up and measurement schedules reproduced.

| Sensors on B | Complete / launched | Within ±5%, six p99 per complete position | CPU bound met | Both gates passed |
| --- | ---: | ---: | ---: | ---: |
| Off, A and B unmarked | 4 / 4 | 8 / 24 | 4 / 4 | 1 / 4 |
| SDK | 3 / 4 | 0 / 18 | 3 / 3 | 0 / 3 |
| Server with ID linkage | 3 / 4 | 0 / 18 | 3 / 3 | 0 / 3 |
| Both | 4 / 4 | 0 / 24 | 4 / 4 | 0 / 4 |

T15 alone passed both gates. T02 and T15 used the same recorder setting with sensors off. Their schedule p99 values on A/B were 112.62/12.23 ms and 1.75/1.72 ms. The off control is too variable to isolate recorder effects here. In six complete matched original/buffered pairs, none of 72 like-arm p99 comparisons landed within ±5%. All 12 like-arm CPU comparisons met the bound. On the marked B arm with both sensors, CPU ticks changed from 6,442 to 7,026 forward and from 5,875 to 5,838 in reverse. The internal CPU window ends before final formatting. The [tables](od7-local-162/RESULTS.md) also give process CPU including setup, warm-up, both arms and drain. This second measure cannot isolate formatting cost. [Exact ranks, CPU by process and paired comparisons](od7-local-162/recorder.json)

<a id="od7-162-tail"></a>
#### 162.5 Where the slowest GETs spent their time

This is a descriptive replay after the trial. The [reader](../../../../scripts/imap/od7-h4-prime/repeat/local/tails.py) takes the 491 observations above the nearest-rank schedule p99 in each complete arm. There were no ties at that boundary. It compares durations on the same ID. The SDK call occupied more than half of total scheduled latency for 13,593 of 13,748 GETs. In the seven arms with SDK events, request stream poll to response decode occupied more than half for 3,402 of 3,437 GETs.

In the four arms with both sources, that last result was 1,954 of 1,964. Only 194 of those 1,964 spent more than half of total latency between the server's HC/2 dispatch and reply stream poll. Counts by position were 0, 0, 15 and 179. Dispatch to quorum alone exceeded half for 153. Server intervals use same-member timestamp differences, without subtracting unrelated clock origins. The uncovered time can include queueing before dispatch, transport, scheduling and work after reply poll. These data do not locate it on one side of the connection or prove a new ACK mechanism. [ID lists and counts](od7-local-162/tails.json)

<a id="od7-162-decision"></a>
#### 162.6 Decision and next work

Retain S2 for local tests only. The recorder passed the checked functional cases, but failed the observation-cost decision. Do not combine the variants or advance H4′. First establish a reproducible unmarked control with the same work, independent resource evidence and a stop at the current queue limit. Then isolate the residual outside the measured handler and account for drain cost separately. [Next experiment](od7-h3-fixture-and-h2-process-plan.md#od7-162-next) · [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-162) · [Results and recovery](od7-local-162/README.md) · [Checks](od7-local-162/checks.json)

No product, contract or latency-budget change. No external run, qualification, commit or push. B versus E, C1, C4 and the four independent A/A controls remain outside this experiment. R9 is still required for an absolute budget decision.

<a id="od7-local-163"></a>
### 163. Local off/off reproducibility, queued GETs and independent startup controls

17 December 2026. **The local control failed, 0/4.** The same unmarked E/Linux build reached the original 1,024 limit three times. U01 alone completed with all six p99 comparisons outside ±5%. The evidence locates the accumulation on unanswered calls, mostly to followers. One earlier instrumented failure allows a deeper analysis of serial processing. [Protocol](od7-local-163/PROTOCOL.md) · [Results and controls](od7-local-163/RESULTS.md) · [Recovery](od7-local-163/README.md)

<a id="od7-163-pairs"></a>
#### 163.1 Fixed work and admission

The architect separated the primary control, the cost of additional observation and startup. The run used verified copies of the §162 release binaries. U01–U04 and V01–V04 each started a new triple with buffer03 in its original recording mode. Both arms had SDK and server sensors off, no S2 and no added network delay. The absolute Linux timer targeted 1,745.185762579507 owner GETs/s with 128-byte values. The physical map of 271 pairs, leader slot 2, slots and order were checked against §161. All 128 registered windows matched the historical schedules after the declared off and loopback changes. This counts planned windows, including windows not reached after a stop. The grid used CPUs 1–3, the timer CPU 4 and background tasks CPUs 0 and 5–7. Placement does not ensure exclusive physical cores.

Forward used ABBABAAB and reverse BAABABBA. Each block had 1,024 warm-ups and 12,288 measured GETs. Each complete arm contributed 49,152 observations, including 16,500 on F0 and 16,324 on F1. The six nearest-rank checks cover all, F0 and F1 from schedule and SDK start, with A as denominator. The CPU check uses total process ticks over the outer measurement boundaries, including drain, with A > 32 and 5 × (B + 32) ≤ 6 × (A − 32). Neither gate admits an incomplete pair.

| Series | Complete / launched | Schedule p99 A / B, ms | SDK p99 A / B, ms | p99 checks | CPU ticks A / B | Admitted |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| U primary, only U01 complete | 1/4 | 12.588 / 21.642 | 11.511 / 21.370 | 0/6 | 6,813 / 6,609, pass | 0/4 |
| V observer controls, only V04 complete | 1/4 | 188.317 / 42.632 | 187.947 / 42.330 | 0/6 | 7,003 / 6,857, pass | 0/4 |

Including successful prefixes, U recorded 138,828 measured and 12,288 warm-up GETs. V recorded 285,703 and 25,600. Every admitted GET completed. Six further releases were refused before a permit. The native QUICKACK reconciliation expected all planned GETs. At each stop the Value counters matched the actual successes by slot, with no failed, skipped or unbound Value attempts. No position was replaced or left unissued. [Exact ranks and CPU](od7-local-163/off.json) · [Checks and pins](od7-local-163/checks.json)

<a id="od7-163-queue"></a>
#### 163.2 What filled the queue

The [reconstruction](../../../../scripts/imap/od7-h4-prime/repeat/local/control/blocks.py) follows native release and reap sequence numbers, checks membership at the last issue and follows pending work through drain. The table uses the release of the refused ID, zero-based indices, and SDK starts and replies in the final 500 ms ending at that boundary. It separates calls waiting for a worker from calls already inside the SDK. No completed reply was awaiting task removal at any of the eight stops.

| Position | Block / refused ID | Before worker | Waiting for SDK reply F0 / F1 / leader | SDK starts / replies, final 500 ms | Drain from end of issue, ms |
| --- | ---: | ---: | ---: | ---: | ---: |
| T03 SDK | 4 / 7,669 | 1 | 518 / 459 / 46 | 870 / 638 | 583.466 |
| T12 server | 6 / 4,059 | 19 | 492 / 444 / 69 | 871 / 516 | 761.386 |
| U02 | 1 / 10,262 | 0 | 541 / 478 / 5 | 872 / 712 | 715.260 |
| U03 | 0 / 9,143 | 0 | 537 / 480 / 7 | 872 / 756 | 958.963 |
| U04 | 0 / 8,831 | 0 | 526 / 497 / 1 | 873 / 774 | 774.464 |
| V01 | 5 / 2,553 | 2 | 484 / 461 / 77 | 868 / 442 | 1,789.084 |
| V02 | 3 / 8,594 | 8 | 487 / 420 / 109 | 865 / 452 | 1,258.390 |
| V03 | 6 / 4,220 | 12 | 450 / 425 / 137 | 876 / 350 | 2,491.917 |

In U, 3,059 of 3,072 occupied places were unanswered calls to followers. In the last half-second alone the combined F0/F1 deficits were 159, 109 and 98 calls. The oldest occupants were 894–924 ms old while the longest gaps between successive replies during issue were only 5.49–21.45 ms. Other calls continued to complete. T03 placed all 1,023 pending SDK calls between request-stream poll and decoded response. Those boundaries cannot establish when bytes crossed a socket. [Per-slot flows and earlier outstanding calls](od7-local-163/service.json)

In the 32 original off blocks, 3,820 of 3,904 calls above their block p99 spent more than half their latency inside the SDK. The corresponding counts were 1,044/1,098 in nine complete U measurement blocks and 2,672/2,684 in 22 complete V measurement blocks. These descriptive counts include complete blocks of subsequently stopped trials. Spearman correlations of block p99 with peak in-flight count were 0.963, 0.917 and 0.994 respectively. Within U01 block 4, the GET at rank p99 already had 46 earlier unanswered calls to the same slot at SDK entry. Its 102.271 ms comprised 0.134 ms before and 102.137 ms in the SDK. This uses one ID, without subtracting percentiles. Higher outstanding counts can also result from longer service. The correlations alone do not identify a cause.

<a id="od7-163-service"></a>
#### 163.3 T12 identifies a serial service bottleneck

The [fixture](../../../../crates/hydracache-server/tests/hc2_daemon_process.rs) opens one fixed client per slot. The [GET loop](../../../../crates/hydracache-server/tests/support/imap_od7_planned.rs) reuses the endpoint client. In [serve_connection](../../../../crates/hydracache-server/src/hc2.rs) the next inbound message on a stream waits for dispatch and the outbound send. The archived T12 source and the actual per-slot generations 75001–75003 confirm this path. There were zero overlapping dispatch-to-done intervals within a slot. Polling a previous reply can overlap the next dispatch.

The last T12 block lacks the client identity list. The [independent reader](../../../../scripts/imap/od7-h4-prime/repeat/local/control/audit/queue_bound.py) found 1,365 / 1,348 / 1,346 distinct server chains matching the successful populations by slot. Given complete coverage, closed dispatch-to-reply-poll concurrency peaks of 2 / 2 / 3 put **at least 998 of the 1,005 waiting calls outside that handler interval** without aligning origins. Under a common clock rate, a constant offset per slot and a causal one-to-one mapping within each slot, sorted start/dispatch and poll/reply distributions bound the possible offsets. Every feasible offset gives 1,001 before dispatch, four in the handler and zero after poll at both ticket receipt and release, 405 ns apart. No individual client ID was assigned. Before dispatch can include client, transport and server waiting. [Bounds](od7-local-163/t12.json) · [Both cutoffs](od7-local-163/lanes.json)

Over the last 500 ms the fixture admitted 297 / 294 / 296 calls. Under the same offset bounds, the three members completed 132 / 141 / 244 dispatches and F0/F1 were busy in dispatch for 98.60% / 98.31% of this interval. SDK completions were 132 / 141 / 243. Admissions, SDK starts and dispatch completions are different events. The observed mean dispatch times over the successful prefix, including drain, imply at most 474 / 479 calls per second on the two follower streams if repeated without gaps, versus planned shares of 586 / 580.

The [service reader](../../../../scripts/imap/od7-h4-prime/repeat/local/control/service.py) follows each server invocation to its own ReadIndex context. The matched baseline uses the first 4,059 scheduled IDs of complete marked block 5 with its identity list. Block 6 uses all 4,059 successful invocations, including those finishing during drain. The two prefixes have matching slots and scheduled times. The table compares means across those populations, without assigning block 6 client IDs to server calls.

| Slot | Dispatch to done, block 5 → 6, µs | begin to read_state, block 5 → 6, µs | Share of change in mean dispatch | Total begin to read_state in block 6, s |
| --- | ---: | ---: | ---: | ---: |
| F0 | 666 → 2,112 | 534 → 1,805 | 87.9% | 2.463 |
| F1 | 663 → 2,087 | 529 → 1,793 | 88.7% | 2.417 |
| Leader | 391 → 1,407 | 252 → 1,035 | 77.1% | 1.393 |

Each follower’s serial demand for that interval alone exceeded the 2.327 s issue window at the observed service times. This calculation includes later work and is separate from utilization before refusal. Using all of block 5 instead gives 88.2% and 88.9% of the change in mean dispatch. Neither ratio estimates a fraction of p99. The [Raft markers](../../../../crates/hydracache-cluster-raft/src/read_index.rs) span the end of local initiation through first observation of ReadState at the requester. The interval includes protocol, scheduling, transport and tracing. The data do not isolate which of these slowed. Only the response deficit is directly established in the new unmarked runs.

<a id="od7-163-observation"></a>
#### 163.4 Clock and scheduling checks

The [162 phase rows](od7-local-163/windows.csv) cover 44 historical and 37 new blocks. Each has warm-up and measurement boundaries for four process CPU counters and four scheduler records. The [boundary file](od7-local-163/resources.json) gives actual read offsets including the 5 ms lead, split issue/drain deltas and missing metrics. Process ticks have 10 ms resolution. A read at the issue boundary can include some draining work. Waiting across multiple runnable threads can overlap. No per-GET scheduler or physical host preemption evidence exists.

The first offline reader rejected ten signed issue-to-receipt differences in U01 warm-up block 7. The [timer](../../../../crates/hydracache-server/tests/support/imap_od7_ax42_timer.rs) uses a midpoint of two monotonic reads around Instant capture. [Receipt](../../../../crates/hydracache-server/tests/support/imap_od7_measurement.rs) uses elapsed Instant time. All ten differences, −6,319 to −708 ns, fit the measured origin interval [−7,749, +7,750] ns. The revised reader preserves signed differences and rejects any inversion outside its own bracket or within a single origin. It checks all resource boundaries against worst-case offsets. The rejected replay, source and regression tests remain available. No recorded timestamp or release score changed.

V02 and V03 collected 364 and 605 snapshots, with zero skipped periods. Observer thread CPU was 1.594 and 2.651 s. In V03 the sum of runnable waits across sampled threads rose from 0.961 s in block 2 to 6.360 s in block 5. These partial-window sums cannot be assigned to any individual GET. Both observer runs stopped. Neither matched pair was complete, leaving the observer effect on p99 and process CPU unmeasured.

<a id="od7-163-start"></a>
#### 163.5 Startup is a separate outcome

S1 passed 6/8 with 142 overdue deadlines and S2 passed 8/8 with zero. Z14 and Z18 on S1 both held leader 2 in term 2 at initial and stable observation. In both, a term-1 Vote was submitted before the explicit campaign. Z18 briefly observed leader 0 in term 1. Z19 succeeded despite an early PreVote. None of the observed vote attempts preceded listener readiness. The stable term guard rejected both live cases and a separately labelled Z27 substitution of term 2 in two copies of actual term-1 inputs. All 17 starts closed their journals after 16 successful tick calls per member, 816 calls and returns in total, before any workload. Standalone replay exit 2 records the two ordinary refusals. No evidence is missing. [Startup records](od7-local-163/startup.json) · [Event order](od7-local-163/timeline.json)

<a id="od7-163-decision"></a>
#### 163.6 Decision

Independent testing and review accepted the local negative result. Keep S2 local. Leave observer cost, combined changes and new marked comparisons closed. The [next local design](od7-h3-fixture-and-h2-process-plan.md#od7-163-next) varies offered rate while preserving one connection per slot. A lower rate cannot satisfy the original control. [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-163) · [Pipeline status](od7-pipeline-status.md#od7-status-163)

No product, contract, budget or threshold change. No external experiment, qualification, commit or push. B versus E, C1, C4, I5, R9 and release A/A remain outside this decision.

<a id="od7-local-164"></a>
### 164. Local unmarked owner GET at full and half issue rate

17 December 2026. [Plan §6.1.3г](od7-h3-fixture-and-h2-process-plan.md#od7-163-next) · [Registered protocol](od7-local-164/PROTOCOL.md) · [Supplementary analysis](od7-local-164/ANALYSIS.md) · [Data and reproduction](od7-local-164/README.md) · [Interactive comparison](od7-local-164/overview.html) · [Decision](#od7-164-decision).

#### 164.1 What varied

Four rounds, one fresh three-process cluster per position. Full first in rounds 1 and 4, half first in rounds 2 and 3. Both positions in a round used the same block order, ABBABAAB or its inverse. Each arm had four measured blocks of 12,288 GETs with 1,024 warmups per block. The repeated unit for acceptance is the whole A/A position. Blocks and requests from one cluster are dependent.

The [fixture installer](../../../../scripts/imap/od7-h4-prime/repeat/local/rate/install_rate.py) changed only an isolated test source over the §163 buffer03 input. Both rates used the same optimized binaries, E, legacy recording, no SDK or server marks, no extra observer or S2, one HC/2 connection per slot, owner hits of 128 bytes, the pinned 271-partition map, leader 2 in term 1 at preload and the absolute Linux timer. The three grid masks and timer mask were fixed on local WSL loopback without injected delay. The experiment does not control physical CPU exclusivity or the rest of the machine.

The [schedule check](../../../../scripts/imap/od7-h4-prime/repeat/local/rate/validate.py) bound all four profile/order references and 64 windows before load. Each deadline used the ID and the original binary rate, 1,745.185762579507 GET/s or half of it. The half-rate profile approximately doubles exposure at fixed sample count. Neither the old references nor the 1,024 admission cap changed. Three native regressions passed, both invalid native profiles and 26 altered inputs were rejected. Registration SHA-256 `9f68ad51ca5f34d89f8dbf7d31e5181692d0959ea9455586c24a370793d939fb`.

#### 164.2 A/A outcomes

Each pair must pass all six nearest ranks (schedule and SDK to reply for all GETs, F0 and F1) using `20 × |B − A| ≤ A`. Four-process CPU in ticks must satisfy `A > 32` and `5 × (B + 32) ≤ 6 × (A − 32)`. A stopped run has no acceptance ranks. No positions were replaced.

| Run | Rate | Completed measured GETs | Peak active | Schedule p99 A / B, ms | SDK p99 A / B, ms | Passed ranks | CPU A / B, ticks |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| R01 | 100% | 98,304 | 156 | 70.114 / 85.906 | 65.896 / 85.041 | 1/6 | 6,501 / 6,632 |
| R02 | 50% | 98,304 | 46 | 10.049 / 3.477 | 8.527 / 3.209 | 0/6 | 6,095 / 5,937 |
| R03 | 50% | 98,304 | 179 | 120.283 / 26.094 | 117.265 / 24.738 | 0/6 | 7,789 / 7,098 |
| R04 | 100% | 28,494 | 1,024 | stopped | — | — | — |
| R05 | 50% | 98,304 | 826 | 1,269.396 / 47.355 | 1,266.311 / 43.731 | 0/6 | 9,225 / 7,775 |
| R06 | 100% | 5,680 | 1,024 | stopped | — | — | — |
| R07 | 100% | 98,304 | 442 | 344.154 / 107.170 | 343.446 / 106.749 | 0/6 | 7,897 / 7,275 |
| R08 | 50% | 41,618 | 1,024 | stopped | — | — | — |

**Full 0/4, half 0/4.** Only the F1 schedule comparison in R01 passed. All five CPU comparisons passed. [All six comparisons](od7-local-164/rates.json) · [Independent emission census](od7-local-164/calendar.json). The 18 and 27 complete measurement blocks delivered 1,745.163–1,745.228 and 872.589–872.604 GET/s respectively between first and last release. This does not exclude short bursts. All admitted requests completed, 567,312 measured and 49,152 warmup. The three extra releases were rejected before admission. [All 96 phases](od7-local-164/windows.csv).

#### 164.3 Matching the two rates

For latency, match equal ID and route prefixes from zero in the same round and block. For queue peaks, match complete 500 ms intervals at the beginning of both blocks, up to 7 s or the earlier cutoff. Use the maximum single-slot outstanding count. Separate slot maxima need not coincide. [Matched observations](od7-local-164/matched.json) · [Sensitivity analysis](od7-local-164/pressure.json).

| Cohort | Blocks with lower p99 at half | Median of block p99, full → half, ms | Median single-slot peak, full → half |
| --- | ---: | ---: | ---: |
| All common prefixes, 174,096 IDs per rate | 12/16 | 42.954 → 8.222 | 39 → 4.5 |
| Complete blocks on both sides | 10/13 | 14.586 → 3.756 | 23 → 4 |
| Complete rounds only, round 1 | 6/8 | 7.534 → 2.631 | 11 → 3 |

At half rate fewer calls found an earlier unanswered GET on the same slot in 15/16 prefixes. The per-slot peak was lower in 13/16 common time horizons. The largest aggregate net increase in a 500 ms slice was lower in 13, equal in one and higher in two. The p99 split by round was 6/8, 3/3, 1/1 and 2/4 lower at half. The first round supplies half the blocks. The other three comparisons end at the first stopped side. This excludes the largest complete half-rate excursion in R05 block 5. The direction is descriptive. These medians cannot estimate a general speedup.

#### 164.4 Why the limit was reached

[Stop reconstruction](od7-local-164/stops.json) · [Per-slot counts](od7-local-164/queues.csv). Blocks and IDs start at zero. Each slot column gives SDK starts / replies in the final 500 ms of issue. Pending calls include those outstanding at the beginning of the interval.

| Run, block, refused ID | F0 | F1 | Leader | Pending F0 / F1 / leader | Before worker | Drain, ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| R04, 2, 3,918 | 289 / 65 | 286 / 78 | 282 / 142 | 420 / 390 / 205 | 9 | 1,676.230 |
| R06, 0, 5,680 | 295 / 111 | 290 / 108 | 289 / 226 | 451 / 441 / 131 | 1 | 465.212 |
| R08, 3, 4,754 | 144 / 50 | 138 / 42 | 140 / 105 | 414 / 411 / 189 | 10 | 2,021.405 |

At refusal 3,052 of 3,072 occupied places were inside SDK calls awaiting replies, 2,527 of them on followers. Only 20 were waiting for a worker. None had a reply waiting to be reaped. The reply deficit affected all three slots. In R08, the first three measured blocks peaked at 3, 45 and 14 places. Block 3 started with 2,618 SDK calls and 2,617 replies over 3 s. In the last 500 ms the difference was 422 minus 197, adding 190 pending on the followers and 35 on the leader. All three slots kept replying in each 100 ms slice from 4.9 to 5.4 s. The oldest F1 call was already 1,434 ms old at refusal.

R05 block 5 shows recovery **during continued issue** at half rate. In the first half second there were 430 starts and 238 replies. At 3.5 s, 803 calls were pending. From 5.5 to 6.0 s there were 436 starts and 676 replies. At 6.5 s only one was pending. Across blocks 4, 5 and 6 peak occupancy was 49, 826 and 44, with block p99 of 49.684, 1,371.109 and 16.997 ms. The rate changes how quickly a deficit accumulates. The rate alone cannot account for this within-run change in completion capacity.

#### 164.5 What explains the latency

The [overlap calculation](../../../../scripts/imap/od7-h4-prime/repeat/local/rate/overlap.py) uses the same ID for all three intervals. Before the SDK, overlap inside the SDK with a strictly earlier unanswered GET on the same slot, and time remaining until reply sum to the schedule latency. Each full arm has 491 observations above its schedule rank. [Tail and rank witnesses](od7-local-164/latency.json).

| Rate | Above rank | Earlier call outstanding | Overlap exceeds half the latency | Before SDK exceeds half | F0 / F1 / leader |
| --- | ---: | ---: | ---: | ---: | ---: |
| 100% | 1,964 | 1,964 | 1,958 | 2 | 1,246 / 691 / 27 |
| 50% | 2,946 | 2,873 | 2,747 | 18 | 1,497 / 1,224 / 225 |

R05 A, block 5 ID 2,099 on F1, found 281 calls already pending. The 1,269.396 ms rank consisted of 2.510 ms before SDK, 1,265.523 ms of overlap and 1.363 ms remaining. Producer lag was 0.068 ms within the first component. R02 B, block 1 ID 7,271 on F0, had no predecessor and took 0.137 ms before SDK and 3.340 ms inside. Across the ten arms, schedule p99 in the separate cohort with no older or simultaneous same-slot start was 1.778–3.381 ms. Long latencies usually coincided with outstanding calls on the same slot. Overlap can also include parallel work, shared stalls and delivery. It is not a measurement of server wait.

A post-run [resource comparison](od7-local-164/resources.json) found 2,062, 2,785 and 1,326 µs of combined process CPU per GET including drain in R05 blocks 4–6. Over complete blocks, descriptive Spearman correlations of p99 with this cost were 0.897 and 0.814 at full and half rate. With peak occupancy they were 0.981 and 0.882. Higher CPU cost can also follow queue growth. R08 timer runnable delay rose from about 1.31 to 10.11 ms per second of issue from block 2 to block 3. Phase snapshots cannot place these delays on a particular GET. Off/off cannot separate the SDK, transport, scheduling, connection serialization and ReadIndex. The marked T12 attribution remains specific to that earlier observation.

<a id="od7-164-decision"></a>
#### 164.6 Decision and review

Accept the **negative local result**. Reducing the offered rate usually reduced backlog on the matched samples. It did not prevent intermittent loss of completion capacity or restore A/A repeatability. Keep both rates, all three refusals, both early test-reader failures and all primary archives. [Checks and hashes](od7-local-164/checks.json). The separate auditor shares some parsing helpers with the main reader. A reviewer also checked the eight primary archives, all complete ranks and CPU decisions, matched prefixes and time horizons independently. There was no controller timeout in this matrix.

[Next local plan §6.1.3д](od7-h3-fixture-and-h2-process-plan.md#od7-164-next) · [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-164) · [Pipeline status](od7-pipeline-status.md#od7-status-164). Before reusing the controller, test the second timeout path and require proof that the owned writer group has stopped before sealing its files. The next comparison would vary only the number of independent connections at the original aggregate rate. It cannot replace the original one-connection 4/4 control. No admission to marker comparisons, combined startup, B→E, C1, C4, I5 or qualification. No external load, product change, budget change, commit or push.

<a id="od7-local-165"></a>
### 165. Local unmarked owner GET over one or two independent HC/2 connections per slot

17 December 2026. [Plan §6.1.3д](od7-h3-fixture-and-h2-process-plan.md#od7-164-next) · [Registered protocol](od7-local-165/PROTOCOL.md) · [Results in Russian](od7-local-165/RESULTS.md) · [Interactive comparison](od7-local-165/overview.html) · [Reproduction and hashes](od7-local-165/README.md) · [Decision](#od7-165-decision).

#### 165.1 Intervention and controls

The prior half-rate comparison showed that the completion rate could fall temporarily even on short local routes. The [server loop](../../../../crates/hydracache-server/src/hc2.rs#L620) waits for dispatch and the outbound send before reading another envelope on that stream. A second connection can provide another dispatch path. It also changes the spacing between successive requests on each socket, ACK timing and concurrency at the server. This design tests the effect of connection count across the path. It cannot isolate any one of these mechanisms.

Four rounds with a fresh local WSL cluster for each position. The one-connection profile ran first in rounds 1 and 4 and second in 2 and 3. Forward ABBABAAB and reverse BAABABBA orders were balanced within each width. One optimized build over the §164 test overlay, one fixed map of 271 partitions, leader 2 in term 1 at preload, one shared admission limit of 1,024, the same masks and a total of 1,745.185762579507 scheduled 128-byte owner hits/s at both widths. Absolute Linux timer, E, legacy recording, no stage marks, S2, extra observer or injected delay. The experiment has no exclusive claim on physical cores.

The [fixture installer](../../../../scripts/imap/od7-h4-prime/repeat/local/connections/install_connections.py) changes only the disposable integration test. The additional clients connect through separate adapters. For each phase, count prior scheduled IDs on the same slot from zero and take that count modulo the width. The order of actual starts cannot redirect a request. At two connections the 1,024 warmups split 174+173, 170+170 and 169+168 across F0, F1 and leader. The 12,288 scheduled measurements split 2,063+2,062, 2,041+2,040 and 2,041+2,041. The warmup plan covers all 271 or 362 partition/lane combinations used at the respective width.

The [preflight](../../../../scripts/imap/od7-h4-prime/repeat/local/connections/preflight.py) checked all four references and 64 windows, rejecting 44 altered inputs and four invalid native profiles. Six native tests included a live two-socket check. The [controller](../../../../scripts/imap/od7-h4-prime/repeat/local/connections/driver.py) now checks the entire owned writer group before sealing, including after both timeouts. Six lifecycle tests covered natural drain, a surviving child and failure to establish closure. Four further controls exercised continuation after a verified cap refusal and rejection of altered receipts. Registration SHA-256 `4dff51c30566d3dc4564d51239c8c7c849261a768aeabacd49bce1cd93b13860`.

#### 165.2 A/A outcomes

One A/A position is a fresh cluster with eight blocks. Each complete arm has 49,152 GETs including 16,500 on F0 and 16,324 on F1. Require all six nearest ranks (schedule and SDK to reply for all GETs, F0 and F1) to meet `20 × |B − A| ≤ A`. Four-process CPU in ticks must satisfy `A > 32` and `5 × (B + 32) ≤ 6 × (A − 32)`. Retain stopped positions without admission ranks. No replacements.

| Position | Connections per slot | Measured GETs completed | Peak active | Schedule p99 A / B, ms | SDK p99 A / B, ms | Passed ranks | CPU A / B, ticks |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| C01 | 1 | 98,304 | 1,011 | 851.481 / 405.442 | 851.153 / 404.457 | 0/6 | 8,771 / 7,362 pass |
| C02 | 2 | 23,213 | 1,024 | stopped | — | — | — |
| C03 | 2 | 32,569 | 1,024 | stopped | — | — | — |
| C04 | 1 | 98,304 | 425 | 139.270 / 288.426 | 137.163 / 288.144 | 0/6 | 7,360 / 8,821 fail |
| C05 | 2 | 48,766 | 1,024 | stopped | — | — | — |
| C06 | 1 | 2,578 | 1,024 | stopped | — | — | — |
| C07 | 1 | 6,990 | 1,024 | stopped | — | — | — |
| C08 | 2 | 29,332 | 1,024 | stopped | — | — | — |

**Neither width passed, 0/4 each.** With one connection, two complete positions failed all twelve latency comparisons. CPU passed in C01. In C04 the tick allowance matters, with 44,265 on the left versus 43,968 on the right. With two connections there were no complete positions. Its acceptance rank, CPU and complete-arm tail denominators are zero. [Admission results](od7-local-165/connections.json) · [Phase table](od7-local-165/windows.csv).

The [session census](od7-local-165/sessions.json) confirmed three or six distinct established client sockets in each cluster, the same socket identities and connection generations at recorded boundaries, the planned lane of every admitted GET and the per-lane successful Value counts after drain. All 30 warmups and 30 measurement phases were accounted for. The timer emitted 1,744.953–1,745.464 GET/s in the 16 complete one-connection blocks and 1,745.169–1,745.211 in the eight complete two-connection blocks, measured between first and last emission. [Independent calendar](od7-local-165/calendar.json). The coordinator timestamp is a separate boundary. No controller timeout occurred.

All 340,056 measured and 30,720 warmup GETs admitted across the eight starts completed. Six more releases hit the global cap before admission. This is a local loopback diagnosis. The release rate here came from the earlier test profile.

#### 165.3 Matched prefixes and matched time

The [comparison](od7-local-165/matched.json) uses IDs from zero in the same round and block, with identical scheduled times, keys and owner slots. Replies after the end of issue remain in the latency population. For queue peaks and throughput use a separate common time horizon in complete half-second slices, up to 7 s or the earlier cutoff. Each peak is the maximum of the combined pending count on one slot. Independent lane peaks cannot be added.

| Round, 1× / 2× | Block | IDs per side | Time, s | Schedule p99 1× → 2×, ms | Slot peak 1× → 2× |
| --- | ---: | ---: | ---: | ---: | ---: |
| 1, C01 / C02 | 0 | 12,288 | 7 | 308.763 → 33.337 | 99 → 50 |
| 1, C01 / C02 | 1 | 10,925 | 6 | 134.193 → 925.362 | 101 → 317 |
| 2, C04 / C03 | 0 | 12,288 | 7 | 345.283 → 124.062 | 218 → 90 |
| 2, C04 / C03 | 1 | 12,288 | 7 | 211.291 → 78.767 | 103 → 63 |
| 2, C04 / C03 | 2 | 7,993 | 4.5 | 8.351 → 1,005.280 | 12 → 459 |
| 3, C06 / C05 | 0 | 2,578 | 1 | 997.303 → 5.016 | 289 → 7 |
| 4, C07 / C08 | 0 | 6,990 | 4 | 807.853 → 134.153 | 388 → 81 |

Across 65,350 matched IDs per width, the median of seven block p99 values fell from 308.763 to 124.062 ms. Five comparisons favoured two connections, two favoured one. Median single-slot peak fell from 103 to 81 and single-connection peak from 103 to 42. A smaller peak on a separate lane is partly mechanical. In the three complete block pairs, schedule p99 was lower in all three, with medians of 308.763 and 78.767 ms. They all came from the first two rounds. In all four partial pairs the higher p99 occurred on the side that reached the cap first. **There was no complete round.** Neither the sample medians nor the stop counts establish a causal speedup or regression.

The [post-run sensitivity calculation](od7-local-165/sensitivity.json) gave each round one first-block prefix of 2,578 IDs, the common minimum across all eight starts. The four p99 comparisons in ms were 37.767 → 2.278, 19.871 → 9.887, 997.303 → 5.016 and 17.431 → 134.080. After one second the pending counts were 3 → 1, 8 → 1, 658 → 1 and 2 → 53. C06 had a warmup peak of 7 and p99 of 5.025 ms before its 658 pending calls. C03 had a warmup peak of 97 and p99 of 70.824 ms before its single pending call. The starting conditions varied sharply. Do not select runs by their warmup outcome.

#### 165.4 Completion capacity and CPU

The common horizons contain 73 half-second intervals and 219 paired slot observations. Simultaneous net growth on all three slots occurred in 13 intervals at one connection and 15 at two. In eight of the latter intervals all six lanes grew. Aggregate pending counts fell during continued issue in 24 and 25 intervals respectively. [Slots](od7-local-165/queues.csv) · [Physical lanes](od7-local-165/lanes.csv).

| Identical time and slot subset | Observations | Replies 1× → 2× | More replies at 2× |
| --- | ---: | ---: | ---: |
| All | 219 | 61,484 → 61,831 | 87 |
| At least one earlier pending call on both sides at entry | 96 | 26,676 → 27,258 | 48 |
| At least eight on both sides, exploratory | 6 | 1,386 → 1,761 | 4 |
| Same threshold in complete pairs of blocks | 2 | 660 → 613 | 0 |

At 63,683 versus 63,689 starts, the overall difference was 347 replies, or 0.56%. The nonempty subset gave 555.75 versus 567.875 replies per slot-second. At the higher threshold, sums of starting queue sizes differed substantially, 413 versus 146, and the direction reversed when restricted to the two observations from complete block pairs. A reliable gain in sustained completion capacity remains unproven.

Median four-process CPU per measured GET including drain was 1,606 versus 1,843 µs across all complete blocks and 1,628 versus 1,814 µs across the three matched complete block pairs. Two individual pairs had lower CPU at two connections. These costs are descriptive and have different denominators from the registered CPU gate. [Resource observations](od7-local-165/resources.json).

#### 165.5 Where the queue grew

Each cell below shows SDK calls without replies at refusal. A plus sign separates distinct sockets on the same slot. The remaining places were awaiting worker start. [Independent stop census](od7-local-165/stops.json).

| Run, block, refused ID | F0 | F1 | Leader | Before worker | Drain, ms |
| --- | ---: | ---: | ---: | ---: | ---: |
| C02, 1, 10,925 | 213+215 | 215+212 | 85+84 | 0 | 685.206 |
| C03, 2, 7,993 | 240+243 | 239+242 | 29+28 | 3 | 903.052 |
| C05, 3, 11,902 | 211+241 | 228+215 | 68+61 | 0 | 1,604.737 |
| C06, 0, 2,578 | 460 | 432 | 128 | 4 | 861.421 |
| C07, 0, 6,990 | 391 | 388 | 243 | 2 | 606.522 |
| C08, 2, 4,756 | 249+245 | 238+242 | 18+18 | 14 | 597.951 |

At the six stops, 6,121 of 6,144 occupied places were awaiting SDK replies, including 5,359 on followers. Both lanes of both followers accumulated calls in every two-connection refusal. In the last 500 ms of C08 the followers had 572 starts and 264 replies together. The leader had 278 starts and 281 replies. A concurrent deficit on the leader in that window is unnecessary for refusal.

The [same-ID decomposition](od7-local-165/ranks.json) shows that the 851.481 ms rank of C01 A, block 3 ID 9,176 on F0, started with 493 older calls still pending. Before SDK took 0.328 ms, and 849.986 ms overlapped earlier calls on that socket. The descriptive C02 block 1 rank of 925.362 ms, ID 9,820, overlapped earlier calls on the same socket for 907.879 ms and on the whole slot for 924.058 ms. These intervals are nested. The overlap exceeds half the latency in all 1,964 observations above the four complete arm ranks and in all 354 observations above the four stopped two-connection block ranks. The latter population is descriptive only. Client overlap allows for shared stalls, delivery and parallel activity and does not measure server queue time.

<a id="od7-165-decision"></a>
#### 165.6 Decision and review

Accept the **negative local result**. Retain the single-connection reference. Extra connections did not prevent the stalls and cannot substitute for its four passing positions. The local signatures leave transport, scheduling, server execution and ReadIndex unresolved. Do not change the release deployment or socket policy on this evidence.

The independent reviewer checked original hashes, socket assignments, all 14 matched ranks and 219 pairs of slot intervals. [Checks and evidence hashes](od7-local-165/checks.json). The first replay imported a different module with the same name. The next exposed a missing status for interrupted positions in the auxiliary reader. Both logs are retained. The corrected replay separates producer emission from coordinator admission. The rank and queue results agree before and after the timestamp clarification. No primary measurements were repeated.

[Next local plan §6.1.3е](od7-h3-fixture-and-h2-process-plan.md#od7-165-next) · [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-165) · [Pipeline status](od7-pipeline-status.md#od7-status-165). Start with fixed initial windows from archived unmarked one-connection positions and assess variability across fresh starts. Marker comparison, S2 combination, external load, B→E, C1, C4, I5 and qualification remain closed. The production tree, latency budget and architectural contracts were not changed by this experiment. No commit or push.

<a id="od7-local-166"></a>
### 166. First-second variability in local unmarked owner GETs

17 December 2026. [Offline protocol](od7-local-166/PROTOCOL.md) · [Block explorer](od7-local-166/overview.html) · [Russian results](od7-local-166/RESULTS.md) · [Reproduction and checks](od7-local-166/README.md).

**The large differences arise between SDK entry and reply, predominantly on the two follower paths.** Across 14 fresh single-connection starts the producer issued 1,746 requests in every first second. SDK entries ranged from 1,736 to 1,745 and replies from 1,078 to 1,745. Arrival counts differed by nine and completion counts by 667. Some smaller tails originate before the SDK. Neither the fixed connection count nor a fresh cluster start alone explains the variability. These receipts cannot identify the internal cause of a slow reply.

#### 166.1 Population and clock boundaries

The [sealed run list](od7-local-166/positions.json) binds the accepted registration, executable pair and archive hashes for each position. The reader checked 18 outer digests and 1,422 inner data files against their inventories. One ordered plan, 271 partitions, the pinned map, leader slot 2 and term 1, 128-byte owner hits, Linux absolute time, E, legacy launch, CPU placement and 1,745.185762579507 GET/s were common. The schedule receipts and binaries vary by series. §163 still records the older local experiment identifier. Its full rate is established by dispatch and event deadlines. Only §165 recorded physical socket witnesses. V01 and V04 were additional controls without the observer. V02/V03, startup-only positions, marked inputs and half rate are excluded.

| Series | Build | Starts | Measured blocks / planned | Successful measured GETs | First-block p99 range, ms | Largest later p99, ms |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| §163 U | buffer03 | 4 | 12 / 32 | 138,828 | 5.773–136.152 | 38.768 |
| §163 V, no probe | buffer03 | 2 | 14 / 16 | 162,297 | 2.151–74.129 | 1,321.715 |
| §164 R, full rate | rate01 | 4 | 20 / 32 | 230,782 | 3.039–20.140 | 810.369 |
| §165 C, one connection | conn01 | 4 | 18 / 32 | 206,176 | 2.484–926.514 | 288.791 |
| §165 C, two connections, comparison only | conn01 | 4 | 12 / 32 | 133,880 | 2.501–80.921 | 305.271 |

For one connection 56 complete and eight stopped blocks contributed 738,083 successful measured calls, with 48 blocks never started. Two connections contributed 12 blocks and left 20 unavailable. The shortest observed issue window lasted 1.465 s. No started block was lost at either horizon. These are repeated blocks within positions. Counts across series describe the archives and carry no independence assumption.

For each measurement use all IDs scheduled strictly before 1 s, including replies during drain. The nearest p99 is rank 1,729 of 1,746 ordered by scheduled-to-reply time and ID. Separately take the first 1,024 IDs matching the warmup and the two scheduled half-seconds. Count SDK events through the right boundary of each interval. A pending call satisfies start ≤ boundary < reply. Among 111,744 first-second IDs on one connection, 2,589 replies arrived later. At the boundary 2,516 were in the SDK and 73 had yet to enter. The producer count ranged from 1,740 to 1,746 over all 64 blocks. First-to-last emission rates for the 1,746 IDs ranged from 1,743.895 to 1,747.145 GET/s. This average allows short bursts.

The [phase evidence](od7-local-166/blocks.json) preserves producer, coordinator and SDK times. Bound one common origin offset per phase using the clock bridge and all producer-to-ticket inequalities. U01 block 7 warmup had ten negative raw ticket differences. A shift of +6,319 to +7,750 ns is feasible, placing first emission 23,398,763–23,400,194 ns after the final warmup reply. The uncorrected midpoint of the bridge would fall outside that interval. Four process counters and companion thread witnesses were available for all 152 phases at the beginning, issue end and after drain. There is no direct CPU snapshot at 500 ms or 1 s.

#### 166.2 Matched starts and the timing of the deficit

C01 and C06 used the same build, one connection per slot, the same forward order, keys and deadlines. These are counts per interval and the outstanding calls at the right boundary. [All half-second windows](od7-local-166/windows-500ms.csv) · [100 ms slices](od7-local-166/flow-100ms.csv).

| Block 0 | SDK entries | Replies | Pending | F0 / F1 / leader | Oldest pending, ms |
| --- | ---: | ---: | ---: | ---: | ---: |
| C01, 0–500 ms | 873 | 859 | 14 | 11 / 3 / 0 | 19.1 |
| C01, 500–1,000 ms | 872 | 883 | 3 | 1 / 1 / 1 | 2.3 |
| C06, 0–500 ms | 871 | 704 | 167 | 79 / 69 / 19 | 131.1 |
| C06, 500–1,000 ms | 865 | 374 | 658 | 289 / 268 / 101 | 492.5 |

Nine fewer entries and 664 fewer replies account exactly for 655 additional pending calls. In C06 the producer's maximum lag in the first half was 3.079 ms. The 21.418 ms maximum occurred in the second half, after 167 calls were already outstanding. F0 then received 79 replies for 289 starts, F1 received 93 for 292 and the leader 202 for 284. All slots fell behind while continuing to reply. In C06, 668 scheduled IDs replied after the cutoff, including ten that had yet to enter the SDK. Across the whole measured phase including drain, the four processes consumed 1,528 and 2,754 µs of CPU per GET respectively. C06 stopped early. Neither cost isolates the first second.

The largest first-second p99 came from V01 block 5, followed by C06 block 0 and R04 block 1. Warmup p99 of 5.025 ms in C06 preceded 926.514 ms. C04 had a slower warmup and a longer gap but reached 19.609 ms. In adjacent R01 blocks 1 and 2, gaps of about 25.782 and 25.924 ms preceded 17.739 and 121.302 ms. These counterexamples rule out using warmup or elapsed preparation time as a deterministic filter. They leave possible effects of preparation open.

#### 166.3 Where the rank spent time

Each row describes a single ID at the first-second rank. Producer lag is part of the pre-SDK path within the clock bounds. Overlap is the union of time spent awaiting earlier calls on that slot during this SDK call. It counts only calls already pending at entry. [Cohorts, ranks and CPU by block](od7-local-166/first-second.csv).

| Position, block, ID | p99, ms | Producer lag, ms | Before SDK, ms | In SDK, ms | Overlap, ms | Earlier pending |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| U01, 0, 648 | 22.559 | 13.302 | 13.748 | 8.811 | 7.766 | 8 |
| U03, 0, 1,688 | 136.152 | 0.105 | 0.253 | 135.899 | 134.846 | 59 |
| C06, 0, 1,727 | 926.514 | 0.319 | 5.594 | 920.920 | 920.022 | 285 |
| R04, 1, 1,506 | 810.369 | 0.069 | 0.882 | 809.487 | 808.197 | 242 |
| V01, 5, 1,678 | 1,321.715 | 0.071 | 0.547 | 1,321.167 | 1,316.222 | 288 |

For 47/64 single-connection ranks the overlap exceeded half the total time. The pre-SDK segment exceeded half in one, the remaining SDK segment in 14 and no segment in two. In U01 and U03 the same binary and order exhibit different dominant segments. Client concurrency alone cannot assign this overlap to a server queue.

Each block scheduled 590, 579 and 577 calls on F0, F1 and the leader. The following nested post hoc cuts test sensitivity. Take all 18 ranks from 1,729 through 1,746 in each selected block. No cut is a release threshold. [Counts and per-series distributions](od7-local-166/summary.json).

| Block p99 | Blocks | Initial blocks | Tail IDs | F0 / F1 / leader | Majority overlap |
| --- | ---: | ---: | ---: | ---: | ---: |
| All | 64 | 14 | 1,152 | 669 / 454 / 29 | 894 |
| ≥20 ms | 20 | 7 | 360 | 234 / 123 / 3 | 346 |
| ≥50 ms | 14 | 4 | 252 | 155 / 97 / 0 | 252 |
| ≥100 ms | 8 | 2 | 144 | 114 / 30 / 0 | 144 |

The leader had 8,078 scheduled calls in the 14 blocks at or above 50 ms. All 252 upper ranks in those blocks were on followers. Slot, path, process placement and role remained coupled. This locates the exposure without distinguishing those factors.

#### 166.4 Transient and continuing growth

In R01 block 2, 143 calls were pending at 300 ms, two at 500 ms and five at 1 s. The peak was 147 and p99 reached 121.302 ms. Five of the 14 blocks at or above 50 ms ended the second with at most six calls outstanding. Conversely, R06 block 0 had none outstanding at 1 s and reached capacity at 3.255 s. Neither an endpoint count nor a quiet first second proves stable service.

Using the first two consecutive complete 500 ms windows with positive net growth on the same slot, 15 blocks first grew from time zero, 43 later and six never met that condition. This includes very small increases. Across the 837 complete measurement windows both followers fell behind with a non-growing leader in 123 windows. In 82 windows all three fell behind. Ten adjacent pairs met the first pattern twice and may overlap. In C01 block 3 at 4.5–5.5 s, the two followers returned 401 and 427 replies for 588 and 579 entries while the leader returned 588 for 580. In V01/5, R04/1, C01/7 and C06/0 all three slots grew in both halves of the first second. The response patterns do not establish a process halt.

#### 166.5 Width versus fresh-start spread

Only seven of 32 planned §165 pair/block matches were observable on both sides. Both the 1,024-ID p99 and the first-second p99 decreased in five pairs and increased in two. For the four first blocks the scheduled-second p99 changed by 38.880 → 2.501, 19.609 → 10.385, 926.514 → 6.067 and 2.484 → 80.921 ms. The three later matches changed by 3.015 → 1.900, 2.531 → 3.511 and 14.790 → 6.504 ms. These horizons differ from the variable common prefixes in §165.

At fixed width and forward order, C01 versus C06 differed by 603.462 ms on the first 1,024 IDs, 887.635 ms on the first second and 655 pending calls. The largest apparent width gain, C06 versus C05, was 636.475 ms, 920.447 ms and 657 calls. These contrasts share C06. They demonstrate the scale of start variability and provide no independent estimate of a width effect. The reference stays at one connection per slot.

<a id="od7-166-decision"></a>
#### 166.6 Decision and review

Accept the offline diagnosis. It establishes a transient or sustained shortage of replies relative to SDK starts, the concentration of the largest ranks on follower paths and a separate producer-dominated rank. A new uninstrumented four-start repeat would not locate the missing service time. The evidence does not justify extending warmup or filtering starts. Preserve all earlier A/A outcomes.

The independent reader agreed on [27,752 checks](od7-local-166/independent.json). A one-nanosecond mutation was rejected. The review also checked the narrowed gaps, 3,040 slot and aggregate slices and 1,368 upper-rank IDs directly against the archives. The first binding check expected a full receipt in a public subset, and the first integration run assumed a round field for §163. Both failures were retained. Subsequent reads verify every published field against the full receipt and leave missing rounds unassigned. The clock correction was checked on U01 block 7 and with an infeasible offset. The independent and main test suites passed 5 and 15 tests respectively.

[Next §6.1.3ж](od7-h3-fixture-and-h2-process-plan.md#od7-166-next) · [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-166) · [Status](od7-pipeline-status.md#od7-status-166). Examine response spacing while calls are pending, distinguishing long gaps from many slower completions. No new load, cluster, product change, qualification, commit or push. The A/A requirement, latency budget, architectural contracts and gates for markers, S2 combination, external measurements, B→E, C1, C4 and I5 remain unchanged.

<a id="od7-local-167"></a>
### 167. Long reply gaps and sustained loss of throughput under demand

17 December 2026. [Question in §6.1.3ж](od7-h3-fixture-and-h2-process-plan.md#od7-166-next) · [Protocol](od7-local-167/PROTOCOL.md) · [Results and examples](od7-local-167/RESULTS.md) · [Explore all blocks](od7-local-167/overview.html) · [Replay kit](od7-local-167/README.md).

**Every block that exhausted the 1,024 places showed a sustained deficit on at least one follower.** So did 12 of the 56 blocks that completed. In 181 of 186 half-second observations with rising backlog and too few replies per busy second, the deficit survived even the most favourable removal of one gap. Individual pauses matter in some windows. They also overlap across slots. The next question is where the follower path spends time while demand persists. A high first-second p99 alone does not identify a sustained deficit.

#### 167.1 Scope and accounting

This offline replay used the [§166 inputs](od7-local-166/checks.json). The hash chain covers 18 historical archives. The [14 eligible starts](od7-local-167/coverage.json) were U01–04, V01/V04 without the observer, R01/R04/R06/R07 at full rate and C01/C04/C06/C07 with one connection per slot. All used E/Linux, marks off, owner GET 128 B and leader slot 2. Keep the three builds separate. Earlier series lack the physical connection evidence added in §165. No two-connection observations enter the estimates.

The 14 initial and 50 subsequent blocks include all eight stops. Of 112 planned blocks, 48 never started. Account for 65,536 warm-up GETs separately. Started measurements contain 738,083 successful calls, eight capacity refusals before entry and 48,341 more scheduled IDs never issued. The event histories include 74 SDK entries and 11,153 replies in measurement drain. The first-second population is still selected by scheduled ID. A late entry or reply stays with that ID.

On each slot, start a gap when demand appears or a reply leaves work outstanding. End it at the next reply. Further arrivals leave the gap intact. Use the actual timestamps, retaining tied replies, boundary counts and the original interval across window cuts. Exclude idle time. The [ledger](od7-local-167/intervals.json) distinguishes zero, one and several outstanding calls. Its integral agrees with the sum of clipped call durations. The 1,221 windows cover warm-up, measurement and drain and include a separate first-second view. Use only the 837 full non-overlapping 500 ms measurement windows for the following counts.

#### 167.2 A long gap can change a local comparison

For each slot in a window of length T with S SDK entries, N replies and B busy time, require S > N and N/B < S/T for a deficit. Remove the longest clipped gap G and the K replies on its boundaries counted in this window. Compare (N−K)/(B−G) and the upper estimate N/(B−G) with demand S/T. Require at least half the window to remain busy. This tests sensitivity of the arithmetic. It does not simulate a different execution.

| [Slot observations](od7-local-167/slot-windows.csv) | Count |
| --- | ---: |
| Backlog fell / unchanged | 740 / 803 |
| Backlog rose, busy rate at least as high as demand | 782 |
| Backlog rose, busy rate below demand | 186 |
| Of those 186, still below demand even keeping every reply | 181 |
| Reached demand even removing the boundary replies | 4 |
| Result depends on the boundary replies | 1 |

Treating the first second as a single additional window gives 11 deficits in 192 slot observations. Ten survived the one-gap upper estimate, both followers in each of U03/0, V01/5, R04/1, C01/7 and C06/0. The remaining case was the leader in C06/0.

The 181 half-second observations accounted for 14,860 of the 15,043 net additions summed over deficit windows. In C01/0 on F1 at 4.5–5 s a 52.977 ms gap changed the estimate from 558.0 to 651.5 replies/s against 566 entries/s. In the first second of C06/0 the leader crossed demand after removing one gap. Even removing five and keeping every reply left F0 and F1 at 382.4 and 400.8 replies/s against 584 and 577. Backlog across all slots reached 658 at one second.

#### 167.3 Persistence and sensitivity

A [run](od7-local-167/episodes.csv) joins at least two consecutive full windows on the same slot in the same block where even the upper estimate stays below demand. The 45 maximal runs include 43 on followers. Both leader runs occurred in blocks with follower runs as well, R06/0 and C07/0. Seven of the 14 initial blocks and 13 of the 50 subsequent blocks had runs. The longest lasted 3.5 s. In U02/1 both follower runs started 2 s into measurement. Exposure varies with stops and block order. These fractions do not estimate failure probabilities.

| [Exclusion with all replies retained](od7-local-167/summary.json) | Still below / reached / insufficient time, out of 186 | Runs F0 / F1 / leader | Blocks with runs / of which stopped |
| --- | ---: | ---: | ---: |
| Longest | 181 / 5 / 0 | 23 / 20 / 2 | 20 / 8 |
| Largest five | 150 / 35 / 1 | 20 / 18 / 0 | 18 / 8 |
| All gaps ≥20 ms | 179 / 6 / 1 | 23 / 22 / 1 | 20 / 8 |
| All gaps ≥10 ms | 162 / 13 / 11 | 21 / 19 / 0 | 18 / 6 |
| All gaps ≥5 ms | 109 / 52 / 25 | 13 / 12 / 0 | 11 / 4 |

A run can contain idle time. Only 15 of the original 45 had demand throughout. As a separate exploratory check, discard every half-second with any idle time on that slot and form runs again. This retains shorter uninterrupted portions of longer runs. All 29 resulting runs were on followers, in 12 blocks including five stops. With both uninterrupted demand and the five-gap exclusion, 27 runs remained, also all on followers. The [independent calculation](../../../../scripts/imap/od7-h4-prime/repeat/local/busy_intervals/verify/continuous.py) agreed with the window table on each interval.

The last three exclusions in the table are exploratory. Select by full gap length and subtract only its intersection with the window. A threshold can leave the maximum intact. Insufficient time is inconclusive. In V01/5 during the first second, F0 still had 701.060 ms of busy time after excluding every gap of at least 5 ms. Keeping all 287 replies gives about 409/s against 590 entries/s. Even multiple large pauses leave a slower residual cadence here.

#### 167.4 Shared pauses and the actual tail calls

The backlog rose on all slots in 82 full windows and fell on all three in 37. Only nine windows met the one-gap deficit test on all three. During measurement issuance, [long gaps on both followers](od7-local-167/coincidences.csv) at the 10 ms threshold had 356 positive intersections totalling 4,465.959 ms. The overlap itself can be shorter than 10 ms. The leader had demand for 4,441.926 ms and long gaps for 3,030.912 ms within those intersections. It also returned 551 replies strictly inside 282 of them. Leader replies can coexist with a shorter period of common silence. At 5 and 20 ms the respective counts with leader replies were 1,370/1,797 and 53/69.

Return to [rank 1,729 of 1,746 and the slowest 18 scheduled GETs per block](od7-local-167/ranks.csv). Seven rank calls replied after one second, two in drain. In the 14 blocks with first-second p99 ≥50 ms, each of the 252 calls saw 10–302 other replies on its slot strictly between SDK entry and reply. The largest single gap within a call covered at most 29.14% of its SDK duration. The largest five together reached half for 42 calls. During 174 calls there was no overlap with simultaneous F0/F1 gaps selected at 10 ms. For 13 calls such overlaps covered at least half. Earlier pauses could have built a queue before entry. In V01/5 the rank call spent 1,321.167 ms in the SDK while 288 other replies arrived on its slot. Its longest internal gap occupied just 1.65%.

Only U03/0, V01/5, R04/1 and C06/0 met the one-gap deficit test on both followers in both initial halves. Three other blocks had mixed results. In seven of the 14 no slot met it in either half. R01/2 peaked at 147 outstanding and was down to two by 500 ms. Short accumulation and recovery can disappear in a half-second aggregate.

<a id="od7-167-decision"></a>
#### 167.5 Decision and evidence

[Independent replay](od7-local-167/independent.json) matched 52,066 checks over 128 phases, including 3,663 slot-window observations and the 64 rank calls. [Checks and controls](od7-local-167/checks.json) include 20 unit tests, eight independent synthetic cases, rejection of a damaged archive and detection of a changed integral. Keep all earlier attempts. [Archive verification](od7-local-167/verification.json) is separate from the sealed inputs.

Accept the offline distinction. [Next §6.1.3з](od7-h3-fixture-and-h2-process-plan.md#od7-167-next) will examine dispatch, forwarding, ReadIndex and response boundaries in existing marked series. Keep common scheduling and delivery pauses open. Role, process and placement remain coupled. Client completion times cannot identify a server stage. [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-167) · [Pipeline status](od7-pipeline-status.md#od7-status-167).

No new workload, product change or qualification. Keep preparation and connection count unchanged. Both §165 A/A outcomes remain 0/4. The four-pair ±5% rule, budget, 64 MiB floor, ADR-0024, COMPAT and `MAX_READ_WAIT = 500 ms` stand. No new marks, combined S2, remote run, B→E, C1, C4 or I5.

<a id="od7-local-168"></a>
### 168. Follower reads, Raft message progress and the queue ahead of a slow GET

17 December 2026. [Question in §6.1.3з](od7-h3-fixture-and-h2-process-plan.md#od7-167-next) · [Protocol](od7-local-168/PROTOCOL.md) · [Detailed results](od7-local-168/RESULTS.md) · [Code review](od7-local-168/CODE.md) · [Explore 63 blocks](od7-local-168/overview.html) · [Replay](od7-local-168/README.md).

**In the marked T observations the stream lost throughput while processing preceding calls.** The handler waits for each owner's proof before starting its next invocation. In T12 the largest increase is inside the wait for ReadState. Both the leader's own wait and the additional exchange paid by followers grow. In T07 and T08 a GET can wait tens of milliseconds before dispatch and then take about one millisecond to serve. Existing records locate the slow intervals but leave task scheduling, HTTP progress, receipt and recorder time partly combined.

#### 168.1 Scope and evidence quality

[Eight archived starts](od7-local-168/blocks.csv) used buffer03, leader slot 2 and the same scheduled IDs and owners. T05/06 and T11/12 marked the server in arm B. T07–10 marked both sides in B. T05/07/10/12 used legacy recording and T06/08/09/11 buffered. A had no such marks. Keep order and recorder separate. T08/0 and T12/4 show deficits in A, and the maximum first-second p99 in T12 A was 247.431 ms. The positions cannot isolate the effect of the recorder.

Of 64 planned blocks, 63 started. There were 64,512 warm-up GETs, 765,915 successful measured calls, one refusal at capacity in T12/6 and 8,228 further IDs never issued in that block. T12/7 never started. Retain the drain. The §163 accounting reproduced exactly. The first attempt compared ticket receipt at 2,326,520,762 ns with operation release at 2,326,521,167 ns. Preserve both, 405 ns apart. Issuance ended at 2,326,522,118 ns.

There were 384,987 complete server GET chains in the 32 marked blocks. Exclude 875 other origins. Join 380,928 calls in 31 blocks using ID and slot, connection generation, correlation and local ReadIndex context. The source of the binding is request_identities for server and transport.rows for both. Nine adjacent pairs have decreasing correlations in dispatch order. Never pair by sorting those numbers. The 4,059 service chains in T12/6 lack a client binding. The first-second p99 there was 273.608 ms for ID 1,681 on F0. Its individual server path remains unknown.

#### 168.2 Work ahead of an identified GET

Use the [same ID at rank 1,729 of 1,746](od7-local-168/ranks.csv) selected by schedule. Assuming equal clock rates within a block, bound the server origin relative to the SDK for each slot. The lower bound is the largest server poll minus client receipt, the upper bound the smallest dispatch minus client send. Tighten these edges to request stream poll and decoded response where available. In T12/6 use sorted marginals as in §163, preserving anonymity. All bounds are feasible and at most 81.177 µs wide. The table rounds to the nearest microsecond. The CSV retains nanoseconds.

| Block, first-second rank ID | Schedule to reply, ms | SDK start to dispatch, ms | [Earlier service overlapping SDK](od7-local-168/predecessors.csv), min ms | Of that, earlier begin to ReadState, min ms | Own dispatch to done, ms | After gRPC poll, max ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| T05/7, 718 F1 | 26.330 | 24.972–25.032 | 24.663 | 21.629 | 1.013 | 0.091 |
| T07/7, 926 F0 | 169.415 | 167.857–167.914 | 164.964 | 140.008 | 0.830 | 0.155 |
| T08/1, 1050 F0 | 78.896 | 77.430–77.481 | 76.135 | 67.809 | 0.792 | 0.236 |
| T08/2, 1206 F0 | 72.110 | 69.962–70.015 | 69.012 | 59.832 | 1.019 | 0.500 |

Across all 54 upper ranks in the three linked blocks with first-second p99 ≥50 ms, earlier dispatches overlapped at least 93.46% of each SDK interval and their ReadIndex waits at least 80.17%. After client request stream poll, 75, 28 and 31 earlier dispatches still overlapped the three rank calls. The longest gaps without a completion in those intervals were 5.746, 5.746 and 10.218 ms. This places work ahead of the request in time. Its physical buffering location is unknown. For 12 of the 31 linked rank calls, previous service overlapped at least half of SDK time at every feasible offset. Two more straddled the threshold and 17 stayed below it.

#### 168.3 Throughput and recovery

Using the §167 one-gap upper estimate, [6 of 1,302 full slot windows in A and 15 of 1,314 in B](od7-local-168/windows.csv) retained a deficit. Fourteen of the 15 in B were on followers. Those 15 windows contained 4,379 SDK entries, 3,147 server dispatch completions and 3,145 SDK replies. The two completion counts differed by at most one in any window. Service covered at least 433.45 of 500 ms in each. Delayed delivery of already completed responses cannot account for this throughput deficit.

In T07/7 on F0, [definite completions](od7-local-168/completed.csv) were 228, 275 and 379 in successive half seconds. Mean begin to ReadState for these completions fell from 1,763 to 1,511 to 1,021 µs. Outstanding calls went from zero to 67, 87 and two. In T08/1 F0 the 200–300 ms slice had 33 definite completions averaging 2,709 µs to ReadState, the next 100 ms had 76 averaging 1,070 µs. A later peak of 49 had cleared by 800 ms. T08/2 showed a separate deficit at 3–4 s. Do not equate its first-second tail with that episode.

During the last 500 ms before the T12/6 refusal, F0/F1 started 290/293 calls in the SDK and completed 132/141 dispatches. At least 492.917/491.482 ms were busy, including 424.630/434.110 ms between begin and ReadState. Of the longest 25.360/22.248 ms gaps without dispatch completion under guaranteed demand, 25.325/22.010 ms overlapped service. Another 499/448 dispatches completed after refusal. Means by completion include calls started earlier. Occupancy clips each interval to the window.

#### 168.4 What slowed inside the proof

[Equal 4,059-call prefixes](od7-local-168/stages.csv) in T12/5 and T12/6 include drain. Values are means in µs over 1,365, 1,348 and 1,346 observations. The first three components below the ReadState row partition its wait on followers. The last row is outside dispatch.

| Interval | F0, 5 → 6 | F1, 5 → 6 | Leader, 5 → 6 |
| --- | ---: | ---: | ---: |
| Dispatch to done | 666 → 2,112 | 663 → 2,087 | 391 → 1,407 |
| Begin to first ReadState | 534 → 1,805 | 529 → 1,793 | 252 → 1,035 |
| Begin to request send_started | 8 → 27 | 8 → 25 | — |
| Leader request step to response send_started | 273 → 877 | 271 → 848 | — |
| Remaining duration | 253 → 901 | 251 → 920 | — |
| Done to gRPC reply poll | 35 → 181 | 31 → 183 | 21 → 233 |

The ReadState interval accounts for 87.9% and 88.7% of the increase in **mean service time**. Within its own increase, the three components account for 1.53/1.37%, 47.48/45.62% and 50.98/53.01% respectively. Each difference uses timestamps from a single process. The residual includes both directions, receipt, scheduling, processing and potentially observation overhead. It is not a measured network RTT. The inbound request's measured lock, step and ready times on the leader sum to only 27.6/26.8 µs on average in T12/6.

The first same-context heartbeat return measured at the leader grew from 207/209 to 714/731 µs for the selected peer, with 2,698 and 2,694 unambiguous calls out of 2,713. A later proof can advance a whole prefix. The step mark follows processing. In 3,064 of 255,853 comparable follower cases across T, response send started before the first matching acknowledgement step mark. Do not infer the decisive ACK from that order. All 257,099 server-side follower calls had the forwarding markers. The 182 cancelled initial sends are compatible with proof completion before HTTP completion.

[Thread counters](od7-local-168/cpu.csv) put leader grid runtime at about 49.3% then 79.8% of the issuance duration in T12/5 and T12/6. Runnable thread delay totalled 2.03 then 2.53 ms. Sampling edges extend beyond the phase. These are unequal exposures. Thread delay does not measure a ready Tokio task's wait for poll.

<a id="od7-168-decision"></a>
#### 168.5 Decision, alternatives and verification

[HC/2](../../../../crates/hydracache-server/src/hc2.rs#L642) serializes invocations on this stream. [The owner](../../../../crates/hydracache-server/src/imap_owner_read.rs#L396) submits the initial messages directly. [Inbound processing](../../../../crates/hydracache-cluster-raft/src/lib.rs#L1375) can reserve transport capacity for replies. The [worker](../../../../crates/hydracache-server/src/grid_host.rs#L1210) limits queued and concurrent Ready batches to 64 and 16. The generator's 1,024 places do not measure that queue. There is no evidence of channel exhaustion. The [source comparison](od7-local-168/CODE.md) identifies the measured overlay separately.

Accept the propagation mechanism in marked T. First investigate common delays between message readiness, task execution and internal HTTP progress. The exact source remains open. Check existing H6 coverage first. Only if the corresponding wait is observed, consider removing one nested single-peer task, separating competing grid work or isolating the HTTP pool. Preserve ordering, deadlines, quorum and application checks. Do not transfer service timings to unmarked U/V/R/C or change capacity on this evidence. [Next §6.1.3и](od7-h3-fixture-and-h2-process-plan.md#od7-168-next) · [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-168) · [Status](od7-pipeline-status.md#od7-status-168).

[Independent reading](od7-local-168/comparison.json) agreed on 14,806 comparisons plus 84 §163 reference checks. [Controls](od7-local-168/checks.json) include 18 main and six independent tests, deliberate bad identities, a feasible wrong pairing and impossible clock bounds. [Archive verification](od7-local-168/verification.json) records recovery. No new load, product change, remote run or qualification. Both §165 decisions remain 0/4. The budget, four-pair ±5% test, ADR-0024, COMPAT, 500 ms read limit and 64 MiB floor stand.

<a id="od7-local-169"></a>
### 169. Separating observable HTTP progress from Tokio task delay in the H6 archives

17 December 2026. [Question in §6.1.3и](od7-h3-fixture-and-h2-process-plan.md#od7-168-next) · [Results and controls](od7-local-169/RESULTS.md) · [Explore runs](od7-local-169/overview.html) · [Source boundaries](od7-local-169/CODE.md) · [Replay](od7-local-169/README.md).

**The largest measured increment within slow follower waits spans two HTTP submissions through decoded receipt.** Those intervals include sender work, runtime scheduling, transport and receiver processing. H6 does not identify a runnable task and its next poll. It cannot assign an exclusive duration to Tokio scheduling or connection acquisition. The strongest next test covers sender progress, the heartbeat exchange and delivery up to the receiver's epoll return. It must also cover proof resumption on a leader.

#### 169.1. Scope and identity

[Seven distinct B observations](od7-local-169/inventory.json) came from the same frozen build 03. The two 2,048-GET calibrations are separate from five full 49,152-GET observations. Linux and Tokio label the generator timer. The recovered runs remain separate from the original observations. Two initial TCP clock failures with 435 and 525 rejected records still disallow packet timing. Their H6 and monotonic I/O records remain usable within their own bounds.

The independent reader verified 249,856 GETs, including 167,676 on followers, against the fixture, archive, raw witnesses and registration. It checked 5,256,924 witness rows and both ends of 335,352 directional HTTP intervals. There were 248,784 distinct decisive ACKs and 1,085 reads advanced by an ACK carrying another context. The check used the leader sequence, trigger, term, source, target and actual generated result. Repeated ACK records from a sender do not add GETs.

In 53 cases the forward HTTP return was absent. In 48 more it followed proof release. The return of the reverse HTTP call followed proof release on all 167,676 follower reads. It occurred before the owner's wait returned on 120 of them. A missing return alone cannot establish cancellation. Counting the complete call as critical work would include time after proof release.

#### 169.2. Two distinct tail questions

The first selection ranks owner waits within each role. For every observation above the nearest-rank p99 boundary, take five nearest IDs in the block and slot's own middle 40–60% by that measure. The global middle lacked five controls for some C1 observations. The same local selection is used throughout. The following entries are differences of means in µs on identical follower ID sets. The paired HTTP value subtracts leader receipt-to-reply-submit elapsed time from follower forward-submit-to-receipt elapsed time. The constant clock offset cancels under the common-rate assumption. Both cross-bound sums agree per ID. [All stages](od7-local-169/stages.csv) · [Calculation](od7-local-169/PROTOCOL.md).

| H6 series | GETs | Wait increase | Paired HTTP | Leader step to decisive ACK | Both Ready to submit | Both receipt to step | Release to resume | Other local |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| C1 | 335 | 503.77 | 332.59 | 150.06 | 2.52 | 0.81 | 16.10 | 1.69 |
| Linux | 315 | 661.10 | 401.81 | 195.90 | 5.13 | 0.81 | 55.90 | 1.54 |
| Tokio | 335 | 666.46 | 386.91 | 192.65 | 11.68 | 1.03 | 72.08 | 2.12 |
| Linux recovery | 326 | 604.30 | 377.54 | 190.41 | 3.52 | 0.72 | 31.16 | 0.95 |
| Tokio recovery | 335 | 676.79 | 405.37 | 216.60 | 18.11 | 1.38 | 33.48 | 1.84 |

Paired HTTP accounts for 58.1–66.0% and leader step through the decisive ACK for 28.9–32.0% of the increase. The two Ready-to-submit intervals together account for 0.5–2.7%. The same thread was observed at each Ready and its submit. Thread identity cannot establish task identity. On leader-owned reads the release-to-resume increment alone accounts for 16.6–43.3% of the wait increase. Release precedes the oneshot send and the observer lacks a proven Pending transition.

The second selection takes the slowest 491 scheduled replies per full B, then filters followers. In original Linux, original Tokio and the two recoveries, scheduled delay increases by 8,912 / 8,268 / 7,871 / 6,672 µs, while owner wait changes by +11 / +54 / −10 / +32 µs. The public response-poll-to-decode increments are about 9,035 / 8,641 / 7,824 / 6,750 µs on these same IDs. Other stages can have negative differences. These stock-socket observations are consistent with [§157](#od7-closure-response-157). They do not measure a change to the candidate transport.

#### 169.3. What receiver-side timing can rule out

[Both directions](od7-local-169/coverage.csv) were rebuilt from raw inbound reads. All 149,504 rows of the four historical reverse joins agree. A candidate needs a single compatible positive read across private inbound streams, an ordered wake record and, where supported, a contiguous matching packet range. The stricter subset excludes any read completion also compatible with another measured GET window. Other control messages remain possible. Neither unique bytes for a context nor a particular task are proven.

Among slow follower waits in C1, Linux recovery and Tokio recovery, time before epoll return demonstrably exceeds half the HTTP interval for 283/285, 191/192 and 73/73 retained forward candidates and all 252/252, 204/204 and 174/174 retained reverse candidates. The logged waker-to-positive-read interval does not demonstrably exceed half in any of these cases. Logging precedes the actual wake. Read entry is only a proxy for progress. For Tokio recovery the reverse interval averages 394.61–394.82 µs over all 335 selected waits and 304.50–304.67 µs over the retained 174. Applying the split to missing observations would introduce selection bias.

[Rechecked T windows](od7-local-169/T-windows.csv) use only §168 data. In T07/7, T08/1 and T08/2 both the leader segment and the remaining exchange contract as completions recover. On F0 in T12/6 they fall from 1,441 and 1,652 µs in the last half-second to 634 and 610 µs in drain. In equal 4,059-GET prefixes the two follower waits still rise from 534/529 to 1,805/1,793 µs between T12/5 and T12/6. T marks step after processing and unlock, whereas H6 marks entry. The send markers differ as well. No missing T12/6 client binding or unmarked U/V/R/C timing was inferred.

<a id="od7-169-decision"></a>
#### 169.4. Decision and experiment

**Accept the archival separation and experimental design. Leave the cause inside the HTTP and ACK intervals open.** Obtain a separate decision for an instrumented local build and local load. [The proposed experiment](od7-local-169/PROTOCOL.md#experiment-169) separates packet reservation and queueing, per-target launch, proven wake to next poll, selected HTTP connection, shared driver, receiver lock, Ready and proof release. Require full raw receipts, common clocks, loss checks and known attempts. First test four complete OFF/OFF pairs. Only then change recording alone in four OFF/ON pairs with the six ±5% p99 checks and tick-adjusted per-process CPU. Both widths in §165 remain at 0/4. No capacity, transport or scheduling change is selected.

[Review and negative controls](od7-local-169/checks.json) cover 11 reconstruction tests, seven independent checks by unit test and 29 tests of the synthetic experiment validator. Review caught incomplete arms, causally impossible ordering and an incorrect ACK route. The fixes were checked independently. [Recovery](od7-local-169/verification.json) records the isolated replay. [Next §6.1.3к](od7-h3-fixture-and-h2-process-plan.md#od7-169-next) · [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-169) · [Status](od7-pipeline-status.md#od7-status-169).

No new workload, product change, remote run or qualification. The latency budget, ADR-0024, COMPAT, 500 ms read limit, 64 MiB free-space floor, 1,024 slots and 750 ms readiness period remain unchanged.

<a id="od7-local-170"></a>
### 170. Local task and HTTP observer, calibration and refused paired comparison

17 December 2026. The owner authorised an isolated diagnostic implementation and local OFF/OFF and OFF/ON checks under [§6.1.3к](od7-h3-fixture-and-h2-process-plan.md#od7-169-next). The [protocol](od7-local-170/PROTOCOL.md), [short registration](od7-local-170/registration-cal-01.json) and [full registration](od7-local-170/registration.json) separate a functional exercise from an admissible estimate of observer cost. The full registration SHA-256 is `b4218fa4588b740012ffbb4dbae8d437ce221f6ae5ee4242e79a15b3544968de`.

#### 170.1 What ran

The uninstrumented reference uses the frozen §161 source and §162 buffer03 overlay. The observer uses a separate extracted copy and an isolated hyper-util dependency. Both are release builds with the same locked offline toolchain. The ordinary sensors remain off. The selector in the new build gates event recording and SDK identity capture. Even with recording disabled the binary contains extra branches and a controller. The retained inputs, compiled binaries and failed builds are described in the [replay guide](od7-local-170/README.md). No change to product logic, wire, durable state, deadlines, ownership rules, request-specific proof or release budget.

The [probe boundaries](od7-local-170/CODE.md) distinguish queue reservation, batch handoff and depth, peer task creation, initial poll, Pending, proxy wake and subsequent poll, connection selection, HTTP receipt, Raft lock, step, quorum emission and proof release/resumption. Ticket identity is local to an epoch and process. The owner begin record retains a timestamp taken before the call. The ACK marker precedes the generic step marker. The sender records release immediately before sending the proof. A successful receiver can resume before the sender records its return.

Local optimized tests passed 10/10 ReadIndex, 4/4 read barrier and 64/64 selected grid host tests. These cover term and ownership changes, missing quorum, cancellation, recovery, slow peers, ordering, deadline and shutdown. Tests of the prototype, admission logic, reader and actual source overlay are listed in the [review](od7-local-170/REVIEW.md). Only the local diagnostic was run.

#### 170.2 Short OFF/ON calibration

One ABBA with 271 warmup and 1,024 measured GETs per block completed. All twelve process-window receipts were present. A recorded zero rows. The B windows recorded 208,098 and 207,115 rows of 112 bytes with zero reported drops. Closing the gates took 12.7 and 12.2 ms in A and 30.3 and 31.7 ms in B after drain. These are control and flush intervals, outside the measured operation.

All [2,048 measured IDs in B](od7-local-170/proofs.csv) matched one owner invocation and a decisive ACK, emission, applied proof and successful resumption. There were 1,839 distinct decisive ACK tickets. The ACK context differed on 209 of these reads. Six additional invocations had zero generation and correlation. One of those also differed, explaining 210 across all 2,054 invocations. The timing is compatible with readiness, but the origin is unlabelled. The [separate census](od7-local-170/ack.json) excludes these six from the measured population.

Of 1,374 follower reads, 1,367 had unique candidate forward and response paths with a selected connection through headers and quorum emission. Adding the corresponding ACK exchange retained 1,353 and adding its heartbeat retained 1,334. The other 40 did not have this whole chain. All seven cancelled ReadIndex forwards had a matching inbound envelope. There is no cross-process wire attempt ID. These are [time-ordered header matches](od7-local-170/routes.json), insufficient to prove byte identity. The observed message order matched the parent batch for 8,227 queued peer tasks. The contextual decoder did not identify every member in 32 of 11,037 peer tasks.

Across all recorded activity 32,030 of 36,032 Pending generations had a single ordered proxy wake and subsequent poll. The other 4,002 remain unresolved. The proxy marks the call before forwarding it. Neither the actual runtime enqueue time nor the exclusive cause of the next poll is observed. Nested waits, shared drivers and losing connection attempts cannot be added to the selected path. [Event counts and intervals](od7-local-170/calibration.json) describe coverage only.

#### 170.3 Full reference and OFF/OFF

The local §163 profile used one connection per slot, E, an absolute Linux clock, 128-byte owner GET, 1,745.185762579507 requests/s, the pinned owners and leader slot 2. A full arm requires four blocks of 12,288 GETs after separate warmups of 1,024. The [positions](od7-local-170/positions.json) and [window census](od7-local-170/windows.csv) retain every refusal. The first refused ID is zero based and never acquired a permit.

| Case | First arm | First refused ID | Replies within issue | Issue s | Drain s | Waiting in SDK by slot 0 / 1 / 2 at refusal | Before worker |
| --- | --- | ---: | ---: | ---: | ---: | --- | ---: |
| P00 reference | A | 2,672 | 1,648 | 1.532 | 1.617 | 503 / 480 / 41 | 0 |
| P01 OFF/OFF | A | 1,821 | 797 | 1.044 | 1.458 | 422 / 409 / 182 | 11 |
| P02 OFF/OFF | B | 1,704 | 680 | 0.979 | 1.524 | 421 / 392 / 206 | 5 |
| P03 OFF/OFF | A | 2,500 | 1,476 | 1.433 | 1.331 | 490 / 469 / 65 | 0 |
| P04 OFF/OFF | No workload | — | — | — | — | Initial leader 0 instead of 2 | — |

P00–P03 exhausted all 1,024 places during the first measurement block. All 8,697 accepted calls eventually succeeded, including 4,096 replies after issue ended. The nine measured member receipts in P01–P03 had zero attempts, rows and drops. For P04 the initial owners receipt shows leader slot 0 in term 1. The controller's incomplete placement handshake is secondary. No measurement started and no retry was substituted. All process groups were drained or exited before sealing.

Of 4,080 calls awaiting a reply at refusal, 3,586 (87.9%) were on followers. On a retrospective [common 900 ms cut](od7-local-170/common.json), admissions were 1,571 / 1,568 / 1,568 / 1,569 and replies 953 / 729 / 641 / 840. Between 576 and 746 SDK calls were waiting on followers and 42–181 on the leader. No extrapolation to a full second in P02. The gap already exists with near-identical admissions. The SDK interval includes all downstream stages. [Queue and drain plot](od7-local-170/overview.html) · [Raw points](od7-local-170/queue.csv).

<a id="od7-170-decision"></a>
#### 170.4 Decision

**Accept the functional calibration and the negative control result. OFF/OFF admitted 0/4. Full OFF/ON was not started.** No complete arm exists to evaluate the six ±5% p99 checks or the conservative per-process and aggregate CPU gates. The [admission receipt](od7-local-170/admission.json) binds the decision to five archives. P05–P08 are unissued. The reference also failed, so new recording is unnecessary for this failure. A single incomplete reference does not establish equivalence of the disabled build. There is no estimate of observer overhead, exclusive scheduler delay, HTTP cost under saturation or p99 improvement.

[§6.1.3л](od7-h3-fixture-and-h2-process-plan.md#od7-170-next) will use §§163–165 and §170 offline to look for sustainable per-role completion rates and enough CPU ticks for a separate diagnostic control. No automatic retries or substitution of a lower rate. Any new profile must retain the original failed evidence, obtain its own decision and repeat the controls in order. The [hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-170) and [pipeline](od7-pipeline-status.md#od7-status-170) retain the existing release restrictions. [Results](od7-local-170/RESULTS.md) · [Checks](od7-local-170/checks.json) · [Archive receipt](od7-local-170/verification.json).

<a id="od7-local-171"></a>
### 171. Can the archived local controls sustain the offered rate and resolve CPU cost?

17 December 2026. [Question in §6.1.3л](od7-h3-fixture-and-h2-process-plan.md#od7-170-next) · [Method](od7-local-171/PROTOCOL.md) · [Role and CPU tables](od7-local-171/RESULTS.md) · [Interactive windows](od7-local-171/overview.html) · [Offline reproduction](od7-local-171/README.md).

**No common sustainable rate is established.** At half rate two of four positions still show sustained deficits on both followers. Nine complete long pairs have enough ticks to distinguish equal CPU work under the existing rule. Eight pass the actual CPU comparisons. None passes all six p99 comparisons. There is no full pair in §170 from which to estimate the cost of observation.

#### 171.1 Population and clock boundaries

The [input pins](od7-local-171/inputs.json) cover eight registrations and [51 positions](od7-local-171/roster.csv). Of the 47 archived attempts, 22 carry a direct registration digest. For 25 from §163 we checked the available tag, order, timing, runner, overlay and executable bindings. Those receipts do not provide the same direct link. We kept the 17 startup controls and the short functional calibration separate. The 29 long attempts booked 232 blocks. P04 saw slot 0 as leader instead of 2 before warmup. The other 28 started 119 blocks of which 100 completed and 19 stopped on capacity. The 113 unstarted blocks exclude the 32 further blocks of unissued P05–P08. All 1,340,596 admitted measured GETs and 121,856 warmup GETs in the long attempts replied by the end of draining. A drained refusal is still a failed position.

We reconstructed admissions, SDK starts and replies, and slot releases separately. Warmup and measurement have independent clocks. [Phase totals](od7-local-171/phase-boundaries.csv) end at the last reap, [flow windows](od7-local-171/windows.csv) at elapsed_ns and CPU at the counter read. Across 246 phases including CAL the gap between last reap and phase end was 166–63,763 ns, median 369.5 ns. All 119 long measured blocks cover the 250, 500 and 900 ms prefixes. Later windows condition on survival. Results retain incomplete windows and the original stops.

#### 171.2 Throughput by role

Use two adjacent full 500 ms windows in one block. Each must have more SDK starts S than replies N. With duration T, busy time B and largest reply gap G within busy time, require B − G ≥ 250 ms and N × T < S × (B − G), keeping all replies. Count a position once per role and grid. The second grid starts 250 ms later. The grids overlap. No qualifying window pair means missing exposure when the phase was too short.

| Profile | Full pairs / planned | Eligible positions, regular / shifted | F0 with deficit | F1 with deficit | Leader with deficit |
|---|---:|---:|---:|---:|---:|
| §163 U | 1/4 | 4 / 4 | 3 / 3 | 3 / 3 | 0 / 0 |
| §163 V plain | 1/2 | 2 / 2 | 2 / 2 | 1 / 2 | 0 / 0 |
| §163 V scheduler probe | 0/2 | 2 / 2 | 2 / 2 | 2 / 2 | 0 / 0 |
| §164 R100 | 2/4 | 4 / 4 | 3 / 3 | 3 / 3 | 1 / 1 |
| §164 R50 | 3/4 | 4 / 4 | 2 / 2 | 2 / 2 | 2 / 1 |
| §165 one connection | 2/4 | 4 / 4 | 4 / 4 | 4 / 4 | 1 / 0 |
| §165 two connections | 0/4 | 4 / 4 | 4 / 4 | 4 / 4 | 1 / 1 |
| §170 P00 | 0/1 | 1 / 1 | 1 / 1 | 1 / 1 | 0 / 0 |
| §170 P01–P04 | 0/4 | 2 / 1 | 2 / 1 | 2 / 1 | 2 / 0 |

At 1,745.186 GET/s the scheduled shares for F0, F1 and the leader are 585.85, 579.60 and 579.74 GET/s. R50 offers 292.92, 289.80 and 289.87. Of 766 full regular measurement windows per slot in R50 only 15, 15 and 5 respectively were continuously busy with carry-in. Their reply rates ranged over 90–514, 92–544 and 188–350/s. Rates can exceed current offers while working through earlier requests. These observations establish no capacity floor. [All roles](od7-local-171/roles.csv) · [Block coverage](od7-local-171/coverage.csv) · [Sensitivity](od7-local-171/leave-one-out.csv).

- In R05 block 5, counting from zero, the followers returned 613 and 631 replies against 1,029 and 1,012 starts over 3.5 s. Occupancy peaked at 826 but just one reply remained after issue. The separate warmup peaked at 454 with 453 late replies.
- In R08 block 3 the same roles returned 144 each against 441 and 437 starts over 1.5 s. The leader returned 293 against 435. The three rates were 96, 96 and 195.33/s, or 105, 102.5 and 201/s over the shifted 2 s episode. ID 4,754 was the first refusal. All 1,024 outstanding replies came after issue. Only three positions reach block 4. Across R50 the late shares by call were 0.427%, 0.430% and 0.199%, rising to 26.046%, 26.392% and 12.079% in the worst block.
- Removing any one R50 position leaves one or two positions with sustained deficits on each follower on both grids. The shifted leader result falls to zero or one. End-to-end replies cannot allocate the cause between Tokio and internal HTTP.

#### 171.3 Tick resolution and actual comparisons

The [nine full pairs](od7-local-171/by-position.csv) are U01, V04, R01, R02, R03, R05, R07, C01 and C04. Over four issue windows per arm the 100 Hz user plus system counts in A ranged from 842–1,241 for the generator, 1,520–2,193 for F0, 1,533–2,262 for F1, 2,200–3,528 for the leader and 6,095–9,224 in total. Apply the 32 tick correction once per arm. At B = A the rule A > 32 and 5 × (B + 32) ≤ 6 × (A − 32) needs A ≥ 352. The actual B exceeded the five ceilings in C04 by 101, 57, 56, 92 and 93 ticks respectively. All other complete pairs passed this retrospective CPU check. CAL had only 75, 106, 107 and 189 ticks in A. The aggregate cannot replace any process. The counters do not resolve CPU in each short prefix. [Counter reads](od7-local-171/ticks.csv) · [Issue and drain](od7-local-171/arms.csv) · [Margins](od7-local-171/cpu.csv).

The [six p99 tests](od7-local-171/ranks.csv) use two clocks to primary reply and one-based ranks 48,661 of 49,152 overall, 16,335 of 16,500 for F0 and 16,161 of 16,324 for F1. Only F1 from scheduled release in R01 passed, with 81,333,622 and 83,859,268 ns. That is 1/54 individual comparisons and 0/9 complete passes. No missing arm was filled in. Prior decisions stand.

<a id="od7-171-decision"></a>
#### 171.4 Decision

[Independent review](od7-local-171/REVIEW.md) accepts the archive analysis. The readers agreed on [918,273 flow values](od7-local-171/compare-flow.json) and [16,036 other values](od7-local-171/compare-cpu.json). [Replay against §167](od7-local-171/compare-167.json) matched 48,594 fields. The [checks](od7-local-171/checks.json) and [external receipt](od7-local-171/verification.json) identify the package.

The [next design](od7-h3-fixture-and-h2-process-plan.md#od7-171-next) proposes a separate quarter-rate diagnostic at 436.296 GET/s. The two follower shares of 146.46 and 144.90/s are between the observed slow episodes. This is a falsifiable trial, with no assurance of sufficient ticks or stable tails. The schedule alone takes about 244.054 s. The existing 240 s outer timeout cannot accommodate it. Owner approval is needed for the new rate and a common 360 s controller timeout before implementation or load. Preserve the reference, four OFF/OFF and conditional four OFF/ON sequence with the existing gates. [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-171) · [Pipeline](od7-pipeline-status.md#od7-status-171).

No load, product change, release qualification, commit or push. The budget, ±5%, ADR-0024, COMPAT, 500 ms read bound, 64 MiB free-space threshold, 1,024 slots and 750 ms readiness interval are unchanged.

<a id="od7-local-172"></a>
### 172. Local quarter-rate calibration with a 360 s controller limit

17 December 2026. [Approved plan](od7-h3-fixture-and-h2-process-plan.md#od7-171-next) · [Protocol](od7-local-172/PROTOCOL.md) · [Results](od7-local-172/RESULTS.md) · [Interactive windows](od7-local-172/overview.html) · [Reproduction](od7-local-172/README.md).

**All five control positions completed. The reference passed, two of four OFF/OFF passed and neither same-order comparison reproduced the reference across both arms. OFF/ON was withheld.** The measurements establish that full pairs can be obtained in this series. They do not establish a stable diagnostic profile or a cost of recording.

#### 172.1 Design and custody

The owner approved one quarter of 1,745.185762579507 GET/s and a 360 s outer controller limit. Two isolated copies of the §161 source and the §170 overlays were restored and checked. In each copy only the local test fixture changed. Both optimized builds used the same compiler, each with its own frozen §170 dependency set. Before the campaign we validated the reference order and both diagnostic orders using the programs' own registration path without issuing workload GETs. The [frozen inputs](od7-local-172/preflight.json), [nine registered positions](od7-local-172/registration.json) and [independent verification](od7-local-172/schedules.json) bind 144 schedules including the conditional positions.

At 436.296440644877 GET/s, the scheduled shares for F0, F1 and L are approximately 146.46, 144.90 and 144.94/s. Each phase starts from its own absolute Linux clock origin. Rounding the exact floating-point seconds quotient to ns matches the native conversion. Six IDs differ by 1 ns from a shortcut using floating-point multiplication by a billion. The total scheduled span is 244,054,248,624 ns. The controller measures the native process loop, excluding preparation and archiving. The previous 240 s limit would have been shorter than the schedule itself.

All runs used owner GET 128 B, policy E, one connection per slot, the same 271-partition map, three processes, slot 2 as leader in term 1, reactors on 1/2/3, timer on 4 and background work on 0/5/6/7. No concurrent builds or result analysis during issue. No replacement attempts. The original observation sources remained off and the disabled recorder emitted no events. All 40 blocks completed. The [phase census](od7-local-172/phases.csv) accounts for 491,520 measured and 40,960 warmup successes, including 274 and 41 replies respectively after issue. No capacity stop, startup refusal or timeout occurred.

#### 172.2 Control results

| Position | Order | Controller s | Peak measured occupancy | Replies after issue | Overall scheduled p99 A / B ms | p99 passed | CPU passed |
|---|---|---:|---:|---:|---:|---:|---:|
| Q00 reference | ABBABAAB | 254.20 | 12 | 8 | 2.037 / 2.066 | 6/6 | 5/5 |
| Q01 OFF/OFF | ABBABAAB | 253.54 | 13 | 8 | 2.159 / 2.160 | 6/6 | 5/5 |
| Q02 OFF/OFF | BAABABBA | 259.59 | 235 | 242 | 21.837 / 442.041 | 0/6 | 5/5 |
| Q03 OFF/OFF | ABBABAAB | 254.00 | 3 | 8 | 1.715 / 1.688 | 6/6 | 5/5 |
| Q04 OFF/OFF | BAABABBA | 253.13 | 3 | 8 | 1.711 / 1.667 | 5/6 | 5/5 |

All [30 p99 comparisons](od7-local-172/ranks.csv) used the original denominators, both origins to primary reply and the unrounded two-sided ±5% test relative to A. Exactly 23 passed including the reference. Q04 missed just F1 from SDK start, 1,579,947 versus 1,486,134 ns. The decrease of 5.938% violates reproducibility even though B was faster. The separate [same-order tests](od7-local-172/controls.json) compared each matching arm of Q00 to Q01 and Q03. Q01 passed 0/6 in A and 6/6 in B. Q03 passed 0/6 in both. All four of these cross-run CPU comparisons passed for every process and the sum. A single reference does not isolate a causal cost of the disabled implementation.

#### 172.3 Localizing the Q02 tail

Overall SDK p99 was 19.337 versus 439.929 ms. In B, all 492 [IDs from the overall scheduled p99 rank through the maximum](od7-local-172/tail-ids.csv) came from zero-based block 0, with 256 on F0, 236 on F1 and none on the leader. Each spent more than half of its elapsed time after SDK start. That interval accounted for 99.503% of summed latency over those same IDs. In A, 391 of the 492 were in block 1. There were 396 SDK intervals over 500 ms in the entire measured series, all in Q02 block 0. This end-to-end clock does not measure the duration of a specific server read wait.

The first Q02 measurement reached 235 occupied slots and ended issue with 235 replies still due. F0, F1 and L returned 100, 132 and 3 of them respectively during drain. Time from issue end to last reap was 798.713 ms. Only 232 of the 492 tail IDs replied after issue. The [two grids](od7-local-172/growth.csv) locate the only sustained deficits in this one block. The test removes the longest busy gap without removing any replies, as in §171.

| Slot | Grid start ms | Interval s | SDK starts | Replies | Growth | Replies/s |
|---|---:|---|---:|---:|---:|---:|
| F0 | 0 | 25.50–27.00 | 223 | 169 | 54 | 112.67 |
| F0 | 250 | 25.25–26.25 | 147 | 86 | 61 | 86.00 |
| F1 | 0 | 26.50–28.00 | 216 | 146 | 70 | 97.33 |
| F1 | 250 | 25.25–27.75 | 360 | 254 | 106 | 101.60 |

There was no such episode in warmup or on the leader. Removing Q02 from the OFF/OFF cohort removes all four episodes. Removing any other control leaves one affected position on both followers on both grids. The grids overlap. The [observed ranges](od7-local-172/roles.csv) and [exclusions](od7-local-172/leave-one-out.csv) establish no guaranteed service rate.

#### 172.4 CPU resolution and sensitivity

The smallest per-process A was 801 ticks, above the 352 needed for equal work. All [25 issue CPU tests](od7-local-172/cpu.csv) passed under the unchanged rule including the 32-tick correction. The A/B totals in Q02 were 13,745/13,453 and in Q04 were 6,028/5,942. The two positions share the same order and diagnostic build. Across all eight measurements the Q02 per-block totals of 2,850–3,885 were above the Q04 range of 1,464–1,563. This broad change in CPU coexists with a sustained deficit limited to one block.

[Thread counters](od7-local-172/thread-times.csv) in measurement block 0 show F0/F1/L runtime of 5,237/5,381/7,554 ms for Q02 versus 2,381/2,341/3,613 ms for Q04. Runnable delay was 29.93/20.12/23.78 versus 0.91/0.60/1.64 ms. No migrations were recorded during issue in the 320 timer and reactor samples. These counters cover whole phases and cannot identify the wait of an individual Tokio task.

[Retrospective slices](od7-local-172/slices.csv) leave the decision intact. Restricting Q02 to blocks 2–7 reduces the overall scheduled difference to +3.423% but only one of six comparisons falls inside ±5%. On blocks 2–5 the overall difference is +22.161%. In Q04, F1 from SDK start changes to −1.817% on 2–7. The evidence does not justify discarding initial blocks, extending warmup or attributing the result to reverse order.

<a id="od7-172-decision"></a>
#### 172.5 Decision and next work

[Independent review](od7-local-172/REVIEW.md) accepted the local analysis. The [two readers](od7-local-172/compare.json) agreed on 471,240 values in 14,280 complete slot windows and all four episodes. The [controller denied admission](od7-local-172/admission.json). Q05–Q08 remain unissued. Do not assign observer cost or infer an internal HTTP, Tokio or Raft cause from these results. [Checksums](od7-local-172/checks.json) · [Archive receipt](od7-local-172/verification.json).

[§6.1.3н](od7-h3-fixture-and-h2-process-plan.md#od7-172-next) proposes an offline matched-ID comparison of the localized slowdown and the broader shift in CPU, keeping the registered outcomes. [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-172) · [Pipeline status](od7-pipeline-status.md#od7-status-172). No product changes, external campaign, qualification, commit or push. The budget, ADR-0024, COMPAT, ±5%, 500 ms read bound, 64 MiB free-space threshold, 1,024 slots and 750 ms readiness interval are unchanged.

<a id="od7-local-173"></a>
### 173. Prior requests and the residual E/Linux tail

**Decision.** Accept the archival finding and change the order of work. The owner approved a separate unmarked B→E experiment, the investigation of consecutive requests, and a 64-byte application body in each direction for R9. The offline Q00–Q04 study in §6.1.3н remains useful for understanding local capacity. It no longer gates the new comparison. Q05–Q08 remain unissued. The earlier marker decisions, including the five rejected positions below, stand.

#### 173.1 Population and method

[Input hashes](od7-local-173/inputs.csv) identify all nine completed full E/Linux observations on P in §§160–161, including the plain side of the first paired E attempt. Four passed their original checks, five did not. All used the same owner sequence, seed 75007, leader 2 and a single connection per slot. The unmarked arm of each observation contains four blocks of 12,288 measured GETs. In 442,368 GETs the order of SDK starts followed the scheduled IDs. Repeated observations of this schedule do not sample nine different schedules.

The [reader](od7-local-173/replay.py) calculated each schedule-to-primary-reply p99 independently at rank 48,661 of 49,152. All boundaries were unique. The 491 strictly higher positions in each run give [4,419 tail rows](od7-local-173/tail_ids.csv). This definition differs from the inclusive cut in §172. At each SDK start the reader tested whether any earlier SDK call on the same slot in the same measured block still awaited a reply. The counter resets at every block. The test for consecutive requests instead counts adjacent scheduled IDs for the same owner, starting at one on a change. It looks backwards. The earlier k model looked towards the next scheduled request.

#### 173.2 Results by role and consecutive position

The unmarked p99 ranged from 1,303,606 to 1,322,260 ns. Followers accounted for 477–488 of the 491 tail GETs. An earlier call was still outstanding for **392–416 of 491** (79.8–84.7%) versus 22.4–22.5% outside the tail. Within the two followers alone the ranges were 81.25–86.07% and 33.6–33.8%. All ranges give extrema across the nine positions. [Per-position counts](od7-local-173/overlap.csv)

| Consecutive position on one follower | Measured GETs per run | Median schedule to reply, µs | Above the all-owner p99 per run |
|---|---:|---:|---:|
| First | 21,768 | 832–835 | 90–115 |
| Second | 6,344 | 947–953 | 47–62 |
| Third | 2,900 | 1,044–1,052 | 39–57 |
| Fourth | 1,088 | 1,142–1,159 | 45–70 |
| Fifth or sixth | 724 | 1,258–1,272 | 197–239 |

The last group represents 1.47% of all measured GETs and 40.1–48.7% of the tail. F0 contributed 544 such positions and F1 contributed 180. The same increasing trend appears from SDK start on each follower. The leader medians were 514–517 µs for the first GET and 492–499 µs for the fourth. It had no fifth or sixth GET. The grouping was chosen after inspection. Keep every position in the primary workload and confirm the pattern prospectively. [Counts and both clocks by slot](od7-local-173/streak.csv)

#### 173.3 Two paths through the marked follower tail

Five separate fully marked arms provided 245,760 measured GETs. Each used its own schedule cut. The join used block, request ID, physical slot, connection generation and correlation. Durations within the [dispatch loop](../../../../crates/hydracache-server/src/hc2.rs#L620) and the [proof acquisition interval](../../../../crates/hydracache-server/src/imap_owner_read.rs#L223) use a single server clock. Dispatch gaps require a predecessor. The proof interval includes the ReadIndex call and surrounding work. [Per-arm results](od7-local-173/marked.csv)

| Earlier reply at SDK start | Follower tail count | Median gap from previous dispatch end | Median current dispatch | Median proof interval |
|---|---:|---:|---:|---:|
| Outstanding | 409–419 | 12.2–12.5 µs | 699–706 µs | 643–651 µs |
| No outstanding predecessor | 61–75 | 1.03–1.64 ms | 1.44–1.52 ms | 1.37–1.45 ms |

The first group is consistent with consecutive work accumulating behind an earlier request. A reply can still be in transit after its dispatch completes. The inter-dispatch gap does not measure the queue wait. The second group points to a separate cost within the current proof acquisition. Without reliable request readiness and a neutral observer, the time attributable to head-of-line blocking in unmarked E remains unknown. Neither parallel dispatch nor a budget change follows.

An [independent implementation](od7-local-173/independent.json) checked all nine archive and analysis identities, 99 manifest entries, 36 unmarked blocks and 20 fully marked blocks. It matched all 4,637 rows across the five tables and detected a changed count. [Method and reproduction](od7-local-173/README.md) · [Updated work order](od7-h3-fixture-and-h2-process-plan.md#od7-173-order).

<a id="od7-clean-174"></a>
### 174. Preparing a separate unmarked B to E comparison

**Local preparation accepted. No new effect estimate.** This is a separate prospective design. It does not reopen any position in §§160–172. [Protocol](od7-local-174/PROTOCOL.md) · [Local plan](od7-local-174/plan.json) · [Unissued roster](od7-local-174/roster.csv) · [Review](od7-local-174/REVIEW.md).

#### 174.1 What the experiment can decide

B and E share the Linux connector. B disables QUICKACK and E enables Value and eligible standalone WINDOW_UPDATE calls. Within any one process the two inner arms repeat the **same policy**. Both use P with SDK and server event recording off. The build still supports observation. Timing this configuration alone cannot establish equivalence to a different shipping binary. The full ACK mechanism retains its separate evidence requirements. The SDK-only result does not supply server readiness, completion or response boundaries.

After fresh short controls, each of B/Linux, E/Linux, B/C1 and E/C1 needs four successful A/A pairs. Apply `20 × |b − a| ≤ a` to each integer p99 for both clocks across all owners, F0 and F1 in each round. A miss closes that cell and the corresponding comparison. A technical stop halts all further issue. A leader mismatch before preload is still a technical stop. No substitutions. For a mode with two admitted policies, compare fresh B,E and E,B processes, each with matching internal order. Report each E minus B difference by direction and arm. The repeatability tolerance is not a threshold on the policy effect.

| Prospective stage | Positions | Measured GETs per inner arm | Actual new measured GETs |
|---|---:|---:|---:|
| Short controls, outside the main matrix | 4 | 2,048 | 0 |
| Linux A/A and comparison | 8 + 4 | 49,152 | 0 |
| C1 A/A and comparison | 8 + 4 | 65,536 | 0 |

The 24 main positions would require at most 2,752,512 measured and 196,608 warmup GETs. For C1 retain the denominator, SDK p99.99 at rank 65,530 of 65,536 and counts at or above 25 and 40 ms. For Linux also retain the preceding overlap and consecutive position on the original schedule.

#### 174.2 Local checks and corrections

The historical reader accepted the full comparison stage while the generated registration validator rejected it. The historical reader also rejected short controls with recording off. The [private adapter](../../../../scripts/imap/od7-h4-prime/clean/bridge.py) binds the new protocol without editing those controls. Review caught a collision between registration directories. The corrected plan uses separate scopes for calibration, A/A and policy comparison. [Preparation](../../../../scripts/imap/od7-h4-prime/clean/prepare.py) pins the full local inputs and a local-only binary identity. It has no fresh stand calibration.

| Check | Result and limit |
|---|---|
| Generated input validation | 28 valid configurations and 168 rejected substitutions across three scopes. The local code checked inputs without dispatching a campaign. |
| Native Rust registration | The archived §162 plain01 fixture regenerated 28 local references in isolation, checking 384 main and 32 short windows. All ten matched groups reproduced the same plan under B and E. Four invalid registrations failed as expected. No GETs were issued. [Native validation](od7-local-174/native.json) |
| Controller and reader | 24 tests passed. An independent negative case exposed a missing consistency check between C1 p99 and the inclusive pause counts. The correction checks both p99 and p99.99. The independent suite then passed 42 API and four CLI checks. [Independent tests](od7-local-174/tester.json) |
| Sealed historical controls | The existing CPU, storage, network, fixed-owner and transfer checks reproduced the four §161 B/Linux A/A controls, including seven in-window samples in each of 32 measured blocks. [Control replay](od7-local-174/legacy.json) |
| Historical readback | Two implementations agreed on all 96 p99 values and four C1 pause summaries from 16 unmarked arms across 12 positions. These are reader controls. They cannot count as new A/A or a paired effect. [Per-position ranks](od7-local-174/ranks.json) |

The record keeps initial failures, including the namespace check, the first reader field mismatch, an incomplete verifier call, failed negative tests and corrections. The final [replay checks](od7-local-174/checks.json) and [bundle receipt](od7-local-174/verification.json) distinguish historical data, local registration, synthetic comparisons and unissued measurements.

<a id="od7-174-decision"></a>
#### 174.3 Decision and next work

[§175](od7-h3-fixture-and-h2-process-plan.md#od7-175-next) needs separate stand authorization. Before issuing measurements bind the actual binaries, controller, references, fresh preflight, calibrated forecasts and independent archive index. Check process chronology and store both within-order effects and between-order drift, CPU per GET, drain and network coverage. Carry forward the original outcomes. The local preview cannot authorize execution. Keep the mechanism study and the two-size continuous C4 check separate. I5 remains closed.

[R9](od7-local-174/R9.md) now specifies 64 application bytes each way. The authenticated exchange, compatibility review and actual idle and loaded observations are outstanding. A matching D1 and fresh saturation are still required for the absolute read decision. No product, COMPAT, ADR-0024, budget, 500 ms read bound, 64 MiB free-space threshold, 1,024-slot capacity or 750 ms readiness change. No AX42 run, qualification, commit or push. [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-174) · [Pipeline status](od7-pipeline-status.md#od7-status-174).

<a id="od7-clean-175"></a>
### 175. Clean owner GET diagnostics on AX42

#### 175.1 Registration and calibration

The owner authorized diagnostics under [§6.1.3р](od7-h3-fixture-and-h2-process-plan.md#od7-175-next). The [frozen protocol](od7-local-174/PROTOCOL.md) and [time and storage checks](od7-local-175/PROTOCOL.md) precede the first position. Both policies use one fresh offline Rust 1.94.0 release build of profile P from the full §161 source bundle. All 1,038 source files were checked. B disables QUICKACK on the new transport. E enables the Value and eligible standalone WINDOW_UPDATE triggers. The two lettered arms inside a position repeat the same policy with both event streams off. No old measurement enters the new denominator.

All four scheduler probes recorded runnable wait. The launcher verified a nominal 200 µs emulated round trip with 199,936 ns readback, distinct from R9. The owner map, leader in slot 2, seed 75007, one connection per slot, cores 1–3 for reactors and 4 for the generator were fixed. Four ABBA controls completed 16,384 measured and 4,336 warmup GETs. All 16 measured windows contained 5–7 network observations each. Independent reading of the four original TAR files matched all 48 p99 values and denominators. Short controls have no A/A vote.

| Control | Elapsed, s | Largest drain, ms | Projected seconds | Projected drain, ms |
|---|---:|---:|---:|---:|
| B/Linux | 6.570 | 41.823 | 157.688 | 1,003.750 |
| E/Linux | 6.424 | 0.930 | 154.173 | 22.330 |
| B/C1 | 6.849 | 0.787 | 219.182 | 25.190 |
| E/C1 | 6.645 | 0.812 | 212.656 | 25.975 |

All projections fit the 600 s and 30 s limits. At least 937,365,504 persistent bytes remained during calibration against a 256 MiB forecast plus 64 MiB for drain and 64 MiB protected space. Registration of the 16 A/A positions used the calibration receipt and fresh launcher checks. The protocol stops the whole series on a technical failure. A repeatability miss withholds the remaining rounds of that cell and the corresponding mode comparison.

<a id="od7-175-aa"></a>
#### 175.2 Five completed pairs and one startup refusal

**Technical stop at slot 5 (zero-based).** Four first-round pairs finished, followed by E/C1 in the reverse round. Each passed all six checks. The next fresh process group, B/C1 round 2, rejected its initial leader before preload. The [terminal decision](od7-local-175/tables/decision.json) closes the remaining ten A/A and all eight possible comparison positions. The latter belonged to the plan only. No comparison scope was registered. No replacement was attempted.

[Interactive results](od7-local-175/tables/overview.html) · [All 24 slots](od7-local-175/tables/roster.csv) · [All 30 checks](od7-local-175/tables/aa.csv) · [Arm metrics](od7-local-175/tables/arms.csv) · [Timing and digests](od7-local-175/tables/positions.csv)

| Policy and round | GETs per arm | Schedule p99, A / B, µs | SDK p99, A / B, µs | Largest signed deviation by absolute value | Passed so far |
|---|---:|---:|---:|---|---:|
| B/Linux 1 | 49,152 | 5,835.558 / 5,832.830 | 5,767.742 / 5,764.923 | −0.068% F1 schedule | 1/4 |
| E/Linux 1 | 49,152 | 1,307.278 / 1,291.531 | 1,242.149 / 1,227.429 | −2.853% F0 schedule | 1/4 |
| B/C1 1 | 65,536 | 893.705 / 881.745 | 875.705 / 863.915 | −2.605% F0 schedule | 1/4 |
| E/C1 1 | 65,536 | 874.935 / 873.856 | 858.545 / 856.486 | −2.656% F1 SDK | 1/4 |
| E/C1 2 | 65,536 | 884.394 / 886.135 | 866.525 / 869.645 | +2.000% F0 SDK | 2/4 |

The two p99 columns cover all owners. For each pair the exact integer test `20 × |b − a| ≤ a` also covered F0 and F1 separately. Both readers agreed on the 60 ranks, denominators, five process CPU summaries and six C1 pause summaries. The five successful pairs contributed 589,824 measured and 40,960 warmup GETs. Every [measurement window](od7-local-175/tables/blocks.csv) had 7–12 complete network samples, 379 in total. The 16 Linux blocks issued 1,745.171–1,745.179 GET/s. This rate excludes drain.

| Pair | Total process CPU, µs/GET, A / B | Completed GET/s including drain, A / B | Maximum measured drain, ms, A / B |
|---|---:|---:|---:|
| B/Linux 1 | 618.3 / 617.7 | 1,735.5 / 1,735.5 | 40.336 / 41.807 |
| E/Linux 1 | 625.0 / 623.2 | 1,745.2 / 1,745.2 | 0.491 / 0.472 |
| B/C1 1 | 609.6 / 606.4 | 1,441.6 / 1,454.2 | 0.794 / 0.767 |
| E/C1 1 | 594.3 / 614.5 | 1,478.6 / 1,473.4 | 1.140 / 0.798 |
| E/C1 2 | 608.2 / 611.4 | 1,471.9 / 1,470.0 | 0.807 / 0.803 |

CPU sums generator and three member process deltas at 100 ticks/s, divided by measured GETs. Between completed A/A process groups, gaps ranged from 29.095 to 121.246 seconds, including export and verification. They are outside the latency samples. The next start followed 29.064 seconds after the last completed group.

<a id="od7-175-stop"></a>
#### 175.3 Why issuance stopped

The [failed transfer](od7-local-175/tables/partial.json) is bound to the exact registration and TAR. The initial CPU placement was accepted. The owner observation found **slot 0 in term 1, epoch 3** against required slot 2. All 271 primary/backup pairs matched. Rebuilding the map digest from the same ordered roster and pairs with only the leader changed reproduced both hashes. There is no evidence of a leader transition during measurement. The test stopped at the first observation.

In the frozen P sources, `imap_od7_fixed_owners.rs` lines 139–142 and 629–639 hash and check the leader. In `imap_od7_ax42.rs` the initial check at lines 1070–1091 precedes preload at 1148–1152 and the final placement request at 1349. The failed run exited with code 101, 0/8 blocks, zero preload, warmup or measured operations and zero retained server events. The launcher reported the missing final handshake after this exit. The original 22 exported files and six inner manifest entries were verified. Both handshake states and the failure remain in the archive.

[Ten placement records](od7-local-175/tables/placement.csv) show why start order alone cannot resolve this. All main-thread start ticks were tied within each triple. Slot 2 recorded the first completed grid drive in seven triples, including the refusal. In that case the slot 1 and slot 0 attestations followed by 5.159 and 15.571 ms. In three successful triples slot 1 recorded it first. These attestations do not time listener readiness or votes. The frozen process launcher starts 2, 0, 1. The timer can run before all listeners are ready. The order of bind, ticks and votes in this election is unknown. Related refusals occurred in §§160, [161](#od7-161-incident) and [170](#od7-local-170).

<a id="od7-175-tail"></a>
#### 175.4 What the controls show

**C1.** Each entry is one unmarked arm with 65,536 measured GETs. Counts are inclusive and p99.99 uses rank 65,530 from the SDK start. The counts at 25 and 40 ms were the same within each arm.

| Control | ≥25 ms A / B | ≥40 ms A / B | SDK p99.99, ms A / B |
|---|---:|---:|---:|
| B/C1 1 | 25 / 17 | 25 / 17 | 41.087 / 40.985 |
| E/C1 1 | 0 / 0 | 0 / 0 | 2.022 / 2.107 |
| E/C1 2 | 0 / 0 | 0 / 0 | 1.912 / 1.983 |

These are unequal exposures of 131,072 and 262,144 GETs. An ordinary p99 below 0.9 ms coexisted with 42 long pauses under B. Zero observed E events leaves the population rate open. The clean controls cannot establish the exact packet mechanism.

**Linux.** Each arm has 491 observations strictly above its own all-owner p99. The [per-arm regression](od7-local-175/tables/linux-tail.csv) uses SDK latency against the number of scheduled positions to the next request for that slot in the same block. It retains all finite distances. No SDK start inversions or ties were found. There is no pairing between policies in this table.

| Control and arm | Predecessor outstanding, tail / 491 | Outstanding, rest / 48,661 | Finite k / no successor | Slope, µs per step | R² |
|---|---:|---:|---:|---:|---:|
| B 1 A | 491 | 45,341 | 480 / 11 | 555.575 | 0.9781 |
| B 1 B | 491 | 42,201 | 482 / 9 | 570.901 | 0.9999 |
| E 1 A | 421 | 10,917 | 491 / 0 | −10.360 | 0.0050 |
| E 1 B | 412 | 10,899 | 491 / 0 | −10.654 | 0.0097 |

The fixed sequence again concentrates E's residual tail in [same-follower runs](od7-local-175/tables/linux-streak.csv). Positions five and later account for 724 of 49,152 GETs per arm and 243 and 241 of the 491 schedule tails. F0 contributed 197 and 195, F1 46 in each. Follower schedule medians rose from 832.350 / 832.211 µs at position one to 1,268.929 / 1,256.291 µs at position five or later. These observations strengthen the case for the separate order experiment in §176. Overlap alone cannot separate time waiting behind another GET from this request's own ReadIndex.

<a id="od7-175-decision"></a>
#### 175.5 Acceptance and next work

**Accept the five verified controls and the technical refusal. Both modes remain unadmitted.** No cell reached 4/4. This series provides no estimate of the clean B→E effect or between-order drift. The absolute budget and qualification remain open. The [six archived records](od7-local-175/tables/records.json) and [independent index](od7-local-175/tables/independent-index.json) replay the five passes and terminal refusal, with no pending slot. A review found that the first offline summary had applied the refusal after evaluating the five successes. The corrected replay evaluates the sixth record directly. This correction did not issue another process.

The [recovery proposal](od7-h3-fixture-and-h2-process-plan.md#od7-175-startup-next) compares the original startup with S2 locally, without workload. The earlier [S1/S2 controls](#od7-163-start) do not compare unmodified P with S2. Keep any change of fixture, repeat rule or new AX42 registration subject to a separate decision. Preserve the [hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-175), [pipeline status](od7-pipeline-status.md#od7-status-175) and [reproduction instructions](od7-local-175/README.md). C4, I5, R9 and release qualification are separate. No change to product code, contracts, latency budget, four-pair ±5% test, 500 ms read bound, 750 ms readiness, 1,024 slots or 64 MiB free-space floor. No commit or push.

<a id="od7-local-175a"></a>
### 175a. Local leader selection before workload, P versus S2

**Accept S2 as a local diagnostic candidate.** In both failed P starts, slot 0 initiated an election on its own timer, won slot 1's vote and reached a majority in term 1. In one race slot 0 had requested that vote before slot 2 explicitly campaigned. In the other, slot 2 submitted first and slot 1 processed slot 0 first. Waiting at both startup points prevented early ticks and requests in the observed S2 starts. The [historical B/C1 refusal](#od7-175-stop) has the same leader, term and assignments but lacks the event stream needed to attribute that particular election.

[Registered design](od7-local-175a/PROTOCOL.md) · [Results and reproduction](od7-local-175a/README.md) · [Election timeline](od7-local-175a/tables/overview.html) · [Independent review](od7-local-175a/REVIEW.md)

#### 175a.1 Design and outcome

On 17 December 2026 the local WSL controller executed all 22 registered positions in order on loopback. Fresh processes started in order 2, 0, 1. One release-mode harness and server built from the 1,038 pinned §175 inputs plus a diagnostic overlay served both policies. P preserved the original startup ordering. S2 waited for live listener markers from all three members before creating the 50 ms interval and before the explicit campaign. Both used the same roster, 271 assignments, expected leader 2 and term 1. The local harness used E/Linux metadata. It [stopped before preload](../../../../scripts/imap/od7-h4-prime/repeat/local/startup_p_s2/install.py#L160) in both arms. No warmup, GET, measured block, replacement or external run occurred.

| Startup recording | Added delay before bind | P admitted | S2 admitted | P leader in first and second observations |
|---|---|---:|---:|---|
| ON | None | 2/2 | 2/2 | 2 both times |
| ON | Slot 0, 400 ms | 2/2 | 2/2 | 2 both times |
| ON | Slot 1, 400 ms | 2/2 | 2/2 | 2 both times |
| ON | Slot 2, 400 ms | 0/2 | 2/2 | 0 in both starts, still 0 after a 500 ms wait |
| OFF | None | 2/2 | 2/2 | 2 both times |

The two additional S2 negative controls are outside these denominators. [All 22 results](od7-local-175a/tables/starts.csv) include four native refusals. Across 61 available placement snapshots, all 271 ordered primary/backup pairs matched and the term was 1. The full map digest includes the leader, so its mismatch in u08-p and u09-p was correct. The second sample after each refusal served only as evidence. OFF disabled startup recording and kept S2's gate. Agreement at zero injected delay does not establish recorder neutrality under skew or a population failure rate.

#### 175a.2 Why the preferred candidate can lose

The [startup sequence](../../../../crates/hydracache-server/src/grid_host.rs#L280) spawns the grid drive before starting the local transport. Only the bootstrap member explicitly campaigns after its own transport starts. The [first drive interval](../../../../crates/hydracache-server/src/grid_host.rs#L800) can already tick. The [sorted voter IDs](../../../../crates/hydracache-server/src/grid_host.rs#L1546) put slots 2, 0, 1 in that order. Their [election tick settings](../../../../crates/hydracache-server/src/grid_host.rs#L1616) are 5, 7, 9. The [Raft configuration](../../../../crates/hydracache-cluster-raft/src/lib.rs#L279) uses the [default range](../../../../vendor/raft/src/config.rs#L138) and [randomizes the timeout](../../../../vendor/raft/src/raft.rs#L2802) within [N, 2N). A [promotable member can start an election](../../../../vendor/raft/src/raft.rs#L1081) when that threshold is reached. The immediate first tick and overlapping ranges permit a competing election during the 400 ms delay. The actual random draws were not recorded. Neither launch order nor the lower timeout reserves the leadership.

T is the latest first pending server poll after successful bind across all three listeners. Cross-process timestamps use the same local monotonic clock. Submission is recorded [before HTTP send](../../../../scripts/imap/od7-h4-prime/repeat/local/startup/install.py#L128). The [receiver step](../../../../scripts/imap/od7-h4-prime/repeat/local/startup/install.py#L152) brackets Raft processing. These stamps do not measure wire arrival or the exact instant of the internal transition.

| Eight ordinary recorded starts per policy | P | S2 |
|---|---:|---:|
| Explicit campaigns before T | 8 | 0 |
| First 16 tick calls per member, calls / successful returns | 384 / 384 | 384 / 384 |
| Calls before T / nonzero deadlines definitely due by T | 162 / 144 | 0 / 0 |
| PreVote / Vote requests submitted before T | 22 / 10 | 0 / 0 |
| PreVoteResponse / VoteResponse submitted before T | 12 / 4 | 0 / 0 |
| Requests before target readiness / before target bind began | 13 / 11 | 0 / 0 |
| Leaders observed before T | 4 | 0 |
| Nonzero deadlines already due / ambiguous at own timer release | No gate | 0 / 0 |

[Tick bounds](od7-local-175a/tables/ticks.csv) exclude the immediate first deadline from debt. Neither policy had successive calls less than 25 ms apart. Early running in P and a burst of overdue ticks on release are different hypotheses. Among [17 P messages submitted before target bind](od7-local-175a/tables/ballots.csv), 4 PreVote, 4 Vote and 3 PreVoteResponse had an unambiguous connection error before bind, no HTTP status and no contrary delivery. Six submissions shared five repeated identities and were left unresolved. Two early error returns in u09-p cannot be uniquely paired. The request-only error count is eight. A connection error alone is insufficient to explain the winner. For example, u04-p lost both kinds of request to slot 0 before bind and still elected 2 with slot 1's vote.

<a id="od7-175a-races"></a>
#### 175a.3 Two paths to the same majority

All times below are milliseconds from T, with negative values before T. [Decisive votes](od7-local-175a/tables/decisions.csv) and [ordered events](od7-local-175a/tables/events.csv) retain nanoseconds. Each winner observed exactly one processed positive external VoteResponse before the first leader state.

| Event | u08-p | u09-p |
|---|---:|---:|
| First recorded PreVote submission by 2 | −50.757647 | −151.328398 |
| Ninth tick call at 0 | −3.000092 | −0.061988 |
| PreVote submission from 0 to 1 | −2.930804 | −0.015062 |
| Explicit campaign begins at 2 | −0.171785 | −0.098545 |
| Vote submission from 2 to 1 | None | +3.635169 |
| Vote submission from 0 to 1 | −0.266247 | +3.669775 |
| Vote step begins at 1 for 0 | +0.344301 | +4.262826 |
| Positive VoteResponse submission from 1 to 0 | +1.033049 | +4.536287 |
| Vote step begins at 1 for 2 | None | +4.683331 |
| Negative VoteResponse submission from 1 to 2 | None | +4.698907 |
| Positive response step begins / returns at 0 | +1.620042 / +2.441249 | +5.208719 / +5.675401 |
| First leader state at 0 | +2.451761 | +5.685652 |

**u08-p.** Slot 0 submitted Vote to 1 about 94 µs before slot 2's explicit campaign. Slot 2 had already attempted PreVote while its own listener was unavailable. No Vote submission by slot 2 was recorded. Slot 0 processed the grant from 1 before the later grant from 2.

**u09-p.** The explicit campaign preceded slot 0's ninth tick. Slot 2 initiated Vote submission to 1 about 35 µs ahead of 0. At slot 1 the processing order reversed by about 421 µs. Slot 1 granted 0 before processing and rejecting 2. This directly identifies the deciding order. The interval between submission and processing does not isolate a particular scheduling or transport delay.

**Matched S2 controls.** In u07-s2 and u10-s2, slot 2 explicitly campaigned at +5.701399 and +5.673090 ms. It processed a grant from slot 1 and was first observed as leader at +10.398506 and +13.485155 ms. The two waits were changed together. These controls demonstrate their combined effect for this matrix.

#### 175a.4 Checks and decision

Without member 0, both survivors timed out before timer creation or campaigning. Omitting slot 1's first-tick witness refused admission despite 48 successful calls and returns. In each of 18 admitted starts, copied observations rejected both alternate leaders, each of 271 individual pair swaps and a changed term, then accepted the restored value. [Independent replay and event reconciliation](od7-local-175a/tables/agreement.json) matched all 22 archives. Restoring 1,236 files from the first two verified archives reproduced [all ten outputs](od7-local-175a/tables/restored.json) byte for byte.

Retain the [closed §175 decision](#od7-175-decision). The [next proposed step](od7-h3-fixture-and-h2-process-plan.md#od7-175a-next) needs owner agreement on diagnostic S2 and a local check of the clean harness. A new external series would require separate authorization, fresh calibration and complete A/A. No prior pair carries over. [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-175a) and [pipeline](od7-pipeline-status.md#od7-status-175a) reflect these limits. No change to product code, ADR-0024, COMPAT, latency budget, four-pair ±5% admission, 500 ms read bound, 750 ms readiness, 1,024 slots or 64 MiB free-space floor. No AX42, qualification, commit or push.

<a id="od7-local-175b"></a>
### 175b. S2 integration in the clean H4′ fixture

**Accept the diagnostic integration for local startup.** On 17 December 2026 all eight registered process groups reached both owner checks, with leader 2 in term 1 and all 271 ordered primary/backup assignments intact. The harness stopped before preload every time. Five starts emitted an untimed quorum-readiness warning. Listener readiness alone cannot establish continuous quorum. This phase produced no latency samples, calibration, A/A admission or B→E effect estimate.

[Registered procedure](od7-local-175b/PROTOCOL.md) · [Results and reproduction](od7-local-175b/README.md) · [Review](od7-local-175b/REVIEW.md) · [Verification](od7-local-175b/verification.json)

#### 175b.1 Scope of the change

The owner approved S2 following [§175a](#od7-local-175a). The [installer](../../../../scripts/imap/od7-h4-prime/clean/s2/install.py) verified the 1,038 pinned files from the plain §175 source archive, then changed four Rust files and added two in a disposable copy. The same optimized Linux harness and server served all four cells and both orders. The checkout's product files, existing H4′ tools and archived registrations were preserved.

- The [harness](../../../../scripts/imap/od7-h4-prime/clean/s2/harness.rs) creates a fresh private directory and a random 128-bit start ID. It starts members in order 2, 0, 1 and publishes a physical-slot roster of the three direct children. The [server gate](../../../../scripts/imap/od7-h4-prime/clean/s2/gate.rs) checks live process identity, parent, start ticks, executable and startup parameters. Each listener attests to its first pending poll after bind. The server verifies all three entries before releasing the grid drive to create its original 50 ms interval. Slot 2 checks again immediately before campaigning. The startup waits share a four-second deadline per member.
- The [server overlay](../../../../scripts/imap/od7-h4-prime/clean/s2/server.py) observes the first poll only. The original future then runs directly. There are no §175a tick or vote journals, delay injections or new request-path probes. The grid code from the admission drive onward and the workload region from payload preparation to the end of execution match the pinned plain source byte for byte. Startup admission records remain available with request recording disabled.
- The diagnostic comparator pins the leader and complete map before spawning. It now rejects a term other than 1 even on the first observation. Previously a comparison against the preceding observation alone could accept a consistently wrong term. The ordinary initial observation, 500 ms interval and stable observation were retained. The local entry requires loopback and stops after admission. The isolated measurement branch was inspected statically and was never executed in this phase.

#### 175b.2 Registration and startup results

The first offline comparison rejected all eight reference pairs. The registration control that uses one of those references also stopped, giving nine test errors before any cluster start. The original references and failed logs are preserved. The Rust [schedule hash](../../../../crates/hydracache-server/tests/support/imap_od7_fixed_owners.rs#L195) covers the block descriptor and its ordered slots. The descriptor includes network isolation. Using the same slots extracted from verified §175 B/Linux and B/C1 archives, two readers reproduced [128 pairs of schedule hashes](od7-local-175b/tables/schedules.csv), one digest per network setting. Ordered key and endpoint hashes, terminal IDs and gap histograms matched. All eight deliberately damaged reference hashes were rejected.

| Policy and generator | ABBABAAB | BAABABBA | Correct snapshots | Executed blocks |
|---|---|---|---:|---:|
| B/Linux | b01 passed | b08 passed | 4/4 | 0 |
| E/Linux | b02 passed | b07 passed | 4/4 | 0 |
| B/C1 | b03 passed | b06 passed | 4/4 | 0 |
| E/C1 | b04 passed | b05 passed | 4/4 | 0 |

The orders are input plans only. [All eight archives](od7-local-175b/tables/starts.csv) contain different group IDs, the same launch path after allowing for the working directory and policy, three ready markers, three timer releases, one campaign release and one placement handshake each. All three adapter policies matched each registration. The 24 server request journals were empty. The local input retained the Linux paced limit of 1,024 and C1's one outstanding request. No GET, warmup or preload was issued. These starts have no statistical weight in A/A or a failure-rate estimate.

**Readiness finding.** Slot 2 logged `HC_RAFT_QUORUM_NOT_READY` once in each of [b01, b03, b04, b07 and b08](od7-local-175b/tables/notices.csv). The [status check](../../../../crates/hydracache-server/src/cluster_status.rs#L404) calls [has_quorum](../../../../crates/hydracache-server/src/grid_host.rs#L3559), which counted one reachable voter, one voter in the committed membership view and three known peers out of three voters. The messages carry no monotonic timestamps. The evidence cannot place them before, between or after the two placement checks. It cannot demonstrate loss of an established quorum. Preserve the logs and correlate the warning with startup, admission and shutdown in the next diagnostic protocol.

#### 175b.3 Negative controls and recovery

For each admitted group, the comparator rejected the two alternate leaders, all 271 one-at-a-time role swaps, term drift and an invalid initial term on copies. Restoring the original observation passed. The local entry rejected an old recording override and a reused startup directory. The native tests also covered unavailable and unrelated PIDs, stale start times, wrong executable, mismatched start ID and slot, expired wait and premature listener exit.

A separate [process test](od7-local-175b/PROBE.md) compiled the identical gate module in a small listener executable. It ran no Raft cluster. The positive control obtained all four releases. The two remaining checkers independently rejected a member that exited after both had published readiness, a live member that never marked readiness, a stale ID and a live unrelated executable. Each negative case yielded [zero releases](od7-local-175b/tables/controls.csv). The actual timeout checks completed after 4.001471 and 4.001614 s from probe entry. These controls do not establish behavior after a running Raft member fails.

The [independent reader](../../../../scripts/imap/od7-h4-prime/clean/s2/verify.py) verified 304 TAR entries including manifests, eight identities, 16 observations and all schedules. The initial reader path error and preflight failures are retained. The [reconciliation](od7-local-175b/tables/agreement.json) agrees on every start. A separate [local dispatch guard](../../../../scripts/imap/od7-h4-prime/clean/s2/dispatch.py) now records issuance before execution and preserves the incomplete position on interruption or archive failure. It passed eight synthetic checks including signals during archive verification and receipt writes. The completed series used the original pinned launcher. No start was repeated to test the guard. Restoring 315 files from two SHA-256 verified archives reproduced [all eight outputs](od7-local-175b/tables/restored.json) byte for byte.

#### 175b.4 Decision

Keep [§175](#od7-175-decision) closed. No result here establishes the exact cause of the historical refusal. The [next proposed step](od7-h3-fixture-and-h2-process-plan.md#od7-175b-next) requires separate authorization for AX42, validation of isolated-network startup and export, a fresh registration, four calibrations and the full four-pair ±5% test in each cell. Only a mode with both policies admitted may proceed to B,E and E,B. [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-175b) and [pipeline](od7-pipeline-status.md#od7-status-175b) retain the readiness question and these conditions. No change to ADR-0024, COMPAT, latency budget, 500 ms read bound, 750 ms readiness, 1,024 paced slots or the 64 MiB free-space floor. No AX42 session, qualification, commit or push.

<a id="od7-stand-175c"></a>
### 175c. S2 on AX42, clean A/A and the effect of QUICKACK

18 December 2026, local reporting date. **All four calibrations and 16 A/A pairs passed. Both Linux comparison orders are complete. C1 has one complete order and one unmatched E measurement.** The owner authorized diagnostics under [§6.1.3у](od7-h3-fixture-and-h2-process-plan.md#od7-175b-next). [Registration](od7-local-175c/PROTOCOL.md) · [Results and reproduction](od7-local-175c/README.md) · [Interactive results](od7-local-175c/tables/overview.html) · [Independent review](od7-local-175c/REVIEW.md).

#### 175c.1 Scope and invariants

The [freezer](../../../../scripts/imap/od7-h4-prime/clean/stand_s2/freeze_s2.py) verified the 1,038-file §175 bundle. The disposable copy has four replacements and two additions. Relative to §175b, the [extra capture](../../../../scripts/imap/od7-h4-prime/clean/stand_s2/overlay.py) affects only three test files. The measurement loop and server drive region remained byte-identical. Both policies used the same two newly built release executables, the same Linux transport and the same startup barrier. The [build receipt](od7-local-175c/verification.json) has SHA-256 `892208e1d6fa1a57b8427fe27e1bd1355c5aa2fbefd4ba8aa30c5c473bd1e60e`. B disables QUICKACK. E requests it for Value and the specified WINDOW_UPDATE path. The repeated arms A and B inside one process group always share its policy.

Each position used a new three-member group, separate network namespace and fresh S2 directory. Owner GETs returned 128 bytes. The fixed map has 271 primary/backup pairs, the expected leader is slot 2 in term 1, and the Linux pacer runs at 1,745.185762579507 requests/s. C1 is sequential. Observation sensors are off. Each [registration](od7-local-175c/tables/registrations.json) verified six traffic directions twice and a configured round-trip delay of 199,936 ns at the nominal 200 µs point. This setting does not measure R9 inter-member RTT. We verified the isolated CPUs 1–4, separate control CPUs and scheduler accounting before measurement. All 32 calibration phases and all 256 A/A warmup and measurement phases matched the previous reference plans. For each fresh B/E pair the two plans match, including order, placement and build.

#### 175c.2 Calibration and admission

The [four calibrations](od7-local-175c/tables/positions.csv) completed 16,384 measured and 4,336 warmup GETs. Each used four ABBA blocks. Every control had one warning visible at admission, with no later marker. The largest projected position took 210.189 s of the 600 s allowance. The largest projected drain was 0.999422 s of 30 s. The full forecast allowed 256 MiB persistent growth, a 64 MiB drain reserve, the separate 64 MiB free-space floor, 1 GiB scratch and 2 GiB local transfer space per position. Short runs contributed no A/A passes.

All **16/16 independent A/A pairs** passed, four for each combination of policy and generator. Across 1,835,008 measured GETs all [96 p99 comparisons](od7-local-175c/tables/aa.csv) met the inclusive ±5% test. The maximum absolute change was **+4.007%**, E/Linux round 2, follower 1 from SDK start, 1,215,350 to 1,264,049 ns. In the exact position that failed before preload in §175, B/C1 round 2 completed 131,072 measured GETs with 28 matching owner observations. The [independent ID reader](../../../../scripts/imap/od7-h4-prime/clean/stand_s2/raw_ranks.py) corroborated the decisions before the comparison registration. No previous pair was counted.

<a id="od7-stand-175c-effects"></a>
#### 175c.3 Paired effects on new process groups

The planned orders were B then E on ABBABAAB, followed by E then B on BAABABBA. The sign is E minus B for the same repeat label and block order. Each Linux arm contains 49,152 GETs and each C1 arm contains 65,536. The ranges describe individual arm p99s, with four matched contrasts for Linux and two for the direct C1 order. Arms from one process group share its environment. [All six ranks per arm](od7-local-175c/tables/effects.csv) · [Order drift](od7-local-175c/tables/drift.csv) · [Per-arm exposure](od7-local-175c/tables/arms.csv).

| Mode and clock, all owners | B p99, ms | E p99, ms | Paired E − B, ms | Relative change |
|---|---:|---:|---:|---:|
| Linux, scheduled release | 5.833–5.837 | 1.311–1.329 | −4.521 to −4.508 | −77.52% to −77.24% |
| Linux, SDK start | 5.764–5.769 | 1.246–1.263 | −4.518 to −4.506 | −78.38% to −78.11% |
| C1, scheduled release, direct only | 0.879–0.883 | 0.867–0.869 | −0.01368 to −0.01188 | −1.55% to −1.35% |
| C1, SDK start, direct only | 0.863–0.867 | 0.850–0.853 | −0.01377 to −0.01285 | −1.59% to −1.49% |

**Linux.** All 24 contrasts were negative. Changing the process order shifted the scheduled effect by +8.240 and +13.263 µs. The scheduled p99 fell by 7.266–7.303 ms on follower 0 and 3.354–3.387 ms on follower 1. The [CPU and drain table](od7-local-175c/tables/paired-costs.csv) puts combined process CPU at 612.0–614.0 µs/GET for B and 614.2–615.8 µs/GET for E. The largest paired change is 19 ticks, below the conservative 32-tick rounding allowance per arm from four processes and four measurement blocks. The largest block drain fell from 41.424 to 0.535 ms. The fixed offered rate does not measure saturation capacity.

**C1, direct order only.** At 131,072 measured GETs per policy B had 42 SDK calls lasting at least 40 ms, E had none at or above 25 ms. Per-arm p99.99 was 41.045–41.153 ms for B and 3.010–3.036 ms for E. Combined CPU/GET changed by −0.075% and +0.474%, while generator CPU/GET rose by 7.51% and 7.96%. Check this component separately in a complete crossover. The [A/A samples](od7-local-175c/tables/by-phase.csv) independently contained 168 such pauses for B and zero for E at 524,288 GETs each. They do not replace the missing comparison. The first order alone cannot establish a repeatable C1 p99 effect.

#### 175c.4 What remains in the Linux tail

On each fresh comparison arm there were 491 responses strictly above its own all-owner SDK p99. We fit latency against the planned distance to the next request to that owner within the block. The [four B slopes](od7-local-175c/tables/linux-tail.csv) were 521.5–555.4 µs/slot with R² 0.929–0.978, excluding 8–10 end-of-block cases per arm without a successor. E gave −22.3 to −9.5 µs/slot with R² 0.009–0.023 and zero missing successors. No successor mismatches were discarded. This is consistent with the earlier ACK-sensitive delivery mechanism. The clean run contains no packet or server request trace to identify it anew.

For E, 1,643 of 1,964 tail GETs (83.7%) started while an earlier SDK call to the same owner was outstanding. [Fifth and later consecutive follower requests](od7-local-175c/tables/linux-streak.csv) occupied 2,896 of 196,608 measured IDs (1.47%) and contributed 888 of those 1,964 tail IDs (45.2%). All 888 overlapped. There were also 321 tail GETs without such overlap. This separates two observable populations. It does not locate the wait inside the RPC or establish the service time of ReadIndex. The eight earlier E/Linux A/A arms showed 3,330 overlaps and 1,912 fifth-or-later hits among 3,928 tail IDs. They remain outside the effect estimate.

<a id="od7-stand-175c-transfer"></a>
#### 175c.5 Interrupted response, preserved evidence and scope of acceptance

The local coordinator disappeared while waiting for the original response of slot 22, `comparison-e-c1-2`. The external SSH exit and original stdout are unknown. No export had started and no later slot had been launched. A read-only probe found the original completed attempt receipt, native exit 0, eight blocks, a passed verdict and unchanged host queue discipline. The SHA-256 of that receipt was `6d67e9eb320d8ed00c98b8f0e6e7720135de2b020afa04763c07bf5790fff317` both before and inside the first export. All 130 files verified. [Separate read-only replay](od7-local-175c/tables/partial.json) confirmed 131,072 measured GETs, ranks, CPU, all owner checks and no SDK pause ≥25 ms. No workload was repeated.

Automatic approval review blocked the irreversible disposal of this position's private journal and temporary files. No disposal receipt exists for it. The original issue record is open. The [offline report](../../../../scripts/imap/od7-h4-prime/clean/stand_s2/pending_report.py) separates its data from the 26 closed positions, records slot 23 as withheld and preserves the refusal of the normal history check to advance. No synthetic SSH exit, journal receipt or decision was supplied. The remaining position is `comparison-b-c1-2`. Any continuation must verify the original registration, account for the interruption and retain the actual gap between starts. The [roster](od7-local-175c/tables/roster.csv) prevents credit for an unmatched arm.

All 27 executed groups had leader 2 in term 1 and 271/271 assignments at every one of 708 sampled boundaries. The [26 closed groups](od7-local-175c/tables/s2.csv) account for 680 observations, the held group for 28. All 20 [warning markers in closed groups](od7-local-175c/tables/notices.csv) and one in the held group were visible by the post-admission log snapshot. No new marker appeared through teardown. Buffering precludes exact event times. Sampled success does not establish continuous quorum or resolve the historical election race.

**Decision.** Accept the calibration, A/A and Linux policy effect for this diagnostic. Leave C1 open pending a complete reverse order. Keep the S2 startup barrier in the diagnostic fixture. The [updated plan](od7-h3-fixture-and-h2-process-plan.md#od7-175c-next), [hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-175c) and [pipeline](od7-pipeline-status.md#od7-status-175c) separate the C1 dependency from offline §176 work. No C4, I5, R9 measurement, absolute budget decision or qualification. ADR-0024, COMPAT, latency budget, 500 ms read limit, 750 ms readiness, ±5% and the 64 MiB floor are unchanged. No product tree edits, commit or push.

<a id="od7-stand-175d"></a>
### 175d. Completed S2 crossover after the interrupted C1 transfer

18 December 2026. **Both comparison orders are complete. E removed the observed long C1 pauses in both orders. The all-owner C1 p99 changed sign.** The clean Linux result from [§175c](#od7-stand-175c-effects) stands. [Current results](od7-local-175d/README.md) · [Interactive comparison](od7-local-175d/tables/overview.html) · [Independent review](od7-local-175d/REVIEW.md) · [Original protocol](od7-local-175c/PROTOCOL.md).

#### 175d.1 Resuming the original registration

The owner authorized disposal of the temporary journal and private scratch for the verified E/C1-2 attempt and completion of B/C1-2 under [§6.1.3ф](od7-h3-fixture-and-h2-process-plan.md#od7-175c-next). The original [interrupted state](#od7-stand-175c-transfer) remains archived. We checked the first export against the backup, rechecked all 130 files on the stand, the original receipt, both executables, the registration and the isolated CPUs. The recovered receipt has the same SHA-256 as the pre-export probe. The missing SSH exit and stdout remain unknown. E/C1-2 was never reissued.

The controller verified the original transfer manifest before disposing of that attempt’s temporary data. We read the [disposal receipt](od7-local-175d/tables/recovery.json) back from the stand and checked its identity, scope and digest. Independent replay and [history validation](../../../../scripts/imap/od7-h4-prime/clean/stand_s2/campaign_s2.py) confirmed 27 closed entries and authorized exactly slot 23. CPU placement, the host queue discipline, available space, registration and binaries matched the preconditions on the second check. Only `comparison-b-c1-2` was run, in BAABABBA order. Its eight blocks completed 8,192 warmup and 131,072 measured GETs. The verified TAR has SHA-256 `510a153770b70d32a5049a5ad9dad3ce65c5fd58dcf6a03a1ae7e3ac99b71ef2`.

The [server timestamps](od7-local-175d/tables/c1-gaps.csv) give a gap of **2,502.212561 s** from the end of E2 to the start of B2, versus 36.635827 s from B1 to E1. Start-to-start intervals were 2,616.608169 s and 152.287295 s respectively. The 600 s execution and 30 s drain limits apply within a position. The protocol set no inter-position cutoff. Process order and elapsed time changed together, so this single reverse pass cannot identify their separate contributions. We retain both estimates and do not pool the percentiles.

<a id="od7-stand-175d-effects"></a>
#### 175d.2 C1 p99 and rare pauses

Each row compares equal repeat labels on separate process groups. Each label has 65,536 GETs per policy. Effects use E minus B even when E ran first. B disables QUICKACK and E enables the approved Value and WINDOW_UPDATE policy. [All six ranks per label](od7-local-175d/tables/effects.csv) · [Between-pass changes](od7-local-175d/tables/drift.csv) · [Underlying arms](od7-local-175d/tables/arms.csv).

| Process order | Repeat | Scheduled B / E p99, µs | E − B, µs | Change | SDK B / E p99, µs | E − B, µs | SDK ≥40 ms, B / E |
|---|---|---:|---:|---:|---:|---:|---:|
| B1 → E1 | A | 883.098 / 869.418 | −13.680 | −1.549% | 866.839 / 853.068 | −13.771 | 25 / 0 |
| B1 → E1 | B | 878.708 / 866.828 | −11.880 | −1.352% | 862.638 / 849.788 | −12.850 | 17 / 0 |
| E2 → B2 | A | 876.506 / 878.257 | +1.751 | +0.200% | 859.106 / 861.888 | +2.782 | 17 / 0 |
| E2 → B2 | B | 876.806 / 883.758 | +6.952 | +0.793% | 860.796 / 866.358 | +5.562 | 25 / 0 |

All 12 direct contrasts were negative. Eight reverse contrasts were positive across all owners and follower 0. The four follower 1 contrasts remained negative. Scheduled p99 changed between passes by −6.592 and −1.902 µs for B and +8.839 and +16.930 µs for E. Consequently the paired effect moved by +15.431 and +18.832 µs. **A repeatable all-owner p99 improvement in C1 is unproven.** The ±5% A/A rule tests repeatability within a policy. It supplies no threshold for the B/E effect.

Each order had 42 of 131,072 SDK calls at or above 40 ms under B and zero at or above 25 ms under E. Across the two orders the counts were 84 and zero at 262,144 GETs per policy. Per-arm p99.99 ranged from 40.963 to 41.153 ms for B and 1.894 to 3.036 ms for E. A/A measurements remain outside this comparison.

**Post hoc ID check.** All four groups used the same GET plan. Every one of the [42 distinct block, ID and owner combinations](od7-local-175d/tables/c1-pause-ids.csv) recurred in B2. Slots 0, 1 and 2 contributed 10, 13 and 19 positions. E responses at those same positions took 0.392–0.809 ms. Thus the 84 observations cover only 42 distinct workload positions. The clean fixture has no packet trace to diagnose a specific HTTP/2 event or ACK for any of them.

#### 175d.3 CPU, elapsed time and drain

| Metric, E relative to B | Direct A / B | Reverse A / B |
|---|---:|---:|
| Generator CPU per GET | +7.511% / +7.957% | +6.794% / +7.006% |
| Three members together per GET | −1.078% / −0.508% | +0.513% / −0.509% |
| All four processes per GET | −0.075% / +0.474% | +1.257% / +0.374% |
| Completed GETs per second | +2.114% / +1.240% | +0.843% / +1.710% |

[Order and cost calculations](od7-local-175d/tables/c1-orders.csv) · [Individual processes](od7-local-175d/tables/paired-costs.csv) · [Blocks](od7-local-175d/tables/blocks.csv) · [Whole positions](od7-local-175d/tables/positions.csv).

Generator CPU increased by 4.88–5.65 µs/GET, or 32–37 ticks per arm at 100 Hz. Combined changes were −3, +19, +50 and +15 ticks. Only the +50 tick change exceeds the conservative 32-tick allowance for a single combined arm. The two arms in a difference each incur rounding. The generator increase is consistent across the four contrasts. The total CPU cost remains less certain.

Whole positions took 115.651 / 113.512 s for B1 / E1 and 114.396 / 115.591 s for E2 / B2. Peak block drains were 1.137 / 0.812 ms and 0.895 / 0.807 ms in those orders. Measured windows including drain were shorter for E by 1.494 s and 1.140 s. The SDK time difference at the 42 matched positions alone was 1.693 s and 1.690 s. Savings there exceeded the net savings across the measured windows. Other work offset part of that gain. These totals describe single-flight throughput. They do not measure saturation or C4.

<a id="od7-stand-175d-decision"></a>
#### 175d.4 Acceptance and remaining questions

The [final register](od7-local-175d/tables/roster.csv) and [offline decision](od7-local-175d/tables/decision.json) agree. All 28 positions closed, with four calibrations, 16 A/A pairs and eight fresh comparison positions. All 96 A/A checks remain inside ±5%. The independent raw reader matched all 48 B/E differences. There were 2,768,896 measured GETs and 200,944 warmups. At all [736 sampled boundaries](od7-local-175d/tables/s2.csv) the leader was slot 2 in term 1 with 271/271 assignments. All 22 warning markers were visible by the admission snapshot. No new marker appeared later. Sampled boundaries cannot prove uninterrupted quorum.

**Accept the diagnostic data.** Linux scheduled p99 fell by 77.24–77.52% in both orders. Keep the C1 rare-pause result, the mixed p99 result and the generator CPU increase separate. Preserve the interruption in any comparison. The [next plan](od7-h3-fixture-and-h2-process-plan.md#od7-175d-next) and [hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-175d) prepare the offline Linux tail analysis in §176. The [pipeline](od7-pipeline-status.md#od7-status-175d) has no outstanding launch in this registration. C4, R9, I5, absolute budget and qualification remain separate. No product, contract or threshold changes, commit or push.

<a id="od7-176"></a>
### 176. Residual Linux tail with QUICKACK and the 321 GETs with no earlier call still active at the same owner

18 December 2026. **Two patterns stand out under E.** Consecutive requests to a follower arrive faster than replies return. Separately, slow starts with no outstanding GET to that owner concentrate in short windows 750 ms apart. Both recur in A/A and in both orders of the fresh comparison. The first is a client-visible rate imbalance. The second makes periodic health work a candidate for direct measurement. These exports contain no event that identifies an individual health check or times a Raft queue.

[Task](od7-h3-fixture-and-h2-process-plan.md#od7-175d-next) · [Archived run](#od7-stand-175c-effects) · [Final registration](#od7-stand-175d-decision) · [Offline viewer](od7-local-176/tables/overview.html) · [Replay and evidence index](od7-local-176/README.md) · [Independent checks](od7-local-176/REVIEW.md)

#### 176.1. Population, clocks and the meaning of overlap

The [reconstruction](od7-local-176/PROTOCOL.md) covers all twelve S2 Linux exports, eight A/A and four comparison attempts. There are 96 blocks of 12,288 measured owner GETs each (1,179,648 in total) plus 98,304 warm-up operations kept separate. The plan is identical across blocks. Seed 75007, 271 partitions, 178 quotas of 45 and 93 of 46, F0/F1/L2 counts 4,125/4,081/4,082, leader 2 in term 1, 128 B values, 573,004 or 573,005 ns between scheduled starts. B and E use the same transport with QUICKACK disabled and enabled on Value and WINDOW_UPDATE respectively. The internal A/B labels within each attempt repeat **one** policy. The two comparison orders are B then E and E then B, with block orders ABBABAAB and BAABABBA.

For each arm and clock we took rank 48,661 of 49,152 across all owners, then counted values **strictly above** that arm's p99. All 48 cuts and 1,152 prior groupings reproduced. There are 491 tails per arm. The [ID join](od7-local-176/agreement.json) matched all 11,784 SDK tails to an independent reader. The [fresh E subset](od7-local-176/tables/tail-ids.csv) contains the union of both clocks, 1,995 GETs. The former publication gave an aggregate of 321. The two new readers agree on their exact IDs from the raw files.

At SDK start, an earlier GET is active if its start is strictly earlier and its reply is strictly later. Actual start order followed the plan without tied starts. The only exact reply/start tie across blocks was outside the tail in A/A. Inclusive boundaries leave the tail classifications unchanged. The last warm-up SDK reply preceded measurement by at least 24.513 ms even with clock bridge uncertainty. Streaks reset at block boundaries. None of the 321 is the first call to its owner in a block. See [boundaries](od7-local-176/tables/boundaries.csv), [counts](od7-local-176/tables/time-bounds.csv) and [arm detail](od7-local-176/tables/arms.csv).

| Fresh E at SDK start | GETs | SDK tails | Risk | Schedule tails | Both clocks |
|---|---:|---:|---:|---:|---:|
| Same owner active, possibly others | 45,392 | 1,643 | 3.620% | 1,646 | 1,617 |
| Only other owners active | 87,393 | 195 | 0.223% | 192 | 191 |
| No active GET | 63,823 | 126 | 0.197% | 126 | 125 |
| Total | 196,608 | 1,964 | 0.999% | 1,964 | 1,933 |

The [321 cases](od7-local-176/tables/residual-321.csv) come from 151,216 starts. F0/F1/L2 contribute 131/156/34. All 287 follower cases start a new streak. Of the 126 quiet starts, 118 are first-in-streak follower reads and eight are leader reads in positions two or three. Pre-SDK delay ranges from 20.377 to 107.873 µs with a median of 67.176 µs. SDK duration ranges from 1.253666 to 2.960844 ms with a median of 1.548631 ms. Both clocks flag 316 of the 321. The scheduled clock flags 318 such GETs, including those 316. Moving the start clock cannot account for this population.

**Zero of 321 remained isolated throughout the SDK interval.** Later GETs started before the reply to the same owner in 181 cases and to other owners in 286, with 146 in both sets. Thus 140 had no same-owner overlap even across the full interval. All had some overlap. Of 20,760 fully isolated intervals in fresh E, 20,759 belonged to the leader. A slow reply itself creates room for a later start at this pace. Selecting for full isolation would remove nearly all follower reads and a later GET cannot be assigned as the cause from that selection. Separate [A/A E](od7-local-176/tables/states.csv) counts were 3,330 / 357 / 241 tails in the same three starting states, again zero fully isolated tails. [Full interval counts](od7-local-176/tables/isolation.csv)

<a id="od7-176-streak"></a>
#### 176.2. The response cadence along a follower streak

| Position within one follower streak | Fresh E GETs | SDK tails | Median SDK, µs | Median spacing of starts / replies, µs |
|---|---:|---:|---:|---:|
| 1 | 87,072 | 388 | 769.481 | — |
| 2 | 25,376 | 224 | 886.860 | 573.113 / 661.742 |
| 3 | 11,600 | 193 | 986.649 | 573.393 / 657.362 |
| 4 | 4,352 | 231 | 1,091.238 | 572.903 / 658.273 |
| 5 or later | 2,896 | 888 | 1,206.526 | 572.814 / 654.253 |

All 44,224 adjacent calls to one follower started before the preceding reply. Replies stayed ordered. In 44,146 pairs the reply gap exceeded the start gap. The median paired increase by position was 81.119–88.808 µs. Leader reply gaps had medians at or below 572.503 µs. At position five or later the median time until the last outstanding same-owner reply was 545.664 µs. That span can include concurrent work. Counting only the remainder leaves 110 of the 1,643 above their original threshold, an accounting check with no estimate of removable server time. [Cadence](od7-local-176/tables/cadence.csv) · [Medians](od7-local-176/tables/steps.csv) · [Timing by window](od7-local-176/tables/latencies.csv) · [Depth](od7-local-176/tables/depth.csv)

Positions five and later contribute 45.2% of SDK tails from 1.47% of GETs. Risk reaches 888/2,896 (30.66%), split 723/2,176 on F0 and 165/720 on F1. Both orders reproduce it (454/1,448 and 434/1,448), as does separate E A/A (1,912/5,792). The scheduled count is 892/2,896. Under B the SDK cut is different and no fifth-or-later call crosses it. Tail rank alone cannot compare absolute service time between policies. The fixed plan couples sequence, keys and time. A change to the order needs a controlled comparison. [Streaks](od7-local-176/tables/streaks.csv) · [Orders](od7-local-176/tables/runs.csv)

Each owner has a separate connection. The [HC/2 stream loop](../../../../crates/hydracache-server/src/hc2.rs#L615) awaits dispatch before queuing the reply and moving on. This gives a plausible way for the gap to accumulate. The client cannot separate stream service, forwarding, ReadIndex, task scheduling and delivery. Earlier [marked observations](od7-local-173/marked.csv) cover a separate population.

<a id="od7-176-period"></a>
#### 176.3. Short windows recur every 750 ms

This is a [retrospective test](od7-local-176/PERIODS.md). The period and screening rule were chosen after looking at the data. For each E process group we kept monotonic time across gaps, learned up to three circular centers from seven blocks using SDK durations ≥1.2 ms with no prior call outstanding to the same owner, and classified the omitted block by **scheduled time** within ±2 ms. Each block was omitted once. Centers have no assigned server identity.

Of 321 SDK tails **288 (89.7%)** fall in windows covering just 2,144/151,216 starts (1.42%). Risk is 288/2,144 (13.43%) inside and 33/149,072 (0.0221%) outside. This includes 110/126 quiet starts and 178/195 with only other owners active. By order the counts are 139/158 and 149/163. The two orders share zero exact block/ID pairs among the 321. The [33 outside](od7-local-176/tables/outside-33.csv) comprise 13/19/1 on F0/F1/L2 and 16 quiet plus 17 other-only starts. Their cause remains open. [By order](od7-local-176/tables/by-order.csv) · [By owner](od7-local-176/tables/phase-roles.csv) · [Centers](od7-local-176/tables/centers.csv)

- [Sensitivity](od7-local-176/tables/periods.csv). Changing the radius to ±1 or ±4 ms gives 279 or 289 hits. Using SDK start gives 288. The scheduled tail gives 286/318. Shifting the centers by 250/375/500 ms gives 7/0/2. Fitting on warm-ups alone gives 245/321. E A/A, fitted separately, gives 548/598 in 4,094/302,520 starts.
- Training on blocks 0–1 only and evaluating blocks 2–7 captures 216 of 241 tails in 1,640/113,417 starts, also 229/262 at the fixed 1.2 ms threshold. The 749 and 751 ms controls capture 8 and 16 in 1,826 and 1,797 starts. Shorter divisors capture more tails over much larger exposures (50 ms, 226 in 27,091 starts and 250 ms, 223 in 5,307).
- [Within-block pairs](od7-local-176/tables/lag.csv) need no phase fit, bridge or p99. Neither start has an outstanding earlier call to its own owner and the first SDK interval is ≥1.2 ms. The second also meets that duration in 269/1,514 pairs spaced 750 ±2 ms apart, versus 14/1,731 at 745 ms and 13/1,676 at 755 ms. At 1,500 and 2,250 ms the counts are 215/1,368 and 194/1,231. E A/A gives 481/2,954 at 750 ms. Pairs can share requests. Neither these controls nor warm-ups create a prospective sample.

The [health sampler](../../../../crates/hydracache-server/src/grid_host.rs#L2914) runs every 750 ms with missed ticks skipped. See lines 2920–2953 in the measured source archive. In the caught-up branch it can enter [operational health](../../../../crates/hydracache-server/src/imap_value_plane.rs#L1077), request ReadIndex, probe peers and [scan partitions and local journal state](../../../../crates/hydracache-server/src/imap_value_plane.rs#L322). [Owner GET](../../../../crates/hydracache-server/src/imap_owner_read.rs#L225) also needs a proof. Contention on the shared runtime or leader ReadIndex path could affect several owners. External readiness checks were outside measurement, the internal timer remained enabled. The clean files have no actual health event times. Other periodic work at divisors of 750 ms, task wakeups and the transport remain alternatives. No change to readiness or proof semantics follows.

<a id="od7-176-decision"></a>
#### 176.4. Accounting and next decision

The [disjoint split](od7-local-176/tables/partition.csv) counts a window first. It assigns each GET once. Of the 888 fifth-or-later tails, 21 also fall in a window.

| Fresh E group | GETs | SDK tails | Schedule tails |
|---|---:|---:|---:|
| Inside the windows, every start state | 3,022 | 670 | 669 |
| Outside, fifth or later on a follower | 2,864 | 867 | 871 |
| Outside, same owner active, all remaining positions | 41,650 | 394 | 392 |
| Outside, no prior active call to this owner | 149,072 | 33 | 32 |
| Total | 196,608 | 1,964 | 1,964 |

The 670 comprise 288 without and 382 with an active call to that owner. This descriptive split cannot be subtracted from p99. A sizable 394 tails remain outside the windows with a prior same-owner call even after removing long streaks.

**Decision.** Close the archive task. Test sequence sensitivity first with the [offline permutation](od7-local-176/tables/order.json). Moving 317 of 12,288 positions by one or two slots removes all 181 fifth-or-later follower positions per block while retaining every operation, round, quota and per-owner order. Other adjacencies change too. There is no measured effect for that proposal. Keep the original as control. Separately admit an observer through OFF/OFF and OFF/ON before attributing delays to a health cycle, RPC or Raft. See [§6.1.3ц](od7-h3-fixture-and-h2-process-plan.md#od7-176-next), [hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-176) and [pipeline](od7-pipeline-status.md#od7-status-176).

No new load, stand access, product or contract edits, qualification, commit or push. The original registration stays closed. C4, R9, I5 and the absolute budget still require their own evidence.

<a id="od7-176a"></a>
### 176a. Local execution of the original and capped Linux GET schedules

18 December 2026. **Functional checks accepted.** The new fixture ran both orders on separate local S2 triples at the original rate and at a quarter of that rate. All 53,248 final GETs matched their intended keys, owners and values, including warm-ups. The proposed order eliminates all 181 fifth-or-later follower positions in the plan. **One such position reappeared in actual SDK start order at full rate.** A separate comparison is still needed to estimate the p99 effect.

[Task](od7-h3-fixture-and-h2-process-plan.md#od7-176-next) · [Results and replay](od7-local-176a/README.md) · [Interactive view](od7-local-176a/tables/overview.html) · [Checks and limitations](od7-local-176a/REVIEW.md) · [Comparison protocol](od7-local-176a/PROTOCOL.md)

#### 176a.1. What the fixture actually changes

The [installer](../../../../scripts/imap/od7-h4-prime/clean/order176a/install.py) pins the S2 source archive, a primary E/Linux comparison export and the [§176 permutation](od7-local-176/tables/order.csv). The isolated build retains 1,035 of 1,040 original files byte for byte. Five existing test files change in the copy and four test files are added. The three local builds used the same server binary digest. The working product tree and historical registrations remain intact.

The [Rust fixture](../../../../scripts/imap/od7-h4-prime/clean/order176a/order.rs) builds the original CellPlan and moves the whole GET to the new ordinal. The ordinal determines the Linux timer deadline and runtime ID. The original ID remains available in both directions. Each block retains all 271 keys, 178 quotas of 45 and 93 of 46, F0/F1/L2 counts 4,125/4,081/4,082, all 46 use rounds and each owner's planned key order. The independent reader reconstructed the keys and partitions with FNV-1a. The time check rounds the binary quotient once. Slot 2500 is due at 1,432,512,259 ns.

Warm-up uses its own original 1,024 GETs. Taking the cap4 prefix would change 28 warm-up positions. In the full measurement 317 IDs move. Among 181 former fifth-or-later positions, 91 move from fifth to first in the streak, 45 from fifth to fourth and 45 from sixth to second. Forty-five keep the same ordinal. The [disjoint cohorts](od7-local-176a/tables/cohorts.csv) also identify 181 other moved GETs, 272 with a changed adjacent ID, 90 more with a changed streak position and 11,564 remaining references. The 724 affected positions are a bookkeeping definition. A queue can influence later GETs outside these groups.

The second build used a different calibration block prefix and its comparison schedule hashes could not be reused for A/A. Negative checks against the respective phases caught both discrepancies. Final build `rust03` preserves block names and exports stage-specific contracts. Independent verification matched 16 calibration, 48 A/A and 48 comparison contracts, 112 in total. These are checks on plan construction. No new calibration or A/A result is claimed.

<a id="od7-176a-stop"></a>
#### 176a.2. The first local run stopped at the in-flight limit

Keep `rust02/loopback01` separate. It ran original then cap4 on one process group. The first measurement completed 12,288 GETs. In the second the controller refused ordinal 5969 before admission at 3.420394100 s. All 5,969 admitted GETs completed successfully. At refusal 4,945 were reaped, and exactly 1,024 had started the SDK and were awaiting replies, split 523/497/4 on F0/F1/L2. The [half-second samples](od7-local-176a/tables/queue.csv) show 195, 336, 456, 568, 774 and 936 active SDK calls before the stop. At 0.5 s the count from admission was 201, including six calls still waiting to enter the SDK. Reap lag cannot account for this limit hit. The cleanly issued prefix had four actual fifth-or-later starts.

The two identical warm-ups already differed in peak active work, 77 versus 466. The divergence therefore predates the first cap4 measurement request. This attempt cannot isolate an order effect. The early assertion also left no final S2 or QUICKACK summary for that process group. The failed run, its partial phase and the older contract checks remain available. No in-flight limit or timing tolerance changed.

<a id="od7-176a-execution"></a>
#### 176a.3. Independent local runs and actual order

After the stop, the [local control plan](od7-local-176a/local-controls.json) separated the process groups, prescribed the four cases in advance and added an explicit quarter-rate functional check. Each run used three fresh local processes, S2 startup, leader slot 2 in term 1, one connection per owner, policy E, preload of 271 keys, a common 1,024-request warm-up and one 12,288-request measured block. Five full primary/backup checks per triple matched the archived map. The [receipts](od7-local-176a/tables/receipts.csv) show 53,248 successful Value QUICKACK calls. Key digests were recorded in the request path. The local timer was unpinned and the stand network profile was absent.

| Run | Variant | Rate | Warm-up / measured peak active | Adjacent SDK start decreases | IDs at a different start rank | Planned / actual fifth-or-later follower starts |
|---|---|---:|---:|---:|---:|---:|
| 02 | original | 100% | 12 / 395 | 94 | 223 | 181 / 182 |
| 03 | cap4 | 100% | 60 / 62 | 19 | 45 | 0 / 1 |
| 04 | cap4 | 25% | 2 / 3 | 0 | 0 | 0 / 0 |
| 05 | original | 25% | 2 / 3 | 0 | 0 | 181 / 181 |

Order columns describe measured blocks. There were no adjacent decreases in release or admission time and no tied SDK starts. In ordinal order, the full-rate within-owner SDK start decreases were 19/15/16 for original and 1/3/0 for cap4. In the [cap4 example](od7-local-176a/tables/sdk-window.csv), ordinal 5824 entered the SDK 4.979075 ms after its scheduled time. The resulting consecutive starts to F1 were 5824, 5833, 5834, 5835 and 5836. This distinguishes scheduled order from dispatch after a worker wakes. The server arrival order is unknown. [All phases](od7-local-176a/tables/phases.csv) · [Changed ranks](od7-local-176a/tables/reordered.csv)

<a id="od7-176a-decision"></a>
#### 176a.4. Acceptance and next step

Accept the local fixture and the [non-executable design](od7-local-176a/tables/design.json). The differing peaks above do not establish an improvement. The first attempt failed, the final cases have one measured block each and the local key check changes the measured path. A strict four-call bound in actual SDK start order is unproven at full rate.

Next, [§6.1.3ч](od7-h3-fixture-and-h2-process-plan.md#od7-176a-next) integrates the two plans with the clean diagnostic runner and validates the receipts without per-GET key tracing. Before an authorized comparison, preserve separate calibration, A/A and comparison identities. The [matrix](od7-local-176a/tables/matrix.csv) provides two short calibrations, four fresh A/A pairs per order (48 checks at ±5%) and four new positions for the two traversal directions. Track actual SDK ordering alongside the assigned order. Evaluate the 750 ms hypothesis separately. [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-176a) · [Pipeline](od7-pipeline-status.md#od7-status-176a)

No stand access, qualification, product or budget changes, commit or push. C4, R9 and I5 remain separate.

<a id="od7-176b"></a>
### 176b. Clean GET order, local receipts and SDK start order

**18 December 2026. Accept the test integration and the independent replay. Both local series are incomplete.** The two input orders reached the same uninstrumented measurement function. All 14 planned positions passed contract checks. For live checks we ran only block 0 of each position on a fresh three-process loopback fixture, twice. Ten blocks completed across the two series. Eighteen stopped at the in-flight limit. No performance comparison, A/A verdict or change in the release budget follows from these runs.

[Attempt overview](od7-local-176b/tables/overview.html) · [Data and reproduction](od7-local-176b/README.md) · [Review](od7-local-176b/REVIEW.md) · [Verification](od7-local-176b/verification.json)

<a id="od7-176b-path"></a>
#### 176b.1. From the matrix to the clean phase

The [installer](../../../../scripts/imap/od7-h4-prime/clean/order176b/install.py) checks the source snapshot, the input archive, the permutation and the matrix before creating a new copy. Of 1,040 original files, 1,037 were byte-identical. All three modified files and six additions are in the test tree. The optimized server executable matched the control SHA-256. The test executable changed. The builder and the final installer, which requires the loopback module, produced the same 1,047 files including the manifest.

The [selector](../../../../scripts/imap/od7-h4-prime/clean/order176b/order.rs) binds a position to its full identity, stage, traversal, variant and block order. The selected measurement plan preserves each GET's key, partition, round and owner, with a new ordinal and absolute deadline. Both maps are exported. The warmup always takes the original 271 or 1,024 GETs. Using the first 1,024 cap4 GETs instead would change 28 assignments. The owner checks, separate Run objects, timer inputs and phase receipts use the matching plan. A partial warmup or a failed pre-issue check cannot authorize measurement. The latter branch was compiled and reviewed, with its runtime fault test still outstanding.

BlockExecutor::phase matched the original 11,895 bytes, SHA-256 `ca135428f4e32a6a44af1301c7569e9e67133fa55396fc9ec9333ca7477b898c`. The timer, planned GET and measurement files matched too. The wider execute region changed from 15,718 to 16,966 bytes for selection and receipts. Its old digest is inapplicable. There is no per-GET key hashing in this path. Key evidence comes from the full plan and ordered key digests. The live checks verify route, observed value, clocks, IDs and completion for each admitted GET.

The independent reader reconstructed seven historical inputs with 644,156 GETs. Both Rust exports matched. The [104 planned blocks](od7-local-176b/tables/contracts.csv) have 208 phase contracts, split 16/128/64 across calibration, A/A and comparison. They cover all 112 reference records and 108 distinct schedule hashes. Four calibration warmups share schedules across variants. Five different plan digests cover both lengths for each variant and both warmups because one digest is reused. All four forward and inverse mappings and the warmup deadlines matched. Native local references passed in 14/14 positions. Seven bad configurations and five reference substitutions were rejected. All six integer A/A conditions accepted both ±5% boundaries and rejected another nanosecond outward, with the other five metrics held equal. [24 controls](od7-local-176b/tables/gates.csv)

<a id="od7-176b-local"></a>
#### 176b.2. Two local series and the stop path

The [loopback test](../../../../scripts/imap/od7-h4-prime/clean/order176b/local.rs) runs the actual phase via the shared Measure::from_plan path. Each attempt starts S2 in the order 2, 0, 1. Policy E, Linux absolute pacing at 1,745.185762579507 GET/s, the 1,024 limit, 128-byte values, one connection per owner and sensors OFF applied throughout. The local clock thread used CPU 4. The planned dispatch fields describe the target environment. Loopback used no network shaping or verified reactor grid. We did not invoke the full stand execute path.

| Local series | Short blocks complete | Long blocks complete | Warmup GETs | Measured GETs with replies | First refused ID range | Reaped after refusal by F0 / F1 / L2 |
|---|---:|---:|---:|---:|---:|---:|
| First, overlapping an earlier dry export | 2/2 | 0/12 | 12,830 | 53,642 | 1,936–7,154 | 6,244 / 5,793 / 251 |
| Separate control after export closed | 2/2 | 6/12 | 12,830 | 120,429 | 3,571–10,832 | 3,261 / 2,856 / 27 |

[All 28 positions](od7-local-176b/tables/positions.csv) · [Phases and drain](od7-local-176b/tables/phases.csv). The first series overlapped fine-grained output from a previous dry build. One whole control series followed its close, with identical binaries, lengths, rate, limit and order. The control retained every earlier result. Six further stops rule out the export as a necessary condition. Time, resource contention and workload were uncontrolled across the two periods. There is no causal estimate for the export.

All 28 warmups completed. All 140 owner boundaries matched leader 2, term 1, the reference placement and all 271 primary/backup pairs. S2 startup and final proofs matched. All 199,731 admitted calls returned the expected value and were reaped once. Value QUICKACK deltas matched actual completions by slot. Every partial phase retained its failed planned-volume receipt and nonzero process outcome. Each refused row had a release, no permit and no SDK call. All 18 stops retained exactly 1,024 controller completions after refusal. Of those already admitted, 14 and 11 calls respectively first entered the SDK after window close. The outstanding count therefore cannot be read as a count of active SDK calls. Successful phases separately retained 3,868 and 4,776 completions after their normal window ends.

<a id="od7-176b-sdk"></a>
#### 176b.3. Assignment and actual execution

Across 56 new phases the release and permit sequences were strictly ordered. SDK starts had no ties. The two series had 1,781 and 2,060 adjacent decreases by ID, 3,530 and 3,725 strictly inverted pairs, and 4,535 and 5,042 displaced ranks. Of the 7,255 inverted pairs, 7,037 (97.0%) were already reversed at worker start. The other 218 reversed between worker start and SDK entry. These timestamps locate reordering on the generator side. They cannot establish server arrival order or a cause for the backlog. [Per-owner clocks](od7-local-176b/tables/clocks.csv) · [Worker comparison](od7-local-176b/tables/workers.csv)

The [§176a control](#od7-176a-execution) reproduced zero planned versus one actual fifth-or-later follower call. In the three complete long cap4 measurements here the F0/F1 counts were 5/3, 2/3 and 1/1 against 0/0 planned. For example, [ordinals 2856 and 2857](od7-local-176b/tables/sdk-window.csv) were admitted 19,991 ns apart. The worker for 2857 ran 5,310 ns earlier and entered the SDK 5,796 ns earlier. This gave F1 consecutive starts 2852, 2853, 2854, 2855, 2857. The cap applies to assigned follower runs. It cannot guarantee the same cap at SDK entry. For partial phases, compare only admitted IDs with their assigned order, retain the refusal separately and report the full planned count alongside the prefix.

Review corrected the choice of the earliest example across owners in nine outputs, including one historical phase. All counts and per-owner examples were unchanged. The final replay matched the independent checks for all 56 new phases. [Next local checks](od7-h3-fixture-and-h2-process-plan.md#od7-176b-next) cover controller compatibility, complete receipts and the failure between warmup and measurement before any new registration. [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-176b) · [Pipeline](od7-pipeline-status.md#od7-status-176b)

No stand access, qualification, product edits, commit or push. The closed series remains closed. The separate health-poll hypothesis, C4, R9 and I5 remain open.

<a id="od7-176c"></a>
### 176c. Local controller, registration and the handoff from warmup to measurement

**Accepted for local control flow and evidence checking on 18 December 2026.** The native registrar and admission check accepted all fourteen positions. The shared Rust block loop completed 104 scripted blocks. A refusal after a successful warmup prevented measurement and stopped the run. No new GET workload was issued. These results establish neither a new A/A result nor a latency effect. [Overview](od7-local-176c/tables/overview.html) · [Reproduction](od7-local-176c/README.md) · [Review and limits](od7-local-176c/REVIEW.md) · [Checksums](od7-local-176c/SHA256SUMS)

#### 176c.1. Which evidence belongs to which build

| Input | Check | Result |
|---|---|---|
| Original §175c/d E/Linux executables | Regenerate references from the original inputs and compare bytes | Seven exact matches, 104 phase contracts |
| §176b executables | Repeat registration with and without a selected position | Fourteen exact matches and the unselected control |
| Local §176c executables | Register and invoke native admission separately. Check identity, order, CPU specification, build and admission receipt | 14/14 selected. Seven unselected configurations passed again. Seven invalid configurations and eight incompatible admission inputs rejected |
| Independent archive reader | Rebuild eight TARs in isolation and replay the seven historical attempts | 892 files restored. Identical replay, 52 measured blocks, 593,920 measured and 50,236 warmup GETs |

The server digest matched the control built in this session. It differed from the archived §176b server digest. No cause is inferred from that difference. An actual previous reference was rejected separately from one with a zeroed harness digest. Other controls changed the server digest, CPU mask, selection, position or order. The [local registry](od7-local-176c/tables/registry.json) binds the source, overlay, both executables, placement specification, roster entry, stage, traversal, block order, two plan digests, ID maps and deadlines, native reference and admission receipt, and cycle manifest. The registry digest was unchanged after tightening tool inventory, control digest and legacy process checks.

The four dry export files matched §176b byte for byte, including 208 applications of the phase contracts. Only the test tree in an isolated copy changed. The 11,895-byte measured phase retained SHA-256 `ca135428f4e32a6a44af1301c7569e9e67133fa55396fc9ec9333ca7477b898c`. The enclosing region changed from 16,966 bytes (`9563126e2774da32fa56296fb317800ec94015e133bc39a94d6051dc1a595172`) to 5,383 bytes (`d7418469ed98759b88e41031a73726b63d466c16aa78ac1f7a68e4126f676202`). The run receipt, stage loop and verdict moved into three common includes. Their individual digests are part of the registry. Expanding them restored the entire 69,022-byte previous runner and its previous enclosing digest. The smaller region on its own does not identify the executed code.

#### 176c.2. Complete blocks and intentional stops

The [cycle](../../../../scripts/imap/od7-h4-prime/clean/order176c/cycle.rs) uses the common fragments and emits real local files. The phase outcomes, process and network observations, owner checks, readiness and cleanup were scripted. The native admission call ran separately. The in-cycle value is `reference_sha256=scripted-local-input`. Only the external registry joins the two paths. The selected-position launch guard remained closed. No process placement or real admission at the measurement boundary can be inferred from these local files.

| Scripted path | Positions | Blocks | Warmups | Measurements |
|---|---:|---:|---:|---:|
| Short calibration | 2 | 8 | 8 | 8 |
| A/A shapes | 8 | 64 | 64 | 64 |
| Both comparison directions | 4 | 32 | 32 | 32 |

The [eight controls](od7-local-176c/tables/controls.csv) produced one expected success and seven expected failures. For [comparison-1-cap4, zero-based block 2](od7-local-176c/tables/stop.json), events 28 and 29 record warmup completion and the refusal at `before-issue`. The block preserves the issue and a null measurement. Neither a measurement event nor its successor poll receipt exists for this block. Only two earlier measurements exist. No subsequent block started. After-block, final and cleanup records are present. The sealed verdict failed with three of eight blocks attempted.

A separate warmup failure with a populated `diagnostic_issue` retained its first cause alongside independent admission and cleanup errors. When this field is absent, a single block issue cannot establish precedence. Read all phase and boundary records. A failed measurement was retained. Three separate post-block, final and cleanup failures each vetoed a positive last block. The unselected path passed a full four-block control using the original measurement prefix for warmup. Its existing early return on the pre-measurement refusal in block 1 left two warmup events, one measurement and only the first block on disk.

#### 176c.3. Checks against observations

The [seven historical attempts](od7-local-176c/tables/historical.csv) supplied 49 S2 records, 21 observed member placements, 104 reactor and timer windows, 156 readiness boundaries and 184 owner checks. [All 14 semantic controls](od7-local-176c/tables/negative.csv) were rejected. These include accepting a planned isolated dispatch over observed loopback, as well as altered network delay, primary, backup, term, epoch, process identity, timer placement and absent or incorrect boundary records. The checks apply to archived observations only.

The [§176b replay](od7-local-176c/tables/prefix.csv) covers both sets of first blocks. The 56 phases exclude nine older §176a controls. Each refused ID was released without a permit. All admitted operations were reaped. The 18 stops at 1,024 account for 18,432 completions during drain.

| Historical phases | Full plan | Released | Admitted and reaped | SDK starts after close |
|---|---:|---:|---:|---:|
| First, 14 warmups | 12,830 | 12,830 | 12,830 | 24 |
| First, 2/14 complete measurements | 149,504 | 53,654 | 53,642 | 16 |
| Isolated, 14 warmups | 12,830 | 12,830 | 12,830 | 20 |
| Isolated, 8/14 complete measurements | 149,504 | 120,435 | 120,429 | 19 |
| Total | 324,668 | 199,749 | 199,731 | 79 |

Among the 79 late starts, 44 belonged to warmups, 10 to complete measurements and 25 to interrupted measurements. All were already admitted. Over the nine interrupted original measurements, follower positions fifth or later in a same-owner streak numbered 1,629 in the full plan, 682 in the admitted plan prefix and 665 at SDK start. For the nine interrupted cap4 measurements these counts were 0, 0 and 33. Across the five completed cap4 measurements there were 15 such SDK starts. Use the same admitted IDs on both sides of any order comparison.

#### 176c.4. Decision and next work

The historical controller rejected a re-sealed replacement of its 24 B/E slots by the 14 new positions. The old reader rejected both short calibrations on run identity. With the full scripted files and measurement plan it reached a missing owner observation in the other twelve cases. This schema error demonstrates a compatibility gap. It does not validate rejection of a real malformed receipt. The [next local step](od7-h3-fixture-and-h2-process-plan.md#od7-176c-next) is an offline check of the actual configuration handoff, the native reference digest and a reader for both phase plans and block sizes. Keep historical and synthetic inputs out of the new series. [Protocol](od7-local-176c/PROTOCOL.md) · [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-176c) · [Pipeline](od7-pipeline-status.md#od7-status-176c)

The first four parts of `controller-section-176c-20261218` restored 2,977 files into an empty directory. Reinstallation, the controller, SDK replay, independent cycle and source checks and the historical reader reproduced the pinned results. [Verification](od7-local-176c/verification.json) records the inputs and digests. The fifth part retains the publication, checks and unsuccessful attempts. See the pipeline for transfer status. No stand access, qualification, product edits, commit or push. The closed series, ±5% A/A rule, 500 ms read cap, ADR-0024, space threshold and latency budget remain unchanged.

<a id="od7-176d"></a>
### 176d. Native reference handoff and independent reading of both block formats

**Accepted for the local scope of §6.1.3щ on 18 December 2026.** The same native registration was traced from the input bytes through admission and the shared Rust loop to the final verdict. The independent reader accepted both block sizes. The local cycle used modeled observations and phase outcomes. No new GETs, A/A measurements or latency results were produced. All 14 external positions remain unissued. [Overview](od7-local-176d/tables/overview.html) · [Reproduction](od7-local-176d/README.md) · [Review](od7-local-176d/REVIEW.md) · [Verification](od7-local-176d/verification.json)

#### 176d.1. Admission and identity

In §176c the join was external and the in-cycle reference was a placeholder. The [local controller](../../../../scripts/imap/od7-h4-prime/clean/order176d/matrix.py) now derives a separate ordered roster from the pinned 14 entries. It keeps local progress distinct from issuance, rejects a skipped, repeated or foreign entry and stops on a failed position. The [driver](../../../../scripts/imap/od7-h4-prime/clean/order176d/handoff.py) ran the registrar in a separate process for each case. The registry was sealed before execution with SHA-256 `d485f45655e04278c83e1323b5f2c787d99952b604d00a857a8e096b349b2825`. Each cycle received the same configuration path and bytes as its registration, the expected reference digest, and its own output directory.

The [installer](../../../../scripts/imap/od7-h4-prime/clean/order176d/install.py) extracted the original admission statements into a common helper shared with the test runner. The [local entry](../../../../scripts/imap/od7-h4-prime/clean/order176d/native_cycle.rs) uses the resulting native stamp for the cycle and verdict. The model also attaches it to individual blocks before they are written. The ordinary selected-position launch guard is still closed. The server matched the local control binary. Four original test files changed in the isolated copy. The measured phase and the previously bounded 5,383-byte region remained byte-identical to §176c. Admission before that region and three included receipt fragments changed. Their hashes are covered separately by the overlay digest `97a623d2cbbf8b25b3e332430f8141a0f0db451929c745594f1ed58e5e224868`.

Two identities matter. A control reusing the same position and build regenerated the same reference bytes as its positive counterpart, although its configuration used different output paths. Across 20 cases there were 14 distinct reference hashes and 20 distinct configuration hashes. Checking just the reference would miss that distinction. Also, native admission checks the set of plan names and harness affinity. The [local extension](../../../../scripts/imap/od7-h4-prime/clean/order176d/owner_model.rs) checked all contract contents and the registered member and reactor masks before the first block. The test did not observe actual member placement.

#### 176d.2. Two formats and six intentional failures

| Local model | Cases | Blocks recorded | Warmup calls | Measurement calls | Matching reference stamps |
|---|---:|---:|---:|---:|---:|
| [Short and long positive paths](od7-local-176d/tables/matrix.csv) | 14 | 104 | 104 | 104 | 694 |
| [Intentional failures](od7-local-176d/tables/controls.csv) | 6 | 18 | 18 | 16 | 136 |
| Total | 20 | 122 | 122 | 120 | 830 |

The two short positions used four blocks each with 271 warmup and 1,024 measured IDs per block. The eight A/A shapes and four comparison shapes used eight blocks each with 1,024 and 12,288 IDs respectively. The 208 successful path contracts represent 100,472 warmup and 1,187,840 measurement IDs on paper. The [reader](../../../../scripts/imap/od7-h4-prime/clean/order176d/reader.py) checked phase role, original warmup, both ID maps, absolute deadlines, block order and owner boundaries. A 1,024-ID plan can occur in either phase. The position, block and role are essential to disambiguate it.

The [third block of comparison-1-cap4](od7-local-176d/tables/handoff-stop.csv) finished warmup at event 29. At event 30 a modeled observation changed the term from 1 to 2 with epoch 3 unchanged. Native owner validation refused admission. Measurement was null, its event and poll file were absent, and no later block ran. The subsequent observation at term 1, final check and cleanup did not reverse the failed verdict. A separate control retained the warmup issue alongside a term mismatch and cleanup failure. A failed measurement was recorded. Post-block, final and cleanup failures each vetoed a successful last block.

The 830 matches cover 406 owner boundaries, 242 polls, 122 blocks and 60 admission, run and verdict records. The checks tied them to raw reference bytes. All 1,542 model events were read. Actual local disk checks recorded 60 free-space observations, with a minimum of 740,653,875,200 bytes. The local evidence directories totaled 35,433,378 bytes. The fixture's synthetic 1 GiB value was excluded from the space decision. Equality and one byte below the required limits were tested for all 104 planned blocks. These data cannot size a live run.

#### 176d.3. Negative checks and historical compatibility

[All 55 input and reader controls](od7-local-176d/tables/refusals.csv) were rejected. Fifteen native cases stopped before the first block, including changed bytes with identical decoded JSON, a stale build, another position, single-mask changes and changes to either final-block contract under the original name. There were 27 model reader and 13 historical GET reader controls. Review found three gaps. The reader now checks the entire ordered control ledger, requires Boolean status values and verifies both final placement receipts. Removing either receipt still failed after recalculating the manifest and ledger.

The [§176b replay](od7-local-176d/tables/archived-prefix.csv) reconciled 56 actual phases from 28 first blocks, including every admitted ID, deadline, route, response, observed SDK order and drain. There were 199,731 admitted and reaped GETs, 18 stops at the unchanged 1,024 limit and 18,432 completions in those drains. Of 79 SDK starts after window closure, 25 were in incomplete phases. Separately, the seven historical E/Linux attempts reproduced the previous digest for 52 blocks and 644,156 GETs including warmup. Their S2, network, CPU, timer and ownership observations apply only to those attempts. Sixteen older tests passed and the previous scripted cycle reproduced its summary on the new binary.

The failed first build, corrected negative expectations and all original attempts are retained. The [four earlier local sets](od7-local-176d/tables/prior-archives.json) passed manifest checks. All 3,033 files of §176c were verified before editing. The first three parts of `handoff-section-176d-20261218` restored 6,177 files in an empty directory. Reinstallation and independent replay reproduced the recorded digests. The fourth part contains publication and audit evidence. The two latest sets remain local pending storage availability. [Publication checksums](od7-local-176d/SHA256SUMS)

#### 176d.4. Boundary and next decision

The real launch, member processes, network conditions and actual timing of the new matrix remain untested. The next proposed work is to connect a separate diagnostic adapter to the real evidence format, check technical and A/A stop decisions and keep the external entry closed until a separate owner decision. No historical or modeled result can fill a position. [Next step](od7-h3-fixture-and-h2-process-plan.md#od7-176d-next) · [Protocol](od7-local-176d/PROTOCOL.md) · [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-176d) · [Pipeline](od7-pipeline-status.md#od7-status-176d)

No stand access, qualification, product edits, commit or push. The latency budget, four-pair ±5% gate per order, 500 ms read cap, ADR-0024 and 64 MiB free-space threshold remain unchanged.

<a id="od7-176e"></a>
### 176e. S2 order adapter, receipt export and stop decisions

**Accepted for the local scope of §6.1.3э on 18 December 2026.** The adapter binds both GET orders to the S2 runner. The offline package has no owner authorization. It issued **0 of 14** positions and executed **0 new GETs**. The first complete, externally issued archive is still missing. No result here establishes a latency change for `cap4`.

#### 176e.1. What reached the native boundary

The [source freezer](../../../../scripts/imap/od7-h4-prime/clean/order176e/freeze.py) verified the 1,040-file S2 parent. The resulting build lock covers 1,056 files, including the two CSV inputs, owner reference, plan and generated Rust identity. The [installer](../../../../scripts/imap/od7-h4-prime/clean/order176e/install.py) changed four test files and added three relative to §176d. The measured phase function remained byte-identical. An offline release-profile build reproduced the control server binary. The harness changed. Sixteen inherited regressions passed, and the previous modeled cycle reproduced its summary byte for byte.

The [controller adapter](../../../../scripts/imap/od7-h4-prime/clean/order176e/s2_adapter.py) composed the calibration, A/A and crossover stages with 2, 8 and 4 rows and 88 pinned dependencies. Both the registrar and the [separate native entry](../../../../scripts/imap/od7-h4-prime/clean/order176e/adapter.rs) receive the selected position. The global registration covers the two plan digests and binding per row. The stage registration binds the controller and the actual reference. Runtime paths and namespace identifiers are assigned later. The issue binds the resulting configuration bytes alongside the reference, source, overlay, binaries and authority. The ordinary entry still refuses a selected row. The offline package rejects registration and dispatch before attempt execution or ownership handling.

[Fourteen native preflights](od7-local-176e/tables/positions.csv) reproduced 208 phase contracts, both ID maps, deadlines and the separate original warmup. The local CPU mask failed the operational placement check as intended. Six negative controls covered incorrect configuration and reference hashes, a sibling reference, different configuration paths, the ordinary entry and the missing issue. Neither a consumed marker nor a run record appeared.

#### 176e.2. What crossed the export boundary

| Evidence | Local result | Inference limit |
|---|---|---|
| [Seven historical E/Linux archives](od7-local-176e/tables/history.csv) | 878 files verified, all seven original export receipts reproduced byte for byte. Compressed archive hashes were checked separately | Previous S2 schema only |
| [Fourteen native preflights](od7-local-176e/tables/positions.csv) | Six native files per row. Five passed the export list, 70 in total. The local preflight document was excluded. All 14 failed the live issue check | No issued row |
| [Four modeled transfers](od7-local-176e/tables/transfer.csv) | 107 files across complete and partial cases for both orders. Both partial blocks had no measurement. The original-order example preserved separate warmup and pre-issue errors | Controlled failures only |
| [Independent reader](../../../../scripts/imap/od7-h4-prime/clean/order176e/reader.py) | 43 negative controls, 18 archived incomplete phases and five rank controls. The transport suite passed 11 checks and the inherited S2 suite passed five | No positive end-to-end archive of the new issued format |

The [export extension](../../../../scripts/imap/od7-h4-prime/clean/order176e/export.py) adds exactly four allowed paths. They carry the warmup plan, order and ID mapping, native issue receipt and matching one-use marker. The receiver checks the archive hash, export receipt hash and member count before it trusts the contents. A native failure with exit 101 and no external stop text can still carry a valid failure reason. The reader retains the first cause and subsequent boundary failure, returns STOP and withholds p99.

The [archived ID replay](od7-local-176e/tables/p99.csv) reproduced all 84 previously available p99 values for all requests, F0 and F1. It also calculated 28 leader values. The four historical E/Linux A/A pairs passed 24/24 conditions. The largest absolute change was 4.007% on F1 SDK time in pair 2. The new series has **0 of 48 conditions measured**. The [resource replay](od7-local-176e/tables/sampling.csv) found 2–70 in-window samples per phase across 104 phases. A copied final sample alone and the loss of observations for a completed phase both failed re-review controls.

#### 176e.3. Stop decisions and next evidence

The [progression rules](../../../../scripts/imap/od7-h4-prime/clean/order176e/stops.py) require two distinct completed calibrations in order. A historical 6.188659 s control and 985,053 ns maximum phase drain yield 148.527816 s and 23.641272 ms when multiplied by 24. The control was reused only for arithmetic. The temporary-space input records retained bytes at exit. Peak temporary use and a forecast from two new calibrations remain unknown.

[Boundary checks](od7-local-176e/tables/aa-controls.csv) exercised both signs at exactly 5% and one nanosecond beyond for each of the 48 conditions, 192 cases in total. Decisions use integer nanoseconds and `20 × abs(B − A) ≤ A`. A p99 failure stops that order and closes both crossovers. The other order can finish A/A if technical evidence remains valid. An incomplete block, resource failure, uncertain issue, failed transfer or unverified cleanup closes issuance globally. [Space checks](od7-local-176e/tables/space.csv) covered six floors at each of 104 blocks. A separate set of 247 checks passed. The [review record](od7-local-176e/REVIEW.md) includes the initial failed checks, fixes and scope of the repeated review.

A clean local restore checked 12,564 files from parts 01–04. The build-input archive, three controllers, negative reader results and full seven-archive replay matched byte for byte. Of 1,038 expected rejections, two Windows messages included the different output directory. Both names were verified explicitly. The earlier attempts and the [recovery details](od7-local-176e/REVIEW.md) are retained.

The [next step](od7-h3-fixture-and-h2-process-plan.md#od7-176e-next) requires separate owner approval, a fresh environment and a new authorization bound to the registration and build. Accept the first real `original` calibration through export, independent reading and cleanup before issuing `cap4`. Recompute the forecast from both, then decide on A/A. Both orders need four passing pairs and all 48 conditions before either crossover. [Protocol](od7-local-176e/PROTOCOL.md) · [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-176e) · [Pipeline](od7-pipeline-status.md#od7-status-176e) · [Local evidence](od7-local-176e/README.md) · [Verification](od7-local-176e/verification.json)

No external stand or network storage access, product edits, qualification, commit or push. The latency budget, four-pair ±5% gate per order, 500 ms read cap, ADR-0024 and 64 MiB free-space threshold remain unchanged.

<a id="od7-176f"></a>
### 176f. Two S2 order calibrations and the full-position forecast

**18 December 2026. Both authorized positions passed, in order. All five forecast checks passed. The campaign stopped at 2/14.** The two short calibrations establish that the registered fixture can run and that the projected full-position resources fit the observed reserves. A/A has zero observations in this series. The effect of changing the order remains open.

[Evidence and replay](od7-local-176f/README.md) · [Independent review](od7-local-176f/REVIEW.md) · [Input and archive hashes](od7-local-176f/verification.json) · [Receipt chain](od7-local-176f/tables/receipts.csv)

#### 176f.1. Admission and scope

The initial source transfer was denied before dispatch. The owner then explicitly approved the corrected 1,056-file input and a clean build for these two calibrations. The [fixture freezer](../../../../scripts/imap/od7-h4-prime/clean/order176f/freeze_calibration.py) restores the former four-worker Tokio runtime at the diagnostic test entry. A plain test annotation in §176e selected the single-thread runtime. Only the test adapter and its embedded identifier changed in the archive. Both live transcripts confirm four workers. No claim is made about the latency impact of this correction.

The first local daemon comparison used a build in a different directory and failed the hash check. With the parent and candidate built at the same path the server binaries matched byte for byte and the two harnesses differed. The local preflight checked 14 references and 208 phase contracts without a GET. The stand build verified the source lock, the approved archive and both executable identities. Two private launcher checks returned 199,936 ns of configured round-trip delay. R9 still requires a measured member RTT.

The global matrix has 14 rows. The live stage bound exactly two references, E/Linux, absolute deadlines, sensors off, unchanged owners, leader slot 2, reactors on CPUs 1–3, pacer on 4 and housekeeping on 0,5–7. The coordinator checked available space and recorded each single-use issue before dispatch. Each position used a fresh S2 triple and four ABBA blocks. Each block contained 271 original warmup GETs followed by 1,024 measured GETs. A and B repeated the **same order within a position**.

Both positions passed 4/4 blocks and 8/8 CPU windows each. All 10,360 GETs completed, including 2,168 warmups excluded from the ranks. The two exports contained 102 verified files each. The [pre-disposal checks](../../../../scripts/imap/od7-h4-prime/clean/order176f/accept.py) and [independent reader](../../../../scripts/imap/od7-h4-prime/clean/order176f/independent.py) agreed before cleanup. Each disposal receipt bound the verified export and only its temporary journal and two work directories. A second read confirmed each closure. The controller accepted the first closed report before dispatching `cap4`. Its three process incarnations were distinct. Both triples recorded one slot-2 warning first visible at admission. Its exact event time is unknown. All S2 gates passed.

#### 176f.2. Forecast per full position

| Order | Observed duration | Longest phase drain | Raw export | Duration ×24 | Drain ×24 |
|---|---:|---:|---:|---:|---:|
| original | 6.471854 s | 0.929124 ms | 4,845,550 B | 155.324496 s | 22.298976 ms |
| cap4 | 6.345870 s | 0.933203 ms | 4,838,922 B | 152.300880 s | 22.396872 ms |

The two implementations agreed on the [forecast](od7-local-176f/tables/forecast.json) from both closed reports. The duration limit is 600 s and the drain limit is 30 s. The projected export is 116,293,200 bytes. Three times that estimate fits the 4 GiB ceiling. The 256 MiB persistent allowance plus 128 MiB reserve fits 925,704,192 bytes of minimum free space. The 1 GiB temporary allowance plus 512 MiB reserve fits 28,723,826,688 bytes. The local evidence allowance is 2 GiB. Retained temporary bytes are an input to the forecast. They do not measure peak temporary usage. Recheck all volumes before each full position. [Observed resources](od7-local-176f/tables/positions.csv)

#### 176f.3. Short-order observations

The 28 moved IDs per 1,024 measured GETs preserve each owner's subsequence and the 347/340/337 split. There were no SDK start ties or inversions. Measured runs to one follower reached six in `original` and four in `cap4`. Across four blocks 64 GETs were fifth or later in `original` and zero in `cap4`. Warmups retained the original order. Measured release rates spanned 1,745.0067–1,745.0639 GET/s, within 1% of the target. Peak in-flight count was four for both orders. [Per-phase evidence](od7-local-176f/tables/phases.csv)

| Order and arm | Measured GETs | p99 from schedule, µs | p99 from SDK, µs | SDK ≥1.2 ms |
|---|---:|---:|---:|---:|
| original A | 2,048 | 1,314.260 | 1,245.599 | 34 |
| original B | 2,048 | 1,328.029 | 1,260.137 | 32 |
| cap4 A | 2,048 | 1,248.450 | 1,181.510 | 19 |
| cap4 B | 2,048 | 1,177.278 | 1,110.310 | 8 |

The aggregate SDK threshold count fell from 66 to 27. The role split gives a reason to keep the crossover requirement. On arm A the F0 SDK p99 rose from 1,314,297 to 1,522,033 ns (+15.81%, rank 688 of 694) even as its threshold count fell from 19 to 11. L2 on A rose 3.88% by SDK time. The four measured windows show lower summed runtime on each reactor and the timer in the second position. These counters cover those threads only. The short prefix, fixed execution order and different triples preclude attributing the differences to the permutation. No short-arm difference is an A/A verdict. [All 32 ranks and counts](od7-local-176f/tables/ranks.csv)

#### 176f.4. Decision

Technical forecast accepted. No remaining issue authority. The [next plan](od7-h3-fixture-and-h2-process-plan.md#od7-176f-next) requires a separately approved A/A stage and a verified transition from the two closed receipts. The calibration controller is limited to this phase. Its history cannot be relabelled under a different protocol. Keep the four pairs per variant and all 48 ±5% conditions before the two crossover traversals. [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-176f) · [Pipeline status](od7-pipeline-status.md#od7-status-176f)

No A/A, crossover, qualification, product change, commit or push. The latency budget, ADR-0024, 500 ms read cap and 64 MiB free-space floor remain unchanged. Evidence was retained locally.

<a id="od7-176g"></a>
### 176g. Full S2 A/A repeatability of each owner GET schedule

**18 December 2026. Both schedules passed four of four pairs and all 48 required p99 tests.** The largest absolute deviation was 3.699%. The scope ended at eight pairs. The two crossover traversals have zero issued positions. No effect size, official read result or release decision follows from this stage. [Evidence and reproduction](od7-local-176g/README.md) · [Decision](od7-local-176g/tables/decision.json) · [Review](od7-local-176g/REVIEW.md)

#### 176g.1. Admission and evidence

Before remote work, verified all 2,008 previous package files and replayed the two [§176f](#od7-176f) receipts with their original controller, including both cleanups and both forecast calculations. The [transition](../../../../scripts/imap/od7-h4-prime/clean/order176g/transition.py) binds the new owner approval to the existing global matrix, source, build, map, prior protocol and history. The A/A controller has a separate protocol and accepts only slots 2–9, zero-based. The prior ledger and calibration authority were preserved. Local checks covered 51 rejections, eight technical stops and eight order-specific stops, the exact ±5% endpoint, a full model and a blocked ninth issue. Nine further out-of-order or out-of-scope requests were refused locally before the first launch. [Tests](../../../../scripts/imap/od7-h4-prime/clean/order176g/test_transition.py) · [Digests](od7-local-176g/verification.json)

Reused the same build after checking six build files. No rebuild or new source transfer. Each position started a fresh S2 triple in order 2, 0, 1 with leader slot 2. The pinned map, E policy, four Tokio workers, dedicated reactors on CPUs 1–3, absolute Linux pacer on CPU 4, 271 partitions, 128-byte owner GET, seed 75007 and disabled sensors were unchanged. Two launcher checks confirmed an emulated 199,936 ns round trip under the nominal 200 µs configuration. R9 still requires a measured member exchange.

Each position ran eight blocks with 1,024 common original warmup GETs followed by 12,288 measured GETs. In total 65,536 warmup and 786,432 measured GETs completed. All 64 measurement windows ran within 1% of 1,745.185763 GET/s, ranging from 1,745.170869 to 1,745.178695. Completion rates were 1,745.100870–1,745.211698 GET/s. Peak in flight was seven. All 128 CPU windows were present. [Phase data](od7-local-176g/tables/phases.csv)

Measured maxima per position were 79.578995 s elapsed, 1.296057 ms drain and 84,445,007 raw bytes. The accepted forecast allowed 155.324496 s, 22.396872 ms and 116,293,200 bytes. Minimum sampled persistent and temporary free space was 925,409,280 and 28,045,398,016 bytes respectively. All 4,854 in-phase storage observations and preflight checks were retained. Six positions had one `HC_RAFT_QUORUM_NOT_READY` marker first visible at the admitted boundary. Its event time is unknown. All readiness, leadership and owner checks passed. [Positions](od7-local-176g/tables/positions.csv)

Each export contained 134 verified files. The [primary](../../../../scripts/imap/od7-h4-prime/clean/order176g/accept_aa.py) and [independent](../../../../scripts/imap/od7-h4-prime/clean/order176g/independent_aa.py) readers agreed before scoped journal disposal. The local archive preceded disposal. Rechecked each closed receipt before advancing. Eight reservations match eight responses, eight archive manifests and eight cleanups. No retries, skips or technical failures. A reservation alone cannot prove transport dispatch. The [post-run verification](../../../../scripts/imap/od7-h4-prime/clean/order176g/verify_dispatch.py) checks this distinction and the storage sample chain. Future issuance must exercise local write and transport-start failures before reuse. [Receipts](od7-local-176g/tables/receipts.csv)

#### 176g.2. Within-position p99 tests

Each letter denotes the same schedule within a position. Pool four measured blocks per arm and use the one-based rank `ceil(99 × N / 100)`. The ranks were 48,661/49,152 overall, 16,335/16,500 on F0, 16,161/16,324 on F1 and 16,165/16,328 on L2. Each cell below shows 100 × (B − A) / A. Both clocks end at the primary reply. S starts at scheduled release. SDK starts at the SDK call. Apply `20 × |B − A| ≤ A` in integer ns on all, F0 and F1. L2 is descriptive. [All 64 differences](od7-local-176g/tables/checks.csv) · [All 128 ranks, p50, p99.9 and counts](od7-local-176g/tables/ranks.csv)

| Pair | All S | All SDK | F0 S | F0 SDK | F1 S | F1 SDK | L2 S | L2 SDK | Passed |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| aa-1-original | -0.806% | -0.843% | -0.166% | -0.342% | -3.458% | -3.699% | -0.631% | -0.644% | 6/6 |
| aa-1-cap4 | -0.663% | -0.605% | -1.239% | -1.486% | -0.493% | -0.816% | +0.286% | +0.293% | 6/6 |
| aa-2-cap4 | -0.351% | -0.187% | -3.261% | -3.322% | +0.634% | +0.412% | +1.985% | +2.432% | 6/6 |
| aa-2-original | +0.082% | +0.087% | +0.549% | +0.333% | -1.139% | -0.870% | +0.196% | -0.010% | 6/6 |
| aa-3-cap4 | +1.109% | +1.101% | +3.132% | +3.012% | +0.211% | -0.011% | +0.395% | +0.769% | 6/6 |
| aa-3-original | +0.489% | +0.559% | -1.134% | -0.941% | +1.317% | +1.385% | +1.429% | +1.654% | 6/6 |
| aa-4-original | +0.248% | +0.161% | -0.558% | -0.599% | +0.167% | +0.139% | -0.753% | -1.306% | 6/6 |
| aa-4-cap4 | +0.097% | +0.217% | -0.202% | -0.297% | +0.407% | +0.398% | +0.035% | +0.232% | 6/6 |

The tightest original test was F1 SDK in round 1, 1,262,308 and 1,215,619 ns. For cap4 it was F0 SDK in round 2, 1,198,879 and 1,159,050 ns. The sign records the direction of B relative to A. No arm here estimates a change of schedule.

On F0-A, the fixed SDK threshold of 1.2 ms sits near the p99 rank in several full pairs. In `aa-2-cap4` 164 and 128 GETs met it on A and B. In `aa-3-cap4` the counts were 133 and 166. There are 165 places above the F0 rank. A threshold crossing and an A/A pass can coexist. L2-A recorded only 6–13 such GETs per arm, with SDK p99 of 518,061–529,721 ns. The F0-A and L2-A questions raised by short calibration remain open for matched arms in each traversal.

#### 176g.3. Actual order, process CPU and residual delays

The [SDK order](od7-local-176g/tables/order.csv) had zero inversions, tied starts or displaced ranks in all 128 phases. Reversing the ID tie break leaves all streak lengths unchanged. Original measurements had 181 fifth-or-later GETs per block, 5,792 in 32 blocks, longest streak six. All 32 cap4 measurements respected the four-start bound. The common warmup had 16 fifth-or-later GETs per block and a maximum of six. Server arrival order is unobserved.

[Process CPU](od7-local-176g/tables/cpu.csv) uses user plus system ticks from before to window end, excluding drain, divided by 49,152 completed GETs per arm. Across the eight within-position estimates, B relative to A ranged from −0.307% to +0.458% for the summed triple and −0.988% to +0.746% for the generator. These costs use a different scope from the earlier reactor thread counters.

For each triple, fit [centres](od7-local-176g/tables/centers.csv) only on blocks 0–1 and evaluate blocks 2–7. Of GETs starting without an active call to their owner, 0.93–1.48% were scheduled within ±2 ms of a 750 ms centre. SDK latency reached 1.2 ms for 11.72–21.04% inside and 0.012–0.0304% outside the windows. The signal persists at the start of observed SDK streaks. Each position has only 18 first calls to a given owner in the six held blocks, all outside and below threshold. No inside estimate is available for that subset.

The 749 and 751 ms controls captured fewer threshold events in every position. The 250 ms fit also captured many, with greater coverage. The conditional share of slow second GETs peaked at 750 ms among the three tested lags in every position. In `aa-2-original`, 745/750/755 ms yielded 29/495, 64/474 and 37/545. Pairs can reuse IDs. In held blocks on A, all 1–10 slow L2 calls per position were inside the 750 ms windows. F0 retained 44–281 outside, of which only 2–6 per position had no active call to the owner. The observations support temporal concentration alongside overlap. They do not identify a unique period, a health poll or a causal path. No calls were subtracted from p99. [Windows](od7-local-176g/tables/periods.csv) · [Lag counts](od7-local-176g/tables/lags.csv)

#### 176g.4. Disposition

A/A complete, 8/8 positions. The global matrix is 10/14 including §176f. Its raw `incomplete` reason reflects the four remaining comparison positions. The [A/A gate](../../../../scripts/imap/od7-h4-prime/clean/order176g/gates.py) returns no next position, with comparison authorization false. The [next plan](od7-h3-fixture-and-h2-process-plan.md#od7-176g-next) requires a verified transfer of the ten accepted receipts and separate owner authority before either traversal. [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-176g) · [Status](od7-pipeline-status.md#od7-status-176g)

Local retention only. No crossover, qualification, product change, commit or push. The budget, ADR-0024, 500 ms read cap, 64 MiB free-space floor and ±5% A/A rule are unchanged.

<a id="od7-176h"></a>
### 176h. Owner GET order under S2, two crossover traversals

**18 December 2026. The cap4 schedule met the predeclared improvement criterion in all four matched arms.** Overall p99 fell by 7.62–9.70% from scheduled release and 8.02–10.20% from SDK start. SDK calls taking at least 1.2 ms fell from 2,795 to 1,203 across equal volumes of 196,608 calls per schedule. The reduction persisted with the execution order reversed. This is a fixed-rate diagnostic result for the specified permutation. Production order, the official workload and the release budget remain unchanged.

[Protocol](od7-local-176a/PROTOCOL.md) · [Results and reproduction](od7-local-176h/README.md) · [Review](od7-local-176h/REVIEW.md) · [Verification](od7-local-176h/verification.json)

#### 176h.1. Admission and scope

Rechecked 3,867 files from the prior archive, replayed both §176f calibrations and the §176g A/A evidence with their original controllers, and reproduced the forecast, all 48 A/A conditions and all 11 prior outputs. A [separate handoff](../../../../scripts/imap/od7-h4-prime/clean/order176h/transition.py) bound the current permission to the same global matrix, build, source, owner map and ten closures. The new controller was limited to slots 10–13. Local checks covered 74 rejection cases, four technical stops, eight journal scenarios, 64 phase contracts and both arm orders. Six ineligible requests were denied before the first launch.

The [dispatch journal](../../../../scripts/imap/od7-h4-prime/clean/order176h/dispatch.py) prepares the passport and request before reserving a key. Transport failure or lost response after reservation blocks further work. Only a matching reply can create a confirmed issue. The controller checked live resources and the prior closures before each position. All four reservations have responses. Each export contained 134 verified files and was archived locally before scoped journal disposal. The [primary](../../../../scripts/imap/od7-h4-prime/clean/order176h/accept_comparison.py) and [independent](../../../../scripts/imap/od7-h4-prime/clean/order176h/independent_comparison.py) readers agreed at every position. Each closure preceded the next issue. [Receipts](od7-local-176h/tables/receipts.csv)

Six build files matched. Two empty launcher cycles verified a configured round trip of 199,936 ns, which does not measure R9. Four fresh S2 triples used leader slot 2, the pinned 271-partition map, policy E, the Linux absolute timer, four Tokio workers, dedicated reactors on CPUs 1–3, pacer on CPU 4, 128-byte owner GET and sensors off. Across 32 blocks, 32,768 common original warmup GETs and 393,216 measured GETs completed. Measured releases ranged from 1,745.170947 to 1,745.179264 GET/s against 1,745.185763. Peak in flight was six. All 64 CPU windows and 2,428 in-phase storage observations were present. Three quorum readiness warnings were first visible at admission. Their event times are unknown. All S2 checks passed. [Positions](od7-local-176h/tables/positions.csv) · [Phases](od7-local-176h/tables/phases.csv)

#### 176h.2. Matched results and regressions

Traversal 1 ran original then cap4 with ABBABAAB. Traversal 2 ran cap4 then original with BAABABBA. Rows compare the same letter in the same traversal, always original → cap4. Pool 49,152 measured GETs from four blocks per arm and schedule. The one-based p99 ranks were 48,661 overall, 16,335 of 16,500 on F0, 16,161 of 16,324 on F1 and 16,165 of 16,328 on L2. Both clocks end at the primary reply. Percentages use original as denominator. The ±5% A/A rule does not apply to these contrasts.

| Arm | Schedule p99, µs | SDK p99, µs | SDK ≥1.2 ms, calls | Count change |
| --- | ---: | ---: | ---: | ---: |
| 1A | 1312.799 → 1198.458 (-8.710%) | 1248.859 → 1133.352 (-9.249%) | 691 → 289 | -58.177% |
| 1B | 1311.533 → 1199.148 (-8.569%) | 1245.920 → 1132.922 (-9.069%) | 699 → 313 | -55.222% |
| 2A | 1319.509 → 1191.581 (-9.695%) | 1253.140 → 1125.332 (-10.199%) | 708 → 249 | -64.831% |
| 2B | 1310.720 → 1210.848 (-7.620%) | 1244.209 → 1144.481 (-8.015%) | 697 → 352 | -49.498% |

All 12 strict conditions passed. All 24 primary p99 differences across the full population and the two followers were negative. The short F0-A and L2-A p99 increases in §176f did not repeat on either A. F0 SDK p99 fell by 12.830% and 15.153% on those arms. Two of eight descriptive L2 differences increased, both on 2B, by 240 ns from schedule and 380 ns from SDK start. L2 SDK threshold counts increased on 1B from 6 to 7 and on 2A from 7 to 15. On 2B they fell from 12 to 5 despite higher p99. [Differences](od7-local-176h/tables/deltas.csv) · [Ranks and denominators](od7-local-176h/tables/ranks.csv) · [Decision](od7-local-176h/tables/effect.json)

CPU uses process user plus system ticks to window end, before drain, divided by completed GETs in the arm. The triple changed by −0.878%, −0.421%, +0.497% and +0.191% in row order. F0 rose by 4.742% on 2A and 3.352% on 2B. F1 rose by 0.287% on 1A. Generator cost rose by 0.247% on 2B. There is no consistent CPU saving. [Process deltas](od7-local-176h/tables/cpu-deltas.csv)

#### 176h.3. Which GETs changed

The [ID join](../../../../scripts/imap/od7-h4-prime/clean/order176h/match_ids.py) matched all 196,608 pairs by traversal, arm, block, original ID and use index. It verified the inverse permutation, values, owners, partitions and routes. Each observation uses its actual ordinal and own scheduled time. No inversion, tied SDK start or displaced rank occurred in any phase. In each measured original block, 181 GETs were fifth or later in a run to one follower. All 16 measured cap4 blocks respected the four-start bound. The common warmup kept its original maximum of six. Server arrival order was unobserved. [Order](od7-local-176h/tables/order.csv)

The original fifth-or-later cohort was 1.47% of IDs. Its slow count fell from 1,508 to 50. That accounts for 1,458 of the 1,592 net reduction, or 91.58%. Even the 45 such IDs per block retaining their ordinal went from 259 to 27 across all blocks. The other moved cohort went from 7 to 8. Across all cohorts, 2,702 pairs were slow only in original, 1,110 only in cap4 and 93 in both. This is an accounting identity for counts. It cannot allocate the p99 change to individual GETs or identify a Raft mechanism. [Cohorts](od7-local-176h/tables/cohorts.csv) · [Threshold transitions](od7-local-176h/tables/threshold-transitions.csv) · [Traversal drift](od7-local-176h/tables/drift.csv)

#### 176h.4. Residual tail and disposition

Fit centres within each position on blocks 0–1 and evaluate blocks 2–7. Outside the ±2 ms windows at 750 ms, threshold counts were 1,539 → 405. For cap4, 380 of the 405 started with an active GET to the same owner. F0, F1 and L2 contributed 172, 232 and 1 respectively. On F0-A the outside counts fell from 265 to 47 and 283 to 30. Inside counts were 522 → 487 overall. The fitted windows have different coverage, so these subsets are descriptive. No event was removed from p99.

For cap4 with no active GET to the owner, inside versus outside counts were 109/534 versus 12/57,661 and 113/864 versus 13/57,324. The 749 and 751 ms controls captured fewer events. The 250 ms fit captured many at greater coverage. The independent lag check peaked at 750 ms in each position. The signal persists without identifying a unique period or proving a health-poll mechanism. [Residuals](od7-local-176h/tables/residuals.csv) · [Controls](od7-local-176h/tables/periods.csv) · [Lag counts](od7-local-176h/tables/lags.csv)

The [matrix](od7-local-176h/tables/decision.json) is closed at 14/14 with no remaining authority. Retain cap4 as a diagnostic control. Next prepare [§177 continuous C4](od7-h3-fixture-and-h2-process-plan.md#od7-176h-next) for 128 bytes and 4 KiB under the original order. R9, I5, H4′ acceptance and the absolute budget remain separate. [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-176h) · [Status](od7-pipeline-status.md#od7-status-176h)

All evidence retained locally. No qualification, product change, commit or push. ADR-0024, the 500 ms read cap, the latency budget and the 64 MiB free-space floor remain intact.

<a id="od7-177"></a>
### 177. Continuous C4 owner GET, local B to E comparison at 128 bytes and 4 KiB

**Local functional coverage complete.** The [protocol](od7-local-177/PROTOCOL.md) was fixed before traffic. We exercised all four short and eight full positions on loopback. All eight local comparisons met the one-sided bound. The largest overall increase was 3.99%. Some follower changes were materially larger. The diagnostic stand remains closed. There is no H4′ acceptance, release latency decision or qualification.

#### 177.1. Method and identity

The [native fixture](../../../../scripts/imap/od7-h4-prime/clean/c4_177/local.rs) runs the original schedule on a clean S2 snapshot. [Installation](../../../../scripts/imap/od7-h4-prime/clean/c4_177/install.py) changed five files and added two in a disposable test directory. Both local builds reproduced the control server binary. The second test binary ran the entire series. Both builds emitted identical references. An [independent reconstruction](../../../../scripts/imap/od7-h4-prime/clean/c4_177/contracts.py) checked all [160 phase contracts](od7-local-177/tables/native-plans.csv), seed 75007, 271 partitions, key and endpoint order, sizes and dispatch parameters. No cap4 permutation, marked requests or request observer. The plan retains the reactor assignments. Actual execution used local WSL without stand affinity evidence or delay emulation. Offline readers also ran on the laptop during the series.

Each [position](od7-local-177/tables/positions.csv) used one new S2 triple, leader slot 2 in term 1, all primary and backup pairs checked across boundaries, one channel per slot and the same transport. B disables QUICKACK. E enables it for Value and eligible standalone WINDOW_UPDATE. Internal arms A and B repeat the selected policy. The [roster](od7-local-177/tables/registry.csv) reverses both size and policy order between traversals. Calibration used ABBA with 271 warmup and 1,024 measured GETs per block. Full positions used ABBABAAB then BAABABBA with 1,024 warmup and 12,288 measured per block.

The first four releases carry schedule zero. Each further release follows exactly one reap and uses the completed predecessor's done time. All [80 blocks](od7-local-177/tables/phases.csv) preserved both phases, reaps and the final four drains per phase. The [replay](od7-local-177/tables/summary.json) checked 69,872 warmup and 802,816 measured replies, including 16,384 short controls, 872,048 replacements and 640 final reaps. In all phases combined, 633 GETs completed after window close and 632 primary replies arrived after it. A completed task can still be waiting for collection. Value counters showed 436,344 skips on B and 436,344 successes on E. E recorded 90 successful standalone WINDOW_UPDATE calls. With sensors off, these receipts cannot identify the transport generation of an individual GET or the timing of ACK packets.

#### 177.2. Observed local comparisons

Nearest rank 48,661 of 49,152 pooled GETs per full arm, from schedule to primary reply. The additional clock starts at SDK entry. Every row compares E to B regardless of run order. The exact test is `20 × p99(E) ≤ 21 × p99(B)` on all roles combined in nanoseconds. SDK ≥1.2 ms is descriptive. Warmups and short controls contribute no samples to these comparisons.

| Bytes | Pass | Order | Arm | Schedule p99 B → E, ns | Change | SDK p99 B → E, ns | SDK ≥1.2 ms B → E | ≤ +5% |
|---:|---:|---|---|---:|---:|---:|---:|---|
| 128 | 1 | B→E | A | 13,099,497 → 12,320,919 | -5.94% | 12,781,636 → 11,864,904 | 45,120 → 43,995 | yes |
| 128 | 1 | B→E | B | 12,000,167 → 12,007,559 | +0.06% | 11,678,461 → 11,696,788 | 43,605 → 43,428 | yes |
| 4096 | 1 | E→B | A | 9,185,542 → 6,682,343 | -27.25% | 9,059,483 → 6,546,374 | 40,187 → 36,847 | yes |
| 4096 | 1 | E→B | B | 10,078,500 → 9,996,713 | -0.81% | 9,948,410 → 9,555,146 | 40,920 → 39,908 | yes |
| 4096 | 2 | B→E | A | 11,757,527 → 8,176,300 | -30.46% | 11,570,443 → 7,930,087 | 43,975 → 38,904 | yes |
| 4096 | 2 | B→E | B | 10,313,110 → 5,121,647 | -50.34% | 10,196,292 → 5,024,671 | 41,540 → 34,632 | yes |
| 128 | 2 | E→B | A | 6,593,864 → 5,362,564 | -18.67% | 6,502,392 → 5,209,760 | 35,749 → 36,149 | yes |
| 128 | 2 | E→B | B | 6,794,422 → 7,065,817 | +3.99% | 6,668,444 → 6,705,231 | 36,223 → 36,192 | yes |

For 128 bytes, both A arms improved and both B arms increased. The highest increase, 3.99% on 128/2B, left 68,326 ns below the integer limit. F1 rose 26.37% on that arm while L2 fell 38.95%. All four 4 KiB comparisons improved overall, yet F0 and F1 rose 9.83% and 9.60% on 4096/1B. The pooled quantile cannot be reconstructed by averaging the role quantiles.

At 128 bytes the triple used 19.21–29.76% more CPU per GET and F0 used 19.19–31.07% more. At 4 KiB the triple increased 6.25–18.09% on pass one and fell 6.18–11.17% on pass two. The 128-byte baseline on arm A itself changed from 13.099 to 6.594 ms across passes. Starts with an active GET to the same owner ranged from 48,262 to 49,101 per 49,152 on B and 29,905 to 30,150 on E. Closed-loop completion changes the subsequent issue pattern. These observations cannot isolate a wire cause or predict stand latency.

[All role ranks](od7-local-177/tables/ranks.csv) · [64 differences](od7-local-177/tables/deltas.csv) · [CPU windows](od7-local-177/tables/cpu-windows.csv) · [Per-process deltas](od7-local-177/tables/cpu-deltas.csv) · [Calls active at SDK start](od7-local-177/tables/parallelism.csv) · [Time at depths 0–4](od7-local-177/tables/depth-times.csv)

Compute CPU from process user plus system ticks to the end of issuance at 100 Hz, divided by all 49,152 completions. Preserve drain ticks separately. The independent reader initially divided by completions before drain. The archive retains that calculation alongside the corrected protocol denominator. The [working tables](od7-local-177/README.md) use the latter throughout.

#### 177.3. Stopping rules and scope

The local coverage run exercised all configurations independently of p99. The [decision model](od7-local-177/tables/model.json) enforces the future campaign stop. Equality passes all eight checks. One extra nanosecond on the first 128-byte pair withholds its reverse pair only. A lost reply leaves one confirmed key, one uncertain and ten unissued. Technical failure blocks the series. These controls are separate from the two-sided ±5% A/A rule.

The acquisition launcher made a reservation before invoking a position and checked fixture completion and export. The four short positions were replayed before continuing. Review found that the launcher could miss unavailable process counters or a deleted primary file on resume. The [updated launcher](../../../../scripts/imap/od7-h4-prime/clean/c4_177/loopback.py) checks the full reader and manifest before confirmation and continuation. [File-only fault controls](od7-local-177/tables/faults.json) exercised both defects and an interrupted reply. The original acquisition program and both review outcomes are retained. The change to the launcher was checked on copies, with no second live series.

[Review](od7-local-177/REVIEW.md) · [Verification](od7-local-177/verification.json) · [Updated hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-177) · [Pipeline status](od7-pipeline-status.md#od7-status-177) · [Next local adapter checks](od7-h3-fixture-and-h2-process-plan.md#od7-177-next)

A separate permission and registration are required before any stand calibration. The actual 64-byte member exchange for R9, the absolute budget, I5 and the periodicity question remain open. No product edits, deployment, qualification, commit or push.

<a id="od7-177a"></a>
### 177a. Continuous C4 adapter, issuance and evidence export

**Local scope.** The [protocol for owner review](od7-local-177a/PROTOCOL.md) covers the original GET order, two sizes and only B and E in profile P. The stand has no authorized C4 keys. The local substitute for the transport invokes the actual S2 process fixture. All measurements here are functional diagnostics. Some control and short runs overlapped with other local work. No inference about deployment performance follows from their latencies.

#### 177a.1. From plans to confirmations

The [installer](../../../../scripts/imap/od7-h4-prime/clean/c4_177a/install.py) checked all five S2 pins and the 1,040 archive entries. The overlay in a disposable tree changed five test files and added two. All four diagnostic builds reproduced the control server binary and the twelve §177 exports byte for byte. The independent plan reader reconstructed 160 phase contracts. Six complete paired configurations matched after accounting for attempt identity and policy. The [build index](od7-local-177a/tables/builds.json) identifies the test binaries and patches. The historical controllers and spent registrations were left closed.

The [local controller](../../../../scripts/imap/od7-h4-prime/clean/c4_177a/adapter.py) binds every request to the policy, payload, order, native contract, binaries, controller and unique key. The [journal](../../../../scripts/imap/od7-h4-prime/clean/c4_177a/journal.py) flushes a reservation before transport. Confirmation requires an intact response and receipt, one complete gzip member with CRC and size, canonical tar end markers, matching file identities and bytes, and replay of the S2, placement, GET, CPU, QUICKACK and traffic evidence. Resumption checks the full confirmed prefix before issuing anything. A pending attempt blocks progress.

#### 177a.2. First observations and corrections

The first smoke check refused a different installer. The next stopped before warmup because grid witnesses were missing. The third established both placement handshakes and the off receipts. The [ordinary loopback control](od7-local-177a/tables/control-summary.json) covered all 12 positions, 160 phases and 872,688 GETs. Its independent reader checked 2,176 exported members. Five of the [eight local comparisons](od7-local-177a/tables/control-primary.csv) met the one-sided bound. The network policy in that control was a model.

Review reproduced two false acceptances with recomputed hashes. The stream reader stopped at the end of tar before reaching the gzip trailer. The CPU reader used the permissive ends of the clock bridge. The corrected readers consume the full stream and require the complete window-end read to follow the latest possible cutoff and precede the earliest possible first drain reap. The final CPU read must start after the latest possible phase end. The portable archive check also uses the same component ordering on both operating systems.

| Private cycle | Confirmed prefix | Observation and disposition |
|---|---:|---|
| 02 | 2 | The third attempt had three windows with no apparent loopback growth. The delayed class grew by 12,093, 12,027 and 12,178 packets. In an empty namespace, thirteen local packets advanced the thread's interface counter by thirteen and the inherited sysfs view by one. Use the thread's network device counters and bind them to the namespace of all four processes. The fourth key stayed free. |
| 03 | 3 | The fourth attempt exposed an HTTP 409 during owner pagination on slot 0 before measurement in block 0. The repeated read agreed on all 271 pairs, leader and term. This is a publication conflict, with no demonstrated owner change. Retain the refusal and the unused fifth key. |
| 04 | 12 | An orchestration quoting error interrupted the wrapper after four confirmations. The corrected wrapper checked the existing prefix, controller hashes, forecast and untouched fifth key. The journal replayed all four exports before the eight full calls. No key was sent twice. |

The last build checks for zero pagination retries before continuing. It adds 500 ms after preload, outside both C4 clocks, and an independently checked settled map. This change makes the failure detectable before a subsequent phase. The frequency of publication conflicts and the effect of this wait were not measured.

#### 177a.3. Local verification of the private network and clocks

The [isolated series](od7-local-177a/README.md) completed 12 distinct S2 triples and 80 blocks. Both readers checked 2,200 exported files, 160 phases and 640 process-phase records. The 69,872 warmup and 802,816 measured responses included 436,344 skipped Value operations on B and 436,344 successful ones on E. The eight full positions contributed 786,432 measured GETs. The [independent replay](od7-local-177a/tables/independent.json) agreed on 24 boundary phases. Minimum margins were 876 ns after closing issue and 2,729 ns before the first drain reap. All [80 measurement windows](od7-local-177a/tables/netem.csv) showed delayed-class traffic, with minima of 12,045 packets and 4,568,867 bytes and no reported drops. All [276 owner observations](od7-local-177a/tables/owners.csv) passed the zero-retry rule.

Of the [eight comparisons](od7-local-177a/tables/primary.csv), 6 satisfied the 5% bound, 4/4 at 128 B and 2/4 at 4 KiB. Schedule-to-reply changes ranged from -62.29% to +28.47%. The highest was at 4096 B, pass 2, internal arm B. The [member CPU sum per GET](od7-local-177a/tables/costs.csv) changed by -47.70% to +20.41%. Both exceedances occurred on the reverse 4 KiB pass (+8.14% and +28.47%). Its B baselines were 13.18 and 12.06 ms compared with 47.66 and 42.00 ms on the first pass. The order and changing local conditions preclude attributing the difference to the policy.

The fixture's inner plan declares no internally installed netem or verified placement. The external [network controller](../../../../scripts/imap/od7-h4-prime/clean/c4_177a/netns.py) supplied the actual isolated loopback, private namespace identities and six source/destination port filters. The delayed class had to advance in both bytes and packets between samples wholly inside every measurement window. The kernel reported 1,562 ticks at 64 ns and a matching 99,968 ns delay attribute per direction. The configured round trip is 199,936 ns against a nominal 200 µs. The class totals do not attribute traffic to individual filters or establish the actual 64-byte exchange for R9.

The [placement reader](../../../../scripts/imap/od7-h4-prime/clean/c4_177a/placement.py) binds reactors to CPUs 1, 2 and 3, background work to 0 and 5–7, and leaves CPU 4 reserved. Thread and process identity, start ticks and sampled masks bracket each phase. The issue cutoff carries process identity and counters. The [edge reader](../../../../scripts/imap/od7-h4-prime/clean/c4_177a/edges.py) uses the entire bridge interval. CPU cost uses user plus system ticks through the cutoff and all completed GETs in that arm, including drained calls. Drain ticks are separate. A zero tick count or matching endpoint samples do not establish absence of cost or uninterrupted placement.

#### 177a.4. Refusals, forecast and decision

All 64 component checks passed. The [stop controls](od7-local-177a/tables/stops.csv) include two real interruptions and 28 delivery or evidence faults on copies. Before warmup there were zero GETs. At the second gate there were 271 successful warmup GETs and zero measured calls. Missing identity, CPU, placement, settled map, receipt or active traffic prevented the next reservation. A corrupted confirmed export with recomputed envelopes was rejected on resume. The separate [decision model](od7-local-177a/tables/model.json) accepted 1,050 ns for a 1,000 ns baseline and rejected 1,051 ns on each of eight comparisons. A regression withholds dependent pairs of the same size. A technical failure stops both sizes. Local functional coverage does not apply the p99 stop to the measured runs.

The [projection](od7-local-177a/tables/forecast.json) retained four actual short captures, scaled the largest relevant components by the measured-count ratio of 24, and reserved working copies, drain space and a protected 64 MiB per volume. On one volume the estimate was 2,782,920,704 bytes per full position and 15,936,258,048 bytes to retain eight. It is an allowance, with no measured peak for temporary files. The conservative time projection was 386.048 s from first phase to final drain, including 364.849 s of active phases. Both exceed the unchanged 360 s process timeout. Check the stand-specific projection against the controller limit before considering any full run.

The maximum local call-to-export time was 201.21 s. Accept the tested local adapter for protocol review. The only proposed next decision is whether to authorize four short stand positions. They require a separate deployment transport check, fresh build pins and registration. The eight full positions require accepted calibration, a new forecast, verified decision stops and separate approval. H4′, I5, R9 and the absolute budget remain open. No stand run, product change, qualification, commit or push.

[Evidence and reproduction](od7-local-177a/README.md) · [Review](od7-local-177a/REVIEW.md) · [Verification](od7-local-177a/verification.json) · [Updated hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-177a) · [Plan](od7-h3-fixture-and-h2-process-plan.md#od7-177a-next) · [Pipeline status](od7-pipeline-status.md#od7-status-177a)

<a id="od7-177b"></a>
### 177b. Four short continuous C4 calibrations on the stand

**Decision.** Accept the four authorized short positions in the [registered order](od7-local-177a/PROTOCOL.md). All four keys are spent. The machine had sufficient observed time and storage margin to consider a full comparison under a new authorization. The current short controller cannot issue that comparison. These observations carry no decision on the socket policy or the absolute read budget.

#### 177b.1. Local admission and transfer

The [test overlay](../../../../scripts/imap/od7-h4-prime/clean/c4_177b/entry.py) ran in a disposable copy of the 1,040-file S2 snapshot. Five existing test files changed and two were added in that copy. The clean and overlaid offline, locked release builds produced the same server binary. The original 12 plans and 160 phase contracts reproduced byte for byte. The transferred package contained the two Linux binaries, four short plans, diagnostic helpers and their manifest. No product source tree was transferred. [Build and registration hashes](od7-local-177b/verification.json) identify the actual inputs.

The first local transfer exposed a repository-depth assumption in the roster helper. The second stopped at process identification. The fixture started a server from its build directory, while the verifier required the deployed executable. The revised S2 test launcher selects the server relative to the installed test binary. The strict process check stayed in place. The third local series and the two injected stops all used the same package as the stand. All four positions passed locally. Interrupting before warmup produced zero GETs. Stopping before measurement produced 271 warmup GETs and zero measured responses. The [24 local tests and review](od7-local-177b/REVIEW.md) also cover replay beyond the confirmed prefix, an uncertain response, a fifth request, invalid readiness and preservation of records after a final space check fails.

The [controller](../../../../scripts/imap/od7-h4-prime/clean/c4_177b/short.py) checked the installed binaries, CPU allocation, separate volumes and private network before registration. A fresh registration fixed only 128 B B→E followed by 4 KiB E→B. Each invocation durably reserved one key, launched one S2 triple, retrieved the original bytes with a separate status and checked the archive and all required records. The [second reader](../../../../scripts/imap/od7-h4-prime/clean/c4_177b/reader.py) ran before confirmation. Resumption revalidated the complete prefix. The final replay sent zero new requests. The [receipts](od7-local-177b/tables/receipts.csv) bind the four requests, transfers, exports, S2 identities and confirmations.

#### 177b.2. Observed calibration data

One connection per slot, four outstanding credits, original seed 75007, profile P, stable leader 2 in term 1, 271 fixed owner pairs, no pacing or request probes. All 60 map observations passed without a pagination retry. The 500 ms interval after preload remained outside the phase clocks. Each position used ABBA with 271 warmup and 1,024 measured GETs per block. In the table, B and E in the policy column mean Disabled and ValueAndWindowUpdate. The A and B columns are the two internal samples of one policy.

| Payload | Policy in run order | p99 A, ns | p99 B, ns | Member CPU ticks A / B | Control span, s |
|---|---|---:|---:|---:|---:|
| 128 B | B | 5,083,501 | 5,087,921 | 103 / 106 | 5.776 |
| 128 B | E | 2,752,871 | 2,728,002 | 102 / 101 | 5.054 |
| 4 KiB | E | 3,208,653 | 5,247,606 | 118 / 121 | 5.523 |
| 4 KiB | B | 7,100,283 | 5,583,691 | 125 / 120 | 6.257 |

The [raw recount](od7-local-177b/tables/independent.json) verified 4,336 warmup and 16,384 measured GETs. Values accounted for 10,360 skipped calls on B and 10,360 successes on E. Neither policy recorded a WINDOW_UPDATE call, so these captures provide no evidence for that trigger. The [nearest ranks](od7-local-177b/tables/ranks.csv) use schedule to primary reply, rank 2,028 of 2,048 in each sample. Eight completions per sample fell in the drain and remain in the denominator. The [CPU records](od7-local-177b/tables/cpu-windows.csv) cover 128 process windows. All 32 phases passed the conservative clock check, with a minimum margin of 830 ns. Member cost uses 100 ticks/s, excludes drain ticks and divides by all completed GETs. The [observed changes](od7-local-177b/tables/member-cost.csv) range from −5.60% to +0.83%. One tick here is about 4.88 µs per GET.

All [16 measurement windows](od7-local-177b/tables/network.csv) showed positive delayed-class traffic strictly within each window. Across 812 samples, the minimum window had at least 10,090 packets and 3,987,337 bytes. No drops were reported. The six rules share one class. The configured delay was 99,968 ns per direction. It does not measure a 64-byte member exchange for R9.

#### 177b.3. Why the short ranks do not settle the comparison

The [aggregate p99 changes](od7-local-177b/tables/contrasts.csv) were −45.85% and −46.38% at 128 B and −54.81% and −6.02% at 4 KiB. Each size was run in only one order. At 4 KiB in internal arm B, follower F1 went from 4,696,456 to 9,574,460 ns (+103.87%) even as the aggregate fell. Its p99 is the seventh largest of 680 observations. The [post hoc 5 ms cut](od7-local-177b/tables/get-ge5ms.csv) finds 12 E responses on F1 in that arm, all completed before the cutoff, versus two B responses, both in the drain. The 12 E operations spent at most 27,800 ns each between scheduling and SDK start. This narrows the location of their delay. The available clocks cannot distinguish server service, network or client completion.

The [block records](od7-local-177b/tables/blocks.csv) show a separate end-of-block pattern. Every B measurement had three schedule-to-reply times of at least 40 ms, all in the drain. E had none. B drain durations ranged from 41.06 to 42.71 ms, E from 1.20 to 1.69 ms. The result is consistent with the earlier ACK-sensitive pattern. No new packet-level attribution follows. Retain all completions and inspect both effects by role and order in the full experiment. The 5 ms cut is descriptive only.

#### 177b.4. Projection, preservation and next decision

The [predeclared projection](od7-local-177b/tables/forecast.json) scales the largest short phase span by 98,304 / 4,096 = 24. This gives 75.960619008 s from first phase to final drain, 57.053021664 s of active phases and 1.025098848 s for the largest individual drain. The independent outer clock bounds add 240 ns to the span estimate. The largest observed controller span was 6.256621217 s. Scaling that entire interval by 24 gives 150.158909208 s, leaving 209.841090792 s against the unchanged 360 s process limit. This sensitivity check also scales the startup and closing work. Neither calculation measures a full position.

The [volume calculation](od7-local-177b/README.md#c4b-space) reserves 2,592 MiB for one position and 15,136 MiB to retain eight on one volume. The observed minima were 25.76 GiB for working data and 23.60 GiB at the receiver. The separate binary volume remained above the protected 64 MiB. The largest sampled working-space decrease was 663,552 bytes. The sample-based check has no information about transient peaks between readings. Recheck all volumes and the actual transfer limits before full issuance.

Local copies accounted for all 1,002 working files and 14 installed files before removal of the two temporary directories created for this series. The host loopback returned the original state. The first restore lacked the empty refusal directories. The corrected archive includes them. An empty-directory restore of 1,555 files replayed the stand and local confirmations and reproduced the independent report byte for byte.

[Next decision](od7-local-177b/NEXT.md) · [Plan §6.1.3я.5](od7-h3-fixture-and-h2-process-plan.md#od7-177b-next) · [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-177b) · [Pipeline status](od7-pipeline-status.md#od7-status-177b). The eight full positions require separate approval, a new registration and a tested per-size stop before the next reservation. H4′, I5, R9 and release qualification remain open. No product change, commit or push.

<a id="od7-177c"></a>
### 177c. Continuous C4 on the original schedule, two full traversals

**All eight positions were confirmed once. All eight primary arm comparisons met the one-sided bound.** Relative to B (Disabled), E (ValueAndWindowUpdate) changed p99 by -43.00% to -42.48% at 128 bytes and -56.05% to -49.89% at 4 KiB. This closes the continuous C4 comparison for the registered diagnostic profile. It does not settle the absolute read budget, the mechanism for a given reply, H4′ acceptance, I5 or qualification.

[Results and replay](od7-local-177c/README.md) · [Role chart](od7-local-177c/overview.html) · [Method](od7-local-177c/PROTOCOL.md) · [Inputs and receipts](od7-local-177c/tables/receipts.csv) · [Review](od7-local-177c/REVIEW.md)

#### 177c.1. Admission, execution and decision

The owner authorized up to eight full positions after local checks. The [full entry](../../../../scripts/imap/od7-h4-prime/clean/c4_177c/entry.rs) was installed only in a disposable S2 test tree. Its 12 plan exports and 160 phase contracts matched the frozen set. The server matched a control build from the same source and flags. Its SHA-256 differs from §177b. We have not established the cause of every binary difference. Both policies and both traversals used the same two binary hashes throughout §177c. No calibration GET entered the full ranks.

A fresh registration bound the four short confirmations, new test entry, owner map, executable hashes and ordered keys. Profile P used the original owner sequence, seed 75007, fixed leader slot 2, one channel per slot and four continuously replenished credits. Each position started a new triple. Each of its eight blocks ran 1,024 warm-up GETs and 12,288 measured GETs. In total 65,536 warm-up and 786,432 measured GETs passed. The inner arm orders were ABBABAAB and BAABABBA. The outer order in the table records execution order. The denominator for the change is always B.

| Pass | Bytes | Order | Arm | B p99, ns | E p99, ns | Change | Headroom, ns | Member CPU/GET change |
|---:|---:|:---:|:---:|---:|---:|---:|---:|---:|
| 1 | 128 | B→E | A | 4,833,735 | 2,768,922 | -42.72% | 2,306,499 | +1.46% |
| 1 | 128 | B→E | B | 4,817,766 | 2,771,252 | -42.48% | 2,287,402 | +1.67% |
| 1 | 4096 | E→B | A | 6,278,270 | 3,146,165 | -49.89% | 3,446,018 | -0.59% |
| 1 | 4096 | E→B | B | 6,343,710 | 3,152,694 | -50.30% | 3,508,201 | -1.45% |
| 2 | 4096 | B→E | A | 7,124,177 | 3,130,886 | -56.05% | 4,349,499 | -1.38% |
| 2 | 4096 | B→E | B | 6,463,729 | 3,133,566 | -51.52% | 3,653,349 | -1.04% |
| 2 | 128 | E→B | A | 4,850,116 | 2,770,402 | -42.88% | 2,322,219 | -1.05% |
| 2 | 128 | E→B | B | 4,851,886 | 2,765,592 | -43.00% | 2,328,888 | -1.93% |

The [decision](../../../../scripts/imap/od7-h4-prime/clean/c4_177c/decision.py) uses the nearest rank 48,661 of 49,152 from schedule to primary reply in each arm. Headroom is floor(21 × B / 20) − E. The controller checks both integer inequalities before the next reservation and rebuilds eligibility from the verified prefix after restart. A regression blocks only later pairs for that size. A technical fault stops the campaign. No size was skipped. The [summary](od7-local-177c/tables/summary.json), [ranks](od7-local-177c/tables/ranks.csv) and [full contrasts](od7-local-177c/tables/contrasts.csv) preserve both arms without averaging.

#### 177c.2. F1 at 4 KiB

The short arm-B increase from 4.696 to 9.574 ms did not recur. At rank 16,161 of 16,324 the [F1 changes](od7-local-177c/tables/f1-tail.csv) ranged from -34.36% to -33.12%. We matched the [12 short E outliers](od7-local-177c/tables/f1-calibration.csv) to the same arm occurrence, ID, partition, key, use and route in four full positions. None of the 48 observations reached 5 ms. The warm-up and sample sizes differ between protocols.

There were still 521 B and 400 E F1 GETs of at least 5 ms among 65,296 per policy. The E counts were 230 and 170. No matching E coordinate crossed 5 ms in both passes. Only two crossed it under both policies on pass 1 and none on pass 2. In E all 400 were at least 5 ms on the SDK clock itself. With a prior call to the same owner still active at SDK entry, 351 of 46,389 GETs reached 5 ms. Without one, 49 of 18,907 did. These are associations. The SDK interval alone cannot isolate server queueing, ReadIndex or transport time. [Matched IDs](od7-local-177c/tables/f1-matches.csv) · [Concurrent calls](od7-local-177c/tables/same-owner.csv)

#### 177c.3. Drain, trigger accounting and resource cost

B had 238 measured GETs of at least 40 ms, with 146 completed within the issue window and 92 afterwards. E had 0. The short sample missed the in-window pauses. The [last four reaps](od7-local-177c/tables/drain.csv) per block give 128 per policy. Actual primary replies after the cutoff numbered 128 for B and 127 for E. A finished operation can await collection. One example is E 4096 pass 1 block 6 ID 12285. It replied 12,220 ns before cutoff, finished 8,100 ns before cutoff and was reaped 74,629 ns afterwards. All measured IDs remain in the latency and CPU denominators.

Measured drain elapsed times spanned 40.489–42.328 ms in B and 0.668–1.118 ms in E. The three members accumulated 6 and 4 additional ticks. The [CPU table](od7-local-177c/tables/cpu.csv) separates them from pre-cutoff user and system ticks at 100 Hz. One tick per arm is 0.20345 µs/GET. A zero increment does not establish zero work. Member CPU/GET changed by -1.93% to +1.67%. The generator changed by +0.56% to +4.36%. [Total CPU/GET](od7-local-177c/tables/resource-deltas.csv) changed by -1.46% to +1.95%, and GET/s over measured phases including drain by +25.15% to +27.59%. These are descriptive observations.

Across warm-up and measured phases, E recorded 425,984 successful Value calls and B recorded as many skips. Measured E phases recorded 49 successful WINDOW_UPDATE calls and 47 skips. There were 12 of 32 measured E blocks without a WINDOW_UPDATE call, including 6 with no counter movement. [Per-block deltas](od7-local-177c/tables/wu-scope.csv) count triggers and skips. The [SDK](../../../../crates/hydracache-client-hc2/src/grpc_quickack/linux.rs#L168) can arm once for a read containing multiple standalone updates. It also tracks skips for ineligible reads. These counters do not count frames or time an ACK. There is no packet-level attribution for these GETs.

#### 177c.4. Verification and limits

The [independent recount](od7-local-177c/recount.py) matched all 64 rank rows, 128 phases, 80 CPU rows and four pair decisions. All 216 map observations and the 64 measured network windows passed. The configured round trip was 199,936 ns with zero observed class drops. This is not R9. The tightest conservative CPU margin was 710 ns. The longest control interval was 63.486 s against a 150.159 s projection and the 360 s limit. [Space samples](od7-local-177c/tables/resources.csv) cover executable and working volumes and available memory. Discrete samples cannot establish the exact transient peak.

The final read confirmed all eight keys with zero sends. Before each new issue the coordinator rebuilt every earlier summary and checked its bytes, covering a gap in the standalone command's summary check. The locked journal also revalidated all raw exports. We matched 3,474 working files and 18 installed files to local copies. The first packaging attempt encountered the journal lock during replay. The retained partial archive matched the original 143 files. A fresh archive made after replay restored 2,636 files and two empty refusal directories. All 38 other outputs were byte-identical. The independent summary matched after checking and relocating its single absolute source path in memory. Temporary copies were removed after verification. [Recovery record](od7-local-177c/verification.json) · [Local checksums](od7-local-177c/SHA256SUMS).

The [next check](od7-local-177c/NEXT.md) reconciles clean H4′ effects and evidence for the proposed mechanism separately. [Plan §6.1.3я.6](od7-h3-fixture-and-h2-process-plan.md#od7-177c-next) · [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-177c) · [Status](od7-pipeline-status.md#od7-status-177c). No further stand issuance, product edits, threshold changes, qualification, commit or push.

<a id="od7-178"></a>
### 178. H4′ readiness from the archives and the route to R9 and I5

18 December 2026. **Recommendation to the owner.** Accept the clean comparisons for the profiles below. Keep full H4′ acceptance open. C1 at 4 KiB and a qualifying observation of the ACK mechanism in E remain outstanding. The owner can explicitly limit acceptance for the purpose of diagnostic I5 while recording both gaps. No such decision or permission to run I5 is assumed. The [updated plan](od7-h3-fixture-and-h2-process-plan.md#od7-178-next), [hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-178) and [pipeline](od7-pipeline-status.md#od7-status-178) separate these decisions.

#### 178.1. Provenance and clean effects

The offline check verified the [59 ZIP files](od7-local-178/tables/archives.csv) of seven sealed sets and [36 selected inputs](od7-local-178/tables/inputs.csv) against the inner manifests and published copies. The [independent recount](od7-local-178/REVIEW.md) covered the 28 positions of §175d including the recovered B/C1-2, eight A/A and four comparison positions of §§176g–h and eight full positions of §177c. The initial incomplete copy of §175c contributes no extra observations. The twenty local raw inputs used for §§176g–h and 177c matched their [archived bytes](od7-local-178/tables/primary-copies.csv). There are [three server and fixture pairs](od7-local-178/tables/builds.csv). Only §§176g and 176h share a build receipt across these groups.

The clean tests used the fixed owner map, S2, the original order except for the explicit order control, and no request markers. B disables QUICKACK on the same connector on which E requests it for Value and eligible WINDOW_UPDATE reads. Inner A and B label repeats of one policy. Each pair matches the same arm within the same traversal. The first traversal used ABBABAAB and the second BAABABBA. Process order was B then E and E then B for §175d and C4 at 128 B. C4 at 4 KiB started with E then B and reversed to B then E. The order control ran original then cap4 and the reverse, always on E.

| Owner GET profile | Measured GETs per side across two traversals | Schedule to primary reply p99 change in 1A, 1B, 2A, 2B | SDK intervals ≥40 ms | Finding |
|---|---:|---|---:|---|
| Linux, 128 B | 196,608 | −77.42%, −77.52%, −77.32%, −77.24% | 36 → 0 | All 24 primary role and clock contrasts improved at the fixed release rate |
| C1, 128 B | 262,144 | −1.55%, −1.35%, +0.20%, +0.79% | 84 → 0 | The long pauses disappeared. The overall p99 sign reversed |
| Linux, 128 B, original → cap4 | 196,608 | −8.71%, −8.57%, −9.70%, −7.62% | 0 → 0 | The order matters. Retain original for the primary workload |
| Continuous C4, 128 B | 196,608 | −42.72%, −42.48%, −42.88%, −43.00% | 96 → 0 | 4/4 passed |
| Continuous C4, 4 KiB | 196,608 | −49.89%, −50.30%, −56.05%, −51.52% | 142 → 0 | 4/4 passed |

Each percentile uses one population only. Warmup and calibration are separate. The nearest ranks for all owners are 48,661 of 49,152 or 64,881 of 65,536 in C1. The [raw rank checks](od7-local-178/tables/raw-ranks.csv) include both clocks and the leader. All [A/A gates](od7-local-178/tables/aa.csv) passed using `20 × |b − a| ≤ a` in integer nanoseconds, 96/96 for §175d and 48/48 for §176g. Changing the denominator in a sensitivity check changed no decisions. The separate [continuous C4 rule](od7-local-178/tables/contrasts.csv) applies only to the overall schedule p99, `20 × E ≤ 21 × B`. All eight passed with at least 2,287,402 ns to the integer limit. The earlier §160 C4 control compared A with B, both with QUICKACK off.

In C1 the signs on both clocks were −−++ for all owners and F0, −−−− for F1 and −+++ for L2. The inter-process gaps were 36.636 s for B₁ to E₁ and 2,502.213 s for E₂ to B₂. Recovery did not control temporal drift. The [CPU and completion rates](od7-local-178/tables/costs.csv) retain each process, the three members and the four-process total. §175d includes drain CPU, which affects five of the sixteen comparison totals. §§176h and 177c count issue-window CPU separately. At 100 Hz a tick costs 203.45 or 152.59 ns per GET on these populations. C1 generator CPU grew by 6.79–7.96%. In C4 the four-process change ranged from −1.46% to +1.95%, while completions per second including drain grew by 25.15–27.59%. The observer CPU rule does not set a product cost limit.

#### 178.2. Coordinates, overlap and incomplete mechanism evidence

Each B/C1 run contained 42 SDK intervals of at least 40 ms among 131,072 measured GETs. [All 42](od7-local-178/tables/c1-pauses.csv) recur by absolute block, ID within the block and owner, ten on F0, thirteen on F1 and nineteen on L2. All changed arm when the block order reversed. Matching by [arm and occurrence](od7-local-178/tables/c1-logical.csv) instead yields zero common long intervals. The GET response ordinals including warmup match across all four positions at the 42 absolute coordinates. E took 0.392–0.801 and 0.428–0.809 ms there. Neither E run had an SDK interval reaching 25 ms.

Each B had 46 skipped WINDOW_UPDATE triggers and each E had 46 successful calls. Each B had at least one pause and one skip in every measured block and slot combination. Counts agreed in 21/24 combinations. In both B runs the zero-based block and slot pairs (0,2), (3,1) and (7,1) had respectively 1/2, 1/3 and 1/2 pauses per skip count. E had calls in 24/24 combinations and zero pauses. The [counters](od7-local-178/tables/c1-counters.csv) cannot associate a read with one pause or establish ACK transmit time. The [read classifier](../../../../crates/hydracache-client-hc2/src/grpc_quickack/linux.rs#L338) can encounter multiple frames per read. In full E/C4 there were 49 successful calls and 47 skips in 32 measured blocks, twelve with no attempt. Zero attempts alone cannot establish frame absence.

Of the [321 Linux E tail GETs](od7-local-176/tables/residual-321.csv) with no earlier active call to that owner at SDK entry, 181 had a later call to it start before the reply. None was isolated from all calls throughout. The [order control](od7-local-178/tables/facts.json) matched 196,608 original IDs. Prior active calls to that owner fell from 45,312 to 41,425. Among GETs with SDK duration ≥1.2 ms, 93 qualified in both orders, 2,702 only in original and 1,110 only in cap4. For the 2,896 original fifth and later consecutive follower calls, the slow count fell from 1,508 to 50. Neighbours and overlap changed together.

F1 at 4 KiB improved by 33.12–34.36% in C4. All 48 full observations of the twelve short-run control coordinates were below 5 ms. At least 5 ms elapsed from schedule to reply in 521 B and 400 E cases per 65,296. In E this was 351/46,389 with an earlier active F1 call and 49/18,907 without one. All 400 already spent at least 5 ms in the SDK interval, with at most 203,097 ns before it. In 153 cases the F1 WINDOW_UPDATE counters did not move in that block. Using the [§177c matching key (arm, occurrence and ID)](od7-local-178/tables/coordinates.csv) nine B and zero E cases recurred between traversals. By absolute block and ID the counts are 39 and two. The latter is a sensitivity check. Across both sizes, 146 of 238 long B responses completed during issue and 92 during drain. Of 256 results reaped in drain, 255 replied after the cutoff. Neither the server queue nor ReadIndex duration is identifiable from these client intervals.

[§157](#od7-157-history) retains the intervention evidence. In clean Linux the SDK-tail slope against planned k changed from +521.51…+555.44 to −22.28…−9.51 µs per slot. The [§160 poll checks](#od7-160-observations) found the planned neighbour for the 49,140 nonterminal IDs per marked Linux arm, with twelve terminals. All sixteen C/E slopes in §160 and 24 E slopes in §161 passed. [§160](#od7-160-profiles) found 462+7 and 465+6 strict plus possible B cases out of 491. Only [B/Linux in §161](#od7-161-mirror) passed the full mirrored P/I comparison, 24/24 p99 and 4/4 CPU, with 467+6 and 469+4 cases. The short E calibration of 2,048 GETs cannot bound the full E tail. In [§161](#od7-161-plain), E/Linux passed 12/12 SDK-only, 6/12 server with ID linkage and 7/12 combined marking checks. D/E C1 call counts of 18 and 28 cannot prove distinct eligible reads. The later leader mismatch stopped D. The [missing evidence and stop rules](od7-local-178/NEXT.md) remain explicit. No closed attempt or Q05–Q08 is reopened.

#### 178.3. Decision before R9 and I5

The [earlier scope](od7-local-161/PROTOCOL.md#L24) includes C1 and C4 at both sizes. [§174](od7-local-174/PROTOCOL.md#L14) registered C1 only at 128 B. No C1 4 KiB result follows from a C4 test or a future I5 cell. For full coverage the proposed separate controls are clean C1 at 4 KiB and lighter, independently checked observation of B/E Linux and B/D/E C1 at 128 B. Require new registration and separate authority. The [§173 decision](od7-h3-fixture-and-h2-process-plan.md#od7-173-order) keeps the clean effect independent of mechanism admission.

The [source and COMPAT review](od7-local-178/R9-I5.md) found no qualifying exchange. The legacy fixture request carries 0/34 application bytes. Current route admission alone does not bind both authenticated identities to the measured map. The owner already approved 64 application bytes each way. Agree on the diagnostic RPC, identities, version and mixed-generation behaviour, sampling window and loaded profile before implementation. The proposed six-direction rounds yield 10,002 valid samples per state. `member_rtt_qualified=false`. After H4′ acceptance and separate I5 authority, start with six owner GET cells at the nominal 200 µs condition, two sizes and three load points. Use fresh saturation ladders, paired local D1, measured idle and loaded R9 and the persistent log control. Apply `L + 2R + 300 µs` to owner reads with idle R. Never attach future inputs to the old runs.

[Verification and storage](od7-local-178/REVIEW.md) · [Local tables](od7-local-178/README.md) · [Checksums](od7-local-178/SHA256SUMS). No new load, stand access, product edit, qualification, commit or push. The budget, A/A ±5%, ADR-0024, 500 ms read cap and 64 MiB reserve are unchanged. OD-7 remains open.

<a id="od7-179"></a>
### 179. Accepted clean B→E effect and local preparation of R9, 4 KiB C1 and ACK attribution

**Owner decision, 18 December 2026.** The owner accepted the clean B→E effect in the [measured profiles of §178](od7-local-178/tables/contrasts.csv). Linux owner GET at 128 B improved by 77.24–77.52% at p99. C1 at 128 B went from 84 SDK pauses of at least 40 ms to zero, with opposite signs for aggregate p99 across traversals. Continuous C4 improved by 42.48–43.00% at 128 B and 49.89–56.05% at 4 KiB. This decision covers those builds and profiles. Full H4′ acceptance, packet attribution, the C1 size extension and I5 remain open.

[Scope and evidence](od7-local-179/README.md) · [Local checks](od7-local-179/REVIEW.md) · [Input hashes](od7-local-179/tables/inputs.csv). This step issued zero GETs and zero network probes. All counts below refer to archived data, offline contracts or constructed examples.

<a id="od7-179-r9"></a>
#### 179.1 R9 exchange and limits of the model

The [RPC prototype](od7-local-179/R9.md) models a diagnostic operation with enabled peers for positive tests and a disabled peer for the refusal control. The proposal keeps the operation disabled by default on the protected cluster transport. The proposed route is `POST /cluster/diagnostics/rtt/v1`, with cluster wire version 1 and a separate payload version 1. Before warmup all six directed pairs must agree on support. Verify the initiating member and the responding peer independently of the slot numbers carried in the body. Bind both identities to the roster, process generation and build. A disabled or unsupported peer, mixed builds or a missing direction invalidate the window. There is no fallback to the fixture's capabilities exchange. The example uses simulated identity objects. No endpoint or new security credential was installed.

| Constructed phase | Warmup exchanges | Measured IDs | IDs per direction | Pooled p99 in the model |
| --- | ---: | ---: | ---: | ---: |
| Idle | 12 | 10,002 | 1,667 | 205,000 ns |
| Under load | 12 | 10,002 | 1,667 | 305,000 ns |

The [Rust vectors](od7-local-179/tables/r9-vectors.json) agreed byte for byte with every request and response, 20,028 pairs including warmup, 40,056 bodies of 64 bytes each. The [independent decoder](od7-local-179/tables/tester-r9.json) recovered the six directions, ranks 9,902 pooled and 1,651 per direction, background completions and interval balance. All [28 negative cases](od7-local-179/tables/r9-controls.json) were rejected. The synthetic time base, 500 µs spacing and background are accounting fixtures. Neither p99 is a budget input. `member_rtt_qualified=false`.

Before product work the owner must decide the route and COMPAT treatment, peer credentials, version negotiation, mixed deployments, disable behavior, sampling rate, concurrency, timeout, warmup, window and aggregation. Preserve the canonical H3.3 write background pending a decision on matching read windows. Require completion evidence across the probes and verify non-interference with member state. Only measured idle member p99 can supply R. The loaded sample remains separate.

<a id="od7-179-c1"></a>
#### 179.2 Clean C1 at 4 KiB

The [draft](od7-local-179/tables/c1-plan.json) keeps S2, seed 75007, the original 271-partition placement, leader 2, one connection per slot, one outstanding operation in total and explicit sensors off. Release follows completion. The 200 µs network setting supplies no RTT evidence. An isolated test applied 4 KiB to the draft dispatch after configuration validation. The [independent reconstruction](od7-local-179/tables/tester-c1.json) combined historical C1 order with the archived 4 KiB Value and placement controls from C4. All 14 native exports and [208 phase contracts](od7-local-179/tables/c1-phases.csv) matched. This checks planning only. The existing 128 B dispatch, receipt and archive paths still need a separate 4 KiB adapter.

The [14 proposed positions](od7-local-179/tables/c1-roster.csv) span 104 blocks, 100,472 warmup and 1,581,056 measurement GETs including calibration. Two short controls precede four A/A rounds per policy and counterbalanced BE then EB comparisons. The full arm has 65,536 GETs, including 22,020 on F0, 21,768 on F1 and 21,748 on L2. Require all 48 repeatability inequalities before reporting the 24 contrasts. Keep schedule and SDK p99, SDK p99.99 at rank 65,530, both inclusive pause counts, process ticks and drain. The [stop examples](od7-local-179/tables/c1-virtual.json) exercise failed controls, an over-budget drain and a repeatability miss. Real forecasts, measured effects and dispatch authority are absent.

<a id="od7-179-ack"></a>
#### 179.3 ACK attribution at 128 B

The [conditional roster](od7-local-179/tables/ack-roster.csv) covers E and B on Linux and B, D and E on C1. At most 40 positions, 280 blocks, 256,600 warmup and 3,579,904 measurement GETs are proposed. Require short P, full mirrored marking controls within P, then short I and fresh adjacent P/I and I/P only for eligible cells. Keep P as the baseline regardless of order. Use the same six ±5% p99 gates, matched denominators and combined CPU windows through drain. For summed process ticks require `a > 32` and `5 × (b + 32) ≤ 6 × (a − 32)`. The draft uses 100 Hz. Actual frequency and connection generations require explicit receipts.

[Historical checks](od7-local-179/tables/ack-history.json) retain the §161 B/Linux results of 467 strict plus 6 possible and 469 plus 4 among 491 tail IDs. E/Linux passed only 4/6 and 3/6 p99 conditions for full P marking. There is no full E/I result. Require B above 24 strict and E at most 24 strict plus possible in each complete tail. In E require all four absolute slopes at most half the period. For B/C1 require a linked pause of at least 25 ms per full instrumented traversal. For D and E require at least ten qualifying reads per marked I arm, exactly one successful call per qualifying read, zero unresolved links and zero linked pauses at or above 25 ms.

The [scenario](od7-local-179/tables/ack-scenario.json) recovered 49,152 normalized rows from 2,538,241 bytes versus 5,831,356 bytes with repeated keys. The 56.47% reduction concerns this artificial index alone. Capture overhead and packet attribution remain unmeasured. An independent raw-event reader must establish the actual successor, byte coverage, clock intervals and ACK for each ID before any mechanism claim.

<a id="od7-179-review"></a>
#### 179.4 Review, preservation and next step

The first controls exposed impossible event orderings, an abbreviated CPU window, ambiguous poll ties, reuse of a C1 ID across owners and non-integral version or ID fields. The corrected versions passed 45 Python tests, three isolated Rust tests and [23 independent boundary checks](od7-local-179/tables/tester-regression.json). Previous failures, input bytes and corrected outputs were retained. All positive R9 files and both C1 previews matched their respective prior exports. [Local receipt](od7-local-179/verification.json) · [Checksums](od7-local-179/SHA256SUMS).

[§6.1.3я.8](od7-h3-fixture-and-h2-process-plan.md#od7-179-next) proposes a local full-cycle C1 adapter check and reconstruction of the archived ACK evidence, with the R9 decision in parallel. [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-179) · [Pipeline status](od7-pipeline-status.md#od7-status-179). No stand access, product changes, qualification, commit or push. The latency budget, ±5% gate, ADR-0024, 500 ms read cap and 64 MiB reserve remain unchanged. OD-7 stays open.

<a id="od7-180"></a>
### 180. Local 4 KiB C1 adapter, reconstruction of the §161 ACK evidence and the R9 proposal

**18 December 2026.** [Step §6.1.3я.8](od7-h3-fixture-and-h2-process-plan.md#od7-179-next) was completed offline. The clean B→E effect remains accepted within the measured scope of §178. No new GET or RTT probe was sent. The [local record](od7-local-180/README.md) separates the C1 executor model, historical instrumented traffic and proposed R9 arithmetic. Ten §161 ZIPs and three §179 ZIPs were read back and checked against their [recorded hashes](od7-local-180/tables/archives.json).

<a id="od7-180-c1"></a>
#### 180.1 C1 at 4 KiB from configuration through independent replay

The [isolated adapter](od7-local-180/C1.md) binds 4,096 bytes at configuration, before block construction. It checks the original S2 order, all 271 partitions, leader 2, one connection per slot, one operation in flight, release after completion and explicit sensors off. The executor exports binary per-ID receipts with both clocks, endpoints, generation, outcome, Value length and digest. A separate reader reconstructs the schedule, validates the receipt chain, recalculates quantiles, resource requirements and stops. The historical 128 B path is unchanged.

The [full model](od7-local-180/tables/c1-cases.json) covered both calibrations, eight A/A positions and two counterbalanced comparisons. The independent pass checked 14 positions, 104 blocks, 208 phases and 1,681,528 rows, including 100,472 warmup and 1,581,056 measurement rows. All 48 modeled A/A inequalities and 24 contrast calculations matched. The executor supplies the latency differences. None estimates performance on a real 4 KiB C1 path.

The stop cases preserve the last valid prefix. Stopping between phases left 271 warmup rows and no measured row. The A/A fault left B at 0/4 and E at 4/4 with zero contrasts. The [negative CLI cases](od7-local-180/tables/c1-invalid.json) reject 128 B, C4, a digest mismatch, truncation and a missing ID. Independently resealed mutations also tested semantic checks beyond file integrity.

Review found that the first implementation estimated resources from the first phase of each calibration while the reader checked all phases. A shortfall of one byte on the last E phase exposed the difference. The [original](od7-local-180/tables/forecast-before.json) and [corrected](od7-local-180/tables/forecast-after.json) checks cover free space, available memory and both demand peaks. The producer now uses the minima of available resources and maxima of required resources across all 16 phases. The unchanged and stressed inputs now agree with independent replay. Version changes are separately bound to their registrations.

<a id="od7-180-ack"></a>
#### 180.2 B/Linux at 128 B, historical and stricter classifications

The [reconstruction](od7-local-180/ACK.md) rechecked the original capture clocks, actual poll order, connection generation, preceding unacknowledged bytes, the full successor request range and the first covering ACK. The marked arm has 49,152 GETs per traversal. The tail starts after nearest rank 48,661, with no cutoff ties. All 982 ranks and IDs matched the independent calculation. The compact and full normalized streams agreed field by field over 196,608 GETs including controls and 982 tail records.

| Traversal | Strict under both checks | Unresolved | Excluded | Observed successor | Different from plan |
| --- | ---: | ---: | ---: | ---: | ---: |
| [Forward](od7-local-180/tables/ack-forward.json) | 467 | 6 | 18 | 480 | 2 |
| [Reverse](od7-local-180/tables/ack-mirror.json) | 469 | 4 | 18 | 480 | 0 |

Every strict case shares a packet row between the ACK of the earlier reply and the outgoing request of the actual successor. Seven unresolved cases cover multiple prior replies. Three share the successor TLS record. The 18 exclusions in each traversal are 11 terminal requests and seven disjoint carriers. The two order changes are block 1 IDs 7668 and 7669 in the forward traversal.

[Per-ID timings](od7-local-180/tables/ack-ids.csv) retain clock bounds. The table gives nearest-rank medians, in microseconds, of the strict cases only. Each endpoint was ranked separately.

| Traversal | SDK start to final write | Final write to prior ACK | Prior ACK to response prefix TX | Prefix TX to decode |
| --- | ---: | ---: | ---: | ---: |
| Forward | 735.918–738.858 | 5,316.543–5,319.214 | 5.890–6.100 | 18.150–18.250 |
| Reverse | 734.919–738.029 | 5,315.187–5,319.226 | 6.200–6.400 | 18.680–18.820 |

In 935 of 936 strict cases even the lower bound between the final write and the prior ACK exceeds half the SDK latency. Forward block 7 ID 5674 is the exception. Its SDK time was 5,966.033 µs. The write-to-ACK interval was 2,416.371–2,419.041 µs and the TX-to-decode interval was 2,499.160–2,499.240 µs. The latter delay cannot be assigned to the ACK wait. These are [observed separations](od7-local-180/tables/times.json) for the B positive control. They do not measure a counterfactual change under E.

<a id="od7-180-observer"></a>
#### 180.3 C1 frame coverage and observer influence in §161

In full plain C1, B recorded 92 skipped WINDOW_UPDATE calls and 84 SDK pauses at or above 40 ms. D and E recorded 92 successful calls each and no such pause. Skip and pause counts coincided in 42 of 48 B block/slot groups including zeros. These [aggregates](od7-local-180/tables/c1-block-slot.csv) cannot establish a frame-to-GET link.

In the short instrumented D/C1 control, [2,090 reads](od7-local-180/tables/windows-read-index.csv) covered [2,048 marked replies](od7-local-180/tables/windows-responses.csv). There were 2,006 whole-frame reads and 84 pieces across 42 split replies. All three server WINDOW_UPDATE frames preceded the marked intervals. There were zero qualifying reads and zero calls in scope. The next full D/C1 pair [stopped before warmup](od7-local-180/tables/counter-placement-stop.json) with leader 0 instead of 2. C1 attribution remains open.

The [resource audit](od7-local-180/OBSERVATIONS.md) recovered 592 process windows across 148 measured blocks and 19 completed attempts. The original 100 Hz receipts and combined CPU deltas through drain matched. Drain added 34 ticks in 33 windows. No CPU decision changed in the cutoff counterfactual. All 22 full CPU checks passed, including 4/4 P/I B/Linux with 24/24 p99 conditions. Full P marking in E/Linux still passed only 4/6 and 3/6. Smaller offline files alone do not establish neutral observation.

<a id="od7-180-r9"></a>
#### 180.4 Recommended R9 decisions and next step

The [owner proposal](od7-local-180/R9.md) retains 64-byte bodies in both directions. It recommends an opt-in diagnostic route v1, authenticated identities for both peers, separate wire and payload negotiation, agreement in all six directions before warmup and fail-closed handling of mixed builds or generation changes. The proposal does not change COMPAT or add an endpoint.

The old 500 µs scenario spans about 5 s. The existing 30 s loaded window requires at least 15 s of observed overlap. The [proposed grid](od7-local-180/tables/r9-grid.json) schedules 1,667 rounds of six after two excluded warmup rounds per condition. A 2.5 ms global step gives 25.0025 s between planned first and last starts. Use at most one active probe per direction, stop on a busy slot and never replace a failed ID. Keep the 128 B owner-write background at half fresh saturation. Decide separately on matched read windows, clock proofs, timeouts and aggregation. A 32 s warmup-plus-measurement schedule hits the current 100,000-slot ceiling at 3,125 background operations/s. Only measured idle member p99 can supply R.

[§6.1.3я.9](od7-h3-fixture-and-h2-process-plan.md#od7-180-next) proposes a native C1 test path without traffic and a focused review of P marker cost before any full I run. [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-180) · [Pipeline](od7-pipeline-status.md#od7-status-180) · [Checks and caveats](od7-local-180/REVIEW.md) · [Local receipt](od7-local-180/verification.json) · [Checksums](od7-local-180/SHA256SUMS). No stand access, product change, qualification, commit or push. The budget, A/A ±5%, ADR-0024, 500 ms read cap and 64 MiB reserve are unchanged. Full H4′ acceptance, R9 implementation, I5 and OD-7 remain open.

<a id="od7-181"></a>
### 181. Native offline C1 at 4 KiB and server event recording

18 December 2026. [Local evidence](od7-local-181/README.md) · [Acceptance record](od7-local-181/REVIEW.md) · [Machine-readable checks](od7-local-181/verification.json) · [Hashes](od7-local-181/SHA256SUMS).

#### 181.1 Native issue and replay with a simulated SDK

An [isolated S2 test build](od7-local-181/C1.md) passed the size through the fixture, owner plan and actual closed-loop phase and operation code. The GET boundary returns a synthetic Value on a paused Tokio clock. [Build checks](od7-local-181/tables/c1-build.json) tied the archived ELF to the assembly, the 1,040-file input, its lockfile, archived placement and eight Rust support files plus the JSON input. The [128-byte control](od7-local-181/tables/c1-legacy128.json) matched the old plan and Value over one 271-request phase.

[Replay](od7-local-181/tables/c1-replay.json) and a [separate check](od7-local-181/tables/tester-c1.json) covered all 14 positions, 104 blocks and 208 phases. They matched 100,472 warmup and 1,581,056 measurement records to the §180 reference, including identity, route, generation and response. The expected service interval was also checked for every ID. The 48 A/A predicates and 24 comparisons exercise the controller. The mock assigns a 180 µs difference between B and E. These numbers have no evidentiary value for real C1 performance.

The initial 128-byte test rejected relative placeholder paths. The retry used absolute fixture paths. Review found a gate that counted expected phases from the same list being tested and a zero-issue assertion based on a literal. After correction a [seven-phase calibration](od7-local-181/tables/c1-refusals.json) could not start A/A. After warmup failed at ID 7, an attempted transition to measurement left the actual SDK counts at 3/2/3. An end-of-window reserve short by one byte and broken generation or counter continuity were rejected. Four B pairs and only three E pairs could not open the comparison. The independent reader accepted the exact 64 MiB boundary and rejected eight altered cases.

#### 181.2 Historical marker cost by role

Two readers recovered the same 36 p99 comparisons, 384 process windows and 144 measured member/block results from the [six complete E/Linux P attempts](od7-local-181/PROFILE.md) in §161. Policy E and 128-byte replies are fixed. Here A and B denote disabled and enabled sensors inside each attempt. The 589,824 measured GETs include 196,608 with server stamps. Each marked request resolves through its owner slot, generation and correlation to five request events and through its ReadIndex context to the owner and completion records. This check uses process-local intervals. CPU counters describe a process or reactor over a phase.

| Sensors | First / reverse, passes out of six | F0 SDK p99 change, µs | F1 SDK p99 change, µs |
|---|---:|---:|---:|
| SDK | 6 / 6 | +17.490 / +16.379 | −33.709 / −2.440 |
| Server | 2 / 4 | +88.328 / +83.780 | +61.779 / +48.079 |
| Both | 4 / 3 | +56.779 / +48.689 | +65.238 / +84.469 |

[Exact gates](od7-local-181/tables/p-gates.csv) fail on F0 with server-only marking and on F1 with both sensors in both directions. The F1 baseline changes between positions, so subtracting those percentages cannot isolate an SDK interaction. With server events, the follower process tick count and reactor runtime rose in all 32 [adjacent window pairs](od7-local-181/tables/p-pairs.csv). Reactor scheduler wait rose in 17. SDK p99 rose in 30. All placement checks passed, with no sampled thread migrations inside the windows. The most consistent signal is extra work during recording. The receipts cannot assign that cost to a particular lock or attribute a particular GET delay to a scheduler sample.

Of [5,530,850 recorded rows](od7-local-181/tables/p-summary.json), the archived projection retains 3,489,670, with zero reported drops. The difference of 2,041,180 is outside the export. File growth was 576,131,678 bytes across the four marked attempts. Reducing exported bytes cannot recover the CPU already spent on those rows.

#### 181.3 Recorder replay and the cost of first touch

The [recorder experiment](od7-local-181/MARKER.md) preserves the ten exported classes from §161 and separately replays all 16 classes in the complete T05/T06 files from §162. These are sequential, typed, single-writer replays. The timing includes capture work after parsing. The original implementation formats text under a lock. The §162 buffer stores typed rows. The new packed recorder stores bounded words, touches its reserved pages before opening capture and formats after closing. [All 360 output checks](od7-local-181/tables/windows.csv) matched the corresponding input digest. Overflow, unsupported forms, stale epochs and write or flush failures invalidate capture.

The pilot used a fixed sampling stride and a mounted file system. It [showed a worse tail for packed than for §162](od7-local-181/tables/capture-pilot.csv) and remains separate. The main run used a Linux file system and the same deterministic, varying sample position within each group of 32 for all methods in a round. Each of the 24 complete slot/windows supplied three rotations. The [pooled rank](od7-local-181/tables/capture.csv) uses 258,897 samples per method over 2,761,202 input rows repeated three times. The 48 projected windows had one round each and yielded separate p99 values of 2,245 / 1,070 / 91 ns.

| Complete TSV replay | Sample p99 of one capture, ns | Mean capture, ns/row | Mean drain, ns/row | Mean setup, ms/window | Setup + capture + drain, ns/row |
|---|---:|---:|---:|---:|---:|
| Original writer | 2,221 | 185.23 | 0.02 | 0.049 | 185.67 |
| §162 typed rows | 1,005 | 68.47 | 163.80 | 0.053 | 232.73 |
| Packed, pages prepared | 89 | 34.78 | 171.00 | 52.575 | 662.75 |

Moving work outside capture has a significant cost. Allocating and touching the entire capacity for every window made the packed variant the most expensive overall. The comparison includes a fresh setup per replay window. Reuse across real windows still needs verification.

[Matched controls](od7-local-181/tables/first-six.csv) used the same first window for each of the six raw inputs, 689,996 events and three rotations. Packed p99 was 942 ns without page preparation and 88 ns with it. Preparing both buffers yielded 89 ns for §162 and 87 ns for packed. The latter had a lower p99 in 14 of 18 comparisons, tied once and was higher three times. Mean capture was 34.59 and 35.04 ns respectively. This supports moving first touch before recording. It supplies little reason to change encoding for speed. Packed reserves 104,000,000 bytes per process against 128,000,000 for §162. These capacity figures do not measure resident memory. The two control binaries were rebuilt byte for byte from the [variant sources](od7-local-181/tables/recorder-builds.json). The original environment records identify the working copy.

#### 181.4 Decision

Start with the existing §162 buffer. Prepare and reuse it in a diagnostic copy, stop new producers, wait for writers already in flight and check late faults and drain before accepting a receipt. Keep the packed alternative for the lower memory requirement. No client GET latency or application CPU benefit was measured with either change. The [next step](od7-h3-fixture-and-h2-process-plan.md#od7-181-next) keeps all six P gates and combined CPU including drain ahead of I. [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-181) · [Pipeline](od7-pipeline-status.md#od7-status-181).

The accepted §178 B→E effect remains scoped to its measured profiles. Full H4′ acceptance, R9, I5 and the release budget verdict remain open. No remote run, product edit, qualification, commit or push. A/A ±5%, ADR-0024, the 500 ms read cap, latency budget and protected 64 MiB reserve are unchanged.

<a id="od7-182"></a>
### 182. Prepared server recording and a clean 4 KiB C1 build

**Local preparation accepted, 18 December 2026.** The two diagnostic copies used the same pinned 1,040-file S2 input and unchanged lockfile. No cluster or workload was started. This step checked the recorder, replayed archived GETs and verified the C1 plan against a build with the actual SDK. No new p99 or CPU effect was measured. [Evidence index](od7-local-182/README.md) · [Review and failures](od7-local-182/REVIEW.md) · [Verification](od7-local-182/verification.json)

#### 182.1 Prepared P on 128-byte owner GET

The [recorder](od7-local-182/BUFFER.md) prepares and reuses space for one million 128-byte rows per process. Allow 387,145,728 bytes for three row buffers including the separate 1 MiB error allowance per member, plus allocator, runtime and export overhead. This is a capacity estimate. Peak resident memory remains unmeasured.

Closing stops new admissions. Already admitted HC/2 and Raft work can finish in its own epoch. The close receipt requires draining and flushing the TSV. The [file gate controls](od7-local-182/tables/p-file-gate.json) exercised a successful close with work in flight and a timeout. The latter reported loss, suppressed partial export and kept the fault visible on reopening. The [native build](od7-local-182/tables/p-verified.json) passed all eight selected tests and five existing §162 buffer tests. Six separate concurrency checks covered publication order, stale epochs, nested work, OFF, capacity and failure. These were local controls without actual client traffic.

#### 182.2 Replay and limits of the evidence

| Input | Member windows | Available rows | Bytes reproduced | Linked GETs |
|---|---:|---:|---:|---:|
| §162 T05 and T06, raw TSV | 24 | 2,761,202 | 288,237,008 | 98,304 |
| §161 E/Linux, both and server-only in both traversals, projected rows | 48 | 3,489,670 | 371,948,770 | 196,608 |

All [72 windows](od7-local-182/tables/captures.csv) matched their available input bytes across four epochs in each of 18 member streams. The §162 export retained 1,742,570 events for the reader. The original §161 receipts counted 5,530,850 events. The archive omits 2,041,180 events outside its projection. Those bytes cannot be reconstructed or attributed to a loss in the new recorder. The [block reader](od7-local-182/tables/joins.csv) and [independent check](od7-local-182/tables/audit-joins.json) linked all 294,912 historical GETs. The reader validates all observed input shapes before filtering. The join checks five ordered HC/2 stages, identity, owner, ReadIndex context and a successful read.

The [P registration](od7-local-182/tables/p-registration.json) binds the build, controls, fixed map and conditional §179 order. All 40 positions are unissued. There is no I binary in that registration. On the [historical controls](od7-local-182/tables/old-controls.csv) E/Linux still passed only 4/6 and 3/6 p99 gates. The old CPU arithmetic passed 10/10. Neither those results nor the [historical volume estimates](od7-local-182/tables/old-space.csv) qualify the new recorder. The separate close snapshots account for flush work beyond the original combined CPU interval. The new [capture reader](../../../../scripts/imap/od7-h4-prime/local182/native_capture.py) was exercised on a synthetic short ABBA and eleven corruptions. Its additional close data do not exist in the old captures.

#### 182.3 Clean C1 and review findings

The [4 KiB C1 copy](od7-local-182/C1.md) retains the native SDK and the actual preload and GET paths. Both sensor sets are off. Launch and owner attestation refer to the same sibling daemon. Four [local tests](od7-local-182/tables/c1-tests.json) checked the plan, the 271-ID 128-byte control, thirteen rejection groups and binary binding. The [registration](od7-local-182/tables/c1-registration.json) covers 14 positions, 104 blocks and 208 phases. Its 100,472 warmup and 1,581,056 measurement IDs are planned counts only.

Review found two gaps. The original join could accept an incomplete or ambiguous event chain. [The stricter join](../../../../scripts/imap/od7-h4-prime/local182/p_correlate.rs) rejects missing required stages, duplicate dispatches and context reuse. A stop file already present between phases could be missed until the next asynchronous poll. Both copies now check synchronously before entering a phase. P checks again after enabling recording. Its internal setup still relies on asynchronous stop observation. C1 checks immediately before the phase call, after the clock starts. Inspect the first scheduled ID separately during calibration.

The [P audit](od7-local-182/tables/audit-p.json) rejected eight substitutions and the [C1 audit](od7-local-182/tables/audit-c1.json) rejected six. The final Python run passed 18 current and 17 prior tests. Retained attempts include the compiler failure, an invalid policy spelling in a test input, the blocked combined C1 command and the earlier reader failures. The final C1 compilation and restricted plan checks ran separately. [Primary inputs](od7-local-182/tables/inputs.csv) · [Checksums](od7-local-182/SHA256SUMS)

#### 182.4 Decision

Proceed to the [local controller and primary receipt checks](od7-h3-fixture-and-h2-process-plan.md#od7-182-next). Recompute the decision from raw inputs, including per-ID timing, CPU, drain, storage and phase transitions. Preserve failed positions. Fresh measurements require separate authorization. Start P with the five short calibrations. Require all six p99 gates and combined CPU including drain with the 32-tick allowance in both full traversals of a cell before its short I. Keep clean C1 separate with two calibrations, four A/A positions per policy and both reciprocal traversals only after admission. [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-182) · [Pipeline](od7-pipeline-status.md#od7-status-182)

The accepted B→E effect remains scoped to §178. No new ACK inference, H4′ acceptance, R9 decision, I5 result or budget verdict follows. A/A ±5%, ADR-0024, the 500 ms read cap, latency budget and protected 64 MiB free reserve are unchanged. No product edits, external runs, qualification, commit or push.

<a id="od7-183"></a>
### 183. Local P and clean C1 controllers, independent latency and CPU reconstruction

**Accepted for local preparation, 18 December 2026.** The controllers processed archived evidence and explicit test fixtures. No new GETs were issued. Only the §161 reconstruction below describes measured traffic. Neither the new recorder's effect nor a clean 4 KiB B→E effect has been measured. [Evidence index](od7-local-183/README.md) · [Test and review record](od7-local-183/REVIEW.md) · [Verification](od7-local-183/verification.json)

#### 183.1 What the archive establishes

Two readers independently processed the ten §161 P positions with both sensor groups. Within a position the socket policy is constant. A disables recording and B enables it. These arm labels are independent of the B, D and E policy names. The readers verified the sealed inputs, dispatch and completion records, owner and endpoint, expected Value, placement, process identity and clock intervals. They agreed on 60 p99 comparisons, 80 per-role arm totals and all ten CPU decisions. [Inputs](od7-local-183/tables/historical-sources.csv) · [Reconstruction](od7-local-183/tables/historical-cells.csv) · [Independent ranks and IDs](od7-local-183/tables/historical-ranks.csv)

| Policy and generator | First traversal, p99 gates passed | Reverse traversal, p99 gates passed | Combined CPU ticks A/B, first | Combined CPU ticks A/B, reverse |
|---|---:|---:|---:|---:|
| E/Linux | 4/6 | 3/6 | 3001/3093 | 3016/3108 |
| B/Linux | 6/6 | 6/6 | 3029/3125 | 2996/3099 |
| B/C1 | 6/6 | 5/6 | 3999/4125 | 4003/4140 |
| D/C1 | 6/6 | 6/6 | 3975/4142 | 4026/4153 |
| E/C1 | 4/6 | 6/6 | 3992/4198 | 4010/4137 |

Each arm pools individual measurement IDs before selecting rank `n − floor(n/100)` on each clock and population. The sample ends at the primary SDK reply. Its origin is the scheduled time or the SDK start. The check is `20 × |B − A| ≤ A` for positive A. Warmup contributes no samples. Of 1,179,648 measured GETs plus 81,920 warmups, all expected records were accounted for. [All 60 comparisons](od7-local-183/tables/historical-p99.csv) show eight failures, five on F1, two on F0 and one on the aggregate. F1 exceeded the limit on both clocks in both E/Linux traversals. In the reverse traversal aggregate scheduled p99 was 1,303,606 ns versus 1,369,250 ns, just 464 ns over the greatest passing integer. Rounding to displayed milliseconds would conceal that failure.

At the last release, [80 measured blocks](od7-local-183/tables/historical-phases.csv) had 119 GETs outstanding in total, 71 in Linux and 48 in C1. All drained. [Process CPU](od7-local-183/tables/historical-cpu.csv) summed to 73,354 ticks through window end plus 13 during drain, or 73,367 ticks combined. The generator and three members use explicit 100 Hz clocks. Each full position requires `A > 32` and `5 × (B + 32) ≤ 6 × (A − 32)`. All ten passed. Excluding drain happened to change zero historical decisions. The required interval remains `before → after`. The archive lacks complete native TSV streams and separate CPU observations around recorder close. No old position admits a new P or I.

#### 183.2 P on 128-byte owner GET

The [P controller](od7-local-183/P.md) re-reads all five short inputs for full comparisons and computes per-cell volume peaks from observations. A detached success flag or peak is insufficient. The local fixture exercises ABBA, ABBABAAB and BAABABBA, 12,288 and 16,384 measured IDs per full block, both clocks, F0, F1 and all owners. It binds the frozen route, payload, generation, releases, reaps, five ordered server stages, ReadIndex context, the three raw TSV streams and gate receipts. The close interval is shown separately for both arms.

[Model results](od7-local-183/tables/p-positions.csv) cover 15 positions, 100 blocks, 87,340 warmup and 1,200,128 measurement IDs. The marked arms linked 600,064 GETs. All 60 designed p99 checks and ten CPU checks passed on the positive fixture. On each full arm, 1,600 window ticks plus 16 drain ticks give 1,616 combined. Closing adds zero and 16 model ticks on A and B respectively, outside that interval. [Independent observations](od7-local-183/tables/p-independent.json) · [Storage checks](od7-local-183/tables/p-space.json) · [Final local decision](od7-local-183/tables/p-decision.json). These are arithmetic and control-flow tests. They provide no estimate of production latency or resource use.

#### 183.3 Clean 4 KiB C1

The [C1 controller](od7-local-183/C1.md) checked 14 positions, 104 blocks and 208 phases. It bound 100,472 warmup and 1,581,056 measurement IDs to their plans, owner routes, connection generations, full Value, per-slot counters and process observations. Across both calibrations, all 16 phases contributed to the storage forecast. The [positive model](od7-local-183/tables/model-c1.json) exercised 48 A/A thresholds and 24 comparisons across the two reciprocal traversals. The independent computation reproduced all six p99s per full arm and the four process deltas. One full arm contains 312 window ticks plus 60 in drain. [Decision readback](od7-local-183/tables/c1-decisions.csv).

A one-byte shortfall in the final calibration phase prevented A/A. A failed B A/A blocked the remaining B positions and both reciprocal traversals, while E completed its four A/A positions. Stops before warmup, between phases and during first-ID preparation retained 0, 271 and 271 warmup records respectively. All three stopped before measurement. [Negative cases](od7-local-183/tables/c1-stops.json) · [A/A refusal](od7-local-183/tables/c1-aa-blocked.json). The old native capture correctly failed for lack of independent call observations and numerical phase-end storage data. The test-only supplement cannot substitute for those missing observations.

#### 183.4 Review, stop handling and decision

The [local boundary](../../../../scripts/imap/od7-h4-prime/local183/binding.py) verifies the sealed S2 input, lockfile, both diagnostic source overlays, actual ELF hashes and unoptimized test profiles. Network, placement and stop observations used for rehearsal are explicitly modeled. [Ninety cases](od7-local-183/tables/stops.csv) produced two exact-floor completions and 88 refusals or stops. All 90 rejected another claim for the same attempt. An early journal accepted a substituted terminal receipt. The corrected [reader](../../../../scripts/imap/od7-h4-prime/local183/journal.py) reconstructs the result, checkpoint and accepted counts from the ordered events. All [six terminal substitutions](od7-local-183/tables/journal-audit.json) were rejected with unchanged input events.

Other retained failures include the early P route and calibration shortcuts, mutable C1 phase data across reads, inconsistent source outcomes and a mutation counter change between blocks. The final reviewer found no outstanding mandatory local corrections. The combined run passed 30 current tests and 18 §182 regressions. [Independent rejection controls](od7-local-183/tables/negative.json) · [Table provenance](od7-local-183/tables/inputs.csv) · [Checksums](od7-local-183/SHA256SUMS).

Proceed to [§184](od7-h3-fixture-and-h2-process-plan.md#od7-183-next) for native receipt export and separately identified optimized diagnostic builds. Keep real issue closed pending separate authorization. Start P with the five short positions and require both full traversals per cell before short I. Keep clean C1 independent, with two calibrations, four A/A positions per policy and only then both reciprocal passes. [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-183) · [Pipeline](od7-pipeline-status.md#od7-status-183).

The accepted §178 B→E effect remains scoped to its measured profiles. ACK attribution, full H4′ acceptance, R9, I5 and the release budget remain open. No product changes, external runs, qualification, commit or push. The ±5% tolerance, ADR-0024, 500 ms read cap, latency budget and protected 64 MiB free reserve are unchanged.

<a id="od7-184"></a>
### 184. Optimized diagnostic builds and native P and clean C1 receipts

**Accepted for local preparation, 18 December 2026.** The two diagnostic source trees were reproduced from S2. Both exporters ran locally. No daemon or network GET was started. No observation of live quorum placement, ACK behavior, latency or four-process CPU was added. [Evidence index](od7-local-184/README.md) · [Independent checks and review](od7-local-184/REVIEW.md) · [Replay](od7-local-184/REPLAY.md) · [Verification](od7-local-184/verification.json)

#### 184.1 Build identity and limits

The [reconstruction](od7-local-184/tables/sources.json) compared every file in each isolated tree with the sealed 1,040-file input and its recorded changes. P changed ten files and added five. C1 changed five and added five. Both used the same lockfile, Rust 1.94.0, offline Cargo release test builds, optimization level 3 and disabled debug assertions. The diagnostic feature was compiled in both copies. Runtime client and server marks remain off for clean C1.

| Evidence | Final directory | Verified targets | Native tests |
|---|---|---|---:|
| [P](od7-local-184/tables/p-registration.json) | `optimized-03` | Test harness, daemon and Raft tests | 13/13 |
| [Clean C1](od7-local-184/tables/c1-registration.json) | `build-03` | Test harness and daemon | 6/6 |

Five copied ELF files matched their recorded hashes and Cargo profiles. Both main builds used 279 distinct registry packages each. Including the separate Raft test build brings the P union to 290. The [29 position records](od7-local-184/tables/positions.csv) bind the two builds to the sealed order, 271 primaries, term 1, leader slot 2, generations 75001–75003, CPU layout, six network directions, 100 Hz clocks and required storage. These are expectations. Only local controller observations were available.

#### 184.2 P export on 128-byte owner GET

The [P exporter](od7-local-184/P.md) retains the original `run.json`, all three TSV streams, intermediate acknowledgements and CPU boundaries for the issue window, drain and recorder close. An inert export test with one observed process retained 60 bytes per slot. The deliberately mismatched final byte count on slot 2 prevented acceptance. In a separate [file gate test](od7-local-184/tables/p-writer.json), three local recorder processes each retained five lines and 348 bytes, including events outside the GET projection. There were 18 regular acknowledgements. Four additional acknowledgements in the late-writer case showed failure to close and reopen.

The first OFF can have zero TSV bytes. The uncompressed export includes other primary records. The forecast checks use observed sizes at the recorded boundaries. Each of three one-byte deficits failed. The [ten negative controls](od7-local-184/tables/p-export.json) include changes to a completed decision with a recomputed manifest and a numeric replacement for a Boolean. A real peak forecast still needs all five short positions and fresh available space.

#### 184.3 Clean C1 on 4 KiB

All [208 planned phases](od7-local-184/tables/c1-tests.json) matched §182. The diagnostic connection helper retains the submitted generation after successful connection, separately from the negotiated protocol version. Calls are counted before the SDK operation. The reader checks the per-ID binding and the entire 4,096-byte reference. In the [local exporter test](od7-local-184/tables/c1-native.json), prepared responses gave one invocation per slot and three byte matches. A separate failure on slot 2 counted once with no successful Value. The offline source tag excludes these rows from live results.

The [local medians](od7-local-184/tables/c1-local.json) over 31 batches of 1,000 operations were 0.238 ns for the empty loop, 0.345 ns for reading three counters, 16.923 ns for recording a call and 582.598 ns for the first-ID stop check. These are per-iteration batch times with no baseline subtraction. The synchronous stop check runs before the first ID of a phase. The measured maxima across two filesystem snapshots were 20,480 and 4,096 allocated bytes. No continuous high-water observation was made.

#### 184.4 Failure evidence and decision

Review found that a failed ownership check after warmup could discard the warmup before the block was saved. Both copies now preserve it on that error path. [P](od7-local-184/tables/p-warmup.json) retained 271 no-op completions and [C1](od7-local-184/tables/c1-partial.json) retained 271 controlled observations. Neither released a measurement ID. Duplicate writes failed. Earlier unsuccessful and superseded builds remain in the local archive.

[All 29 pre-issue checks](od7-local-184/tables/observations.csv) refused issuance and a second claim. The controller used actual local process, clock, CPU-set and filesystem observations. None could certify missing member, placement or network evidence. All [36 altered records](od7-local-184/tables/controls.json) were rejected. The combined run passed 12 common and six C1 reader tests. The 30 §183 and 18 §182 regressions also passed. Final review accepted the local scope.

Proceed to [§185](od7-h3-fixture-and-h2-process-plan.md#od7-184-next) for a complete position readback. The version 2 C1 native receipt needs its own reader across phases and blocks. Keep the §183 model separate. Verify the complete P calibration path, p99, CPU, drain and resource gates before requesting separate short runs. [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-184) · [Pipeline](od7-pipeline-status.md#od7-status-184) · [Prior archive copies](od7-local-184/tables/replicas.csv) · [Checksums](od7-local-184/SHA256SUMS).

The §178 B→E finding retains its original scope. Full H4′, ACK attribution, R9, I5 and qualification remain open. No product changes, external runs, commit or push. The ±5% tolerance, 500 ms read cap, ADR-0024, latency budget and 64 MiB free reserve remain unchanged.

<a id="od7-185"></a>
### 185. Full position readback before separate P and C1 calibrations

**Accepted for offline readback only.** The [input checks](od7-local-185/tables/inputs184.json) verified 1,012 archived §184 files and the registered builds and order of all 29 positions. Two explicitly labelled format fixtures reuse §183 data. The [ledger](od7-local-185/tables/format-phases.csv) covers 204 blocks, 408 phases, 187,812 warmup and 2,781,184 measured rows. [Arm results](od7-local-185/tables/format-arms.csv) contain 348 p99 values. These times and ticks were inputs to a calculation test. No new GET was issued and none of the seven real calibrations took place.

**P, 128 B.** The [independent recount](od7-local-185/tables/p-independent.json) matched five short ABBA positions and both full traversals, including 180 p99 values. The first OFF had zero growth. All three raw streams retained their non-GET bytes. The 150 gate records contained 450 member acknowledgements. There were 600,064 joined GETs among 6,000,640 TSV lines. Each full arm used 1,600 window ticks and 16 drain ticks in the fixture. Closing cost another 0 or 16 ticks, kept separate. All 60 full latency checks and ten CPU checks passed on these inputs. The earlier inner binding allowed a fixture into the old reader. Explicit fixture scope now prevents that interpretation. The other 945 indexed files retained their hashes. [Negative controls](od7-local-185/tables/p-controls.json) include a substituted calibration, a late close and a missing background row.

The [pre-issue forecast](od7-local-185/tables/p-forecast.json) read only the five short positions and a separately pinned storage sample. All ten projections met their exact limits. Three separate one-byte deficits blocked the corresponding three projections. A stale sample and a changed index were refused. There was no full-position release.

**Clean C1, 4 KiB.** The [independent check](od7-local-185/tables/c1-independent.json) matched 208 phases including all 1,681,528 IDs. Each full fixture arm accumulated 312 window and 60 drain ticks. Of 32 SDK samples at or above 25 ms, 16 reached 40 ms. The positive control passed 48 A/A checks and reproduced 24 contrasts. A [one-byte shortfall](od7-local-185/tables/c1-low.json) in the 16-phase calibration forecast stopped before A/A. The [separate failed series](od7-local-185/tables/c1-stop-aa.json) produced B 0/4, E 4/4 and no contrasts.

**Review and limits.** The [original first-ID check](od7-local-185/REVIEW.md) treated missing observations as zero issuance. The final reader requires explicit empty releases, reaps and attempts, zero activity and SDK calls, and an incomplete primary receipt. It separates S2 membership generations from HC/2 generations, numeric voter IDs from member names and native acknowledgement counters from the model. The [final 21 tests and six byte-identical replays](od7-local-185/tables/c1-verification.json) supersede the earlier 19-test record. A completed task awaiting collection still counts as active. The [six refusal rehearsals](od7-local-185/tables/stop-controls.json) preserved 0/0 or 271/0 and refused duplicate claims.

The [archived §175c control](od7-local-185/tables/s2-summary.json) checked eight historical 128 B blocks, 139,264 IDs, all 271 owner pairs at 25 boundaries, the process and reactor identities, six filters and 1,128 resource samples. The configured delay of 99,968 ns per direction does not measure R9. The P generation in the run file is derived from the slot. New evidence must tie each successful connection to its endpoint and generation.

Proceed to [§186](od7-h3-fixture-and-h2-process-plan.md#od7-185-next) for local integration of independent observations and partial export before seeking permission for [five short P positions and two separate clean C1 calibrations](od7-local-185/PROTOCOL.md). Neither series authorizes a full position. Both full P controls for a cell remain prerequisites for its short I. The accepted §178 finding keeps its original scope. Full H4′, ACK attribution, R9 and I5 remain open. No product change, external run, qualification, commit or push. The ±5% gate, 500 ms read cap, ADR-0024, latency budget and 64 MiB free reserve are unchanged.

<a id="od7-186"></a>
### 186. Binding the controller to observed processes and original receipts

**Accepted locally with issuance closed.** All [seven attempts](od7-local-186/tables/attempts.csv) stopped before warmup. There were no new network GETs, no real calibrations and no new latency or CPU measurements of the product. The order follows the five short P and two clean C1 entries. Each was an independent local exercise. A refused attempt did not grant the next position.

**Inputs and identity.** The [archive check](od7-local-186/tables/inputs.json) covered 1,012 files from §184 and 2,621 from §185. Each exclusive claim bound its ID and specification to two actual ELF hashes, the original native control bytes and the historical S2 reference. The latter covers all 271 primary/backup pairs, three owner pages, leader slot 2, term 1, epoch 3 and the recorded reactor placement. Historical membership generations were 1/1/1. Requested HC/2 generations were 75001/75002/75003. A separate collector stamped the binding and raw inventory hashes. Each branch has an ordered chain of externally sealed inventories. Reopening against the independently retained ledger hash reproduced the seven refusals.

**Local observations.** [28 checkpoints](od7-local-186/tables/checkpoints.csv) covered four idle child processes per attempt, PID and start ticks, affinity, process clocks at 100 Hz, memory, namespace, loopback and filesystem counters. The minimum available memory was 15,816,052,736 bytes. The minimum available filesystem space was 12,055,617,536 bytes. Evidence and persistent files shared a device. Their simultaneous requirements were added, and a one-byte shortfall was detected. These local readings cannot certify active S2 roles, the running binaries, the six shaped directions, stand storage or drain quota.

**Connection evidence.** The [P source audit](od7-local-186/CONNECTION.md) found that the SDK checks the handshake generation. The harness returns a client without publishing that outcome per slot. The run record derives the generation from the slot. Neither historic counters nor the offline C1 example establish connections of a new attempt. A separate format control matched the proposed SDK and socket evidence. Live verification remains blocked.

**Failures and prefixes.** [Ten controls](od7-local-186/tables/stops.csv) exercised both branches before warmup, between phases, at first-ID preparation, on loss of the control directory and during incomplete export. Prior native partials preserved 271/0. Withholding the partial left counts unknown. Each control was read twice and a second claim failed. All [11 altered cases](od7-local-186/tables/mutations.json) were rejected, including a 60-byte P stream with 61 acknowledged bytes. The [format-only prefixes](od7-local-186/tables/prefixes.csv) reproduced ten P projections after five inputs and the C1 projection after all 16 calibration phases. The local capacity exercise used example peaks. Fresh stand observations and short runs are still required.

**Review.** The [independent review](od7-local-186/REVIEW.md) identified two problems. A missing process, memory sample, interface or volume could prevent refusal publication. Missing values are now explicit and interrupted publication can resume without repeating collection. The other issue was delayed hashing of earlier prefix receipts. The controller now pins the expected bytes before advancing and rejects a same-length substitution. All 23 final unit tests passed, including the 19 also covered by the independent tester. Replaying the corrected paths preserved the ledger and prefix results.

Proceed to [§187](od7-h3-fixture-and-h2-process-plan.md#od7-186-next) for a diagnostic P connection witness and independent socket observation before preload. Re-register changed binaries. Preserve the [two separate protocols](od7-local-185/PROTOCOL.md) and require separate authorization for stand work. The accepted §178 finding, ±5% gate, 500 ms read cap, ADR-0024, latency budget and 64 MiB free reserve remain unchanged. Full H4′, ACK attribution, R9 and I5 remain open. No product edits, external runs, qualification, commit or push.

<a id="od7-188"></a>
### 188. Registered member RTT v1 and local preparation of the six diagnostic I5 cells

**21 December 2026. Owner decision and change of order.** The owner approved the [post-§186 reassessment](od7-local-188/README.md) and the [§180.4 design](od7-local-180/R9.md) for local implementation. The accepted §178 B→E effect suffices for the diagnostic I5 path with two explicit gaps in full H4′ acceptance. Clean C1 at 4 KiB and admissible ACK attribution in E are still outstanding. [§187](od7-h3-fixture-and-h2-process-plan.md#od7-186-next) remains reserved for the P connection witness. It no longer gates local I5 preparation. The I5 fixture still needs its own actual connection, roster and authority evidence. No stand deployment or qualification was authorized.

#### 188.1 Why the order changed

Replaying 12 archives from §§176g–h gave 96 measured blocks, 1,179,648 GETs and 48 matching p99s. In §176h the old fifth-and-later follower cohort fell from 1,508 to 50 SDK calls of at least 1.2 ms. Its reduction was 96.68%. It supplied 91.58% of the net reduction in counts. The measured schedule p99 reduction was 7.62–9.70%. The [queue model](od7-local-188/tables/model_check.csv) with separate first replies and subsequent response spacing still understated original p99 by 11.35% at the historical rate. [Utilization scenarios](od7-local-188/tables/model_grid.csv) motivate early measurement of util_80. They cannot establish a budget failure or a requirement to move I7 into 0.75.

In held-out original blocks of §176h, setting just the selected ±2 ms window latencies to zero while preserving all ranks and all other IDs saved [39.026–44.247 µs](od7-local-188/tables/window_sensitivity.csv). Queue effects on later requests are outside that calculation. The [proposed phase intervention](od7-local-188/HEALTH.md) retains the 750 ms period, fresh readiness and original order. No sampler setting changed. [Budget scenarios](od7-local-188/tables/budget.csv) use hypothetical L and R only.

#### 188.2 Transport and admission

The [optional v1 route](../../../../crates/hydracache-server/src/od7_rtt.rs) runs on the [cluster listener](../../../../crates/hydracache-server/src/grid_host.rs) in an explicitly registered diagnostic build. [COMPAT](../../../COMPAT.md) records the route and version rules. The two peers verify the certificate chain and registered leaf identity, the client verifies the receiver name, and both check the registration digest, build, node and generation. Without a diagnostic registration the ordinary routes retain their previous configuration. A live local grid check exercised all six directions on three ServerRuntime members with TLS and Raft, a normal management request, refusal of a token without the required client identity, plaintext refusal under opt-in and quorum status. This small integration check is separate from the long local transport control.

The [window controller](../../../../crates/hydracache-server/src/od7_r9_window.rs) separates a six-direction check, twelve excluded warmup exchanges and a measured run. Each measured phase has 1,667 rounds, 2.5 ms global spacing, 15 ms per direction and a 100 ms response deadline. An occupied direction stops admission. Already admitted outcomes drain without extending their deadlines. The [independent reader](../../../../scripts/imap/od7-h4-prime/local188/r9.py) verifies both 64-byte bodies, the binding of every phase, all IDs, actual starts and complete replies, scheduled lag, direction counts and ranks. Pooled rank is 9,902 and direction rank is 1,651.

| Local attempt | Idle | Load flag | Disposition |
|---|---:|---:|---|
| 02 | 10,002 | 4,073 | At the scheduled release of 4,073 on 2→1 the previous reply, ID 4,067, was 307,378 ns late for reuse. The prefix was retained. No replacement ID |
| 03 | 10,002 | 10,002 | Completed before the per-phase registration digest was added |
| 04 | 10,002 | 10,002 | Final bound control. Both phases independently replayed |
| 05 | 10,002 | 10,002 | Second bound control. Disabled preflight issued zero IDs |

The [two final controls](od7-local-188/tables/transport.csv) used three local TLS identities on one process clock. The second wire flag exercised the loaded format. There was no simultaneous measured IMap background, emulated network condition or paired D1. No p99 here supplies a release RTT. The separate constructed background control checked warmup, the 30 s interval, the observed probe span, its five parts, inflight capacity and drain. The required measured write anchor, matched read windows and observer-cost controls remain open.

#### 188.3 I5 and independent review

The [owner fixture](../../../../crates/hydracache-server/tests/support/imap_od7_i5.rs) provides separate saturation ladders, closed C1 and the Linux absolute timer for paced points. The [native control](od7-local-188/tables/i5.csv) paired known ladders with 606 scripted operations, including 404 Linux absolute deadlines. Both closed cells peaked at one. The [cell reader](../../../../scripts/imap/od7-h4-prime/local188/i5_cells.py) checked the controlled ladders, schedule, placement, timing and full outcomes. In the separate constructed 10,000-ID cells, integer margins were +1, 0, −1, −1, 0 and +1 ns. Duplicate IDs and missing loaded evidence suppressed the affected comparisons. The combined local transport and timer readback kept all six real budgets and verdicts null. No live I5 owner GET was issued.

[Review and fixes](od7-local-188/REVIEW.md) covered revocation after the last reply, disk stop during preload, attachment of a foreign registration, warmup overlap, excessive background concurrency, impossible ticket timing and ladder substitution. Withdrawing admission at second 28 invalidated a window even with all 10,002 replies. The preload control retained one confirmed PUT and issued no GET. Swapping the two final bindings invalidated all six copied files. The [verification record](od7-local-188/verification.json) includes the independently checked executable hashes. The ordinary library suite passed 166 tests. The diagnostic suite passed 178 with the long transport test executed separately. Two previous wire controls, six native I5 tests, fourteen Python tests and targeted Clippy with warnings denied passed. [Replay and storage](od7-local-188/REPLAY.md) · [Checksums](od7-local-188/SHA256SUMS).

**Next local step.** [§189](od7-h3-fixture-and-h2-process-plan.md#od7-188-next) joins the three processes, their clocks and actual background completions to the registered measurement and paired observations. Stand work requires separate authority. [Updated hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-188) · [Pipeline status](od7-pipeline-status.md#od7-status-188). The ±5% A/A gate, 500 ms read cap, ADR-0024, budget and 64 MiB free reserve are unchanged. OD-7 remains open. No external experiment, qualification, commit or push.

<a id="od7-189"></a>
### 189. Three local participants, real IMap traffic and six I5 observations

**21 December 2026. Local observations accepted with failed admission.** [Protocol and replay](od7-local-189/REPLAY.md) · [Results](od7-local-189/README.md) · [Independent review](od7-local-189/REVIEW.md) · [Checksums](od7-local-189/SHA256SUMS). The three-process check exercised the actual [participant worker](../../../../crates/hydracache-server/src/od7_worker189.rs), [S2 fixture](../../../../crates/hydracache-server/tests/support/od7_grid189.rs) and [IMap controller](../../../../crates/hydracache-server/tests/support/imap_od7_local189.rs). The local diagnostic path requires an explicit registration on loopback. No external traffic or qualification was authorized.

#### 189.1 Evidence and native I5

The fixture bound three distinct PIDs and leaf identities to the listening endpoints, registration, term 1, epoch 3, leader slot 2 and the pinned 271-pair map. The six directed probes passed the per-process preflight barrier before the excluded warmup. [Independent replay](../../../../scripts/imap/od7-h4-prime/local189/read_grid.py) checked the monotonic bridges, message bodies, IDs and rank 9,902 of 10,002 pooled observations and 1,651 of 1,667 in each direction. The [four no-IMap windows](od7-local-189/tables/r9.csv) had p99 values of 1.060, 1.020, 1.043 and 1.116 ms. Run 04 overlapped the preceding separate disk probe by 38.504 s, covering its no-IMap window and part of the first ladder. Run 05 had no concurrent disk probe but shared the machine with offline processing. None supplies an admitted R.

The [native cells](od7-local-189/tables/cells.csv) used real owner GET, seed 75007, E, 271 preload confirmations per phase, two fresh ladders and the absolute Linux timer for four paced cells. All 60,000 IDs in 04 were independently recounted. The p99 rank is 9,900 from the schedule to the primary reply. Throughput and the drain use full completions.

| Registration and size | Saturation, ops/s | C1 p99, ms | 50% p99, ms | 80% p99, ms |
|---|---:|---:|---:|---:|
| 04 · 128 B | 1,960.90 | 2.130 | 29.000 | 54.147 |
| 04 · 4 KiB | 1,684.94 | 2.456 | 7.683 | 12.629 |
| 05 · 4 KiB, independent run | 1,960.24 | 2.161 | 7.362 | 42.993 |

Run 05 rebuilt its own ladder and three cells. Its changed offered rates preclude attributing the difference to a controller change. Pairing used the [offline importer](../../../../scripts/imap/od7-h4-prime/local189/join.py), per-run manifests, machine and boot hashes, persistent journal device, reserve samples and post-run sync_data timings. D1 retained 150,000 measured candidate GETs per cell. All six failed their 0.74 A/A admission. The three 10,000-write journal probes following 03, 04 and 05 had p99 of 68.718, 16.522 and 2.846 ms. Their coefficient in owner read is zero. No arithmetic verdict was issued.

#### 189.2 Loaded exchanges and stop conditions

| Run and background | R9 confirmed | Outcome |
|---|---:|---|
| 02 / 03 · 128 B owner PUT/DELETE at half fresh saturation | 168 / 997 | Direction busy. All 410 / 631 admitted mutations settled. |
| 04 · 128 B C1 / 50% | 10,002 / 10,002 | R9 p99 0.776 / 1.056 ms. Paired GET p99 moved −8.64% / −39.88%. |
| 04 · 128 B 80% | 8,197 | The OFF control issued one late ID. Version 2 still issued ON. Its diagnostic prefix grew from 3 to 394 active operations. |
| 05 · 4 KiB C1 / 50% | 10,002 / 10,002 | R9 p99 0.841 / 1.106 ms. Paired GET p99 moved +4.45% / −20.85%. |
| 05 · 4 KiB 80% | 6,896 | OFF accounting passed. ON stopped with a busy direction. Active operations grew from 2 to 65 over the measured prefix. |

[Paired comparisons](od7-local-189/tables/pairs.csv) use separate 2 + 30 s windows. Only one of four complete pairs fell within ±5%. These one-way checks cannot establish negligible probe cost. The [window calculations](od7-local-189/tables/windows.csv) retain the full interval, actual probe span, five subdivisions and queue balance. The [load reader](../../../../scripts/imap/od7-h4-prime/local189/read_load.py) isolates interrupted prefixes and drains. The two read registrations have no successful canonical write window. No failed window was replaced across registrations.

**Changed hypothesis.** The [first four late predecessors](od7-local-189/tables/late.csv) targeted slot 1. Run 05 rules out a fixed slot-1 explanation. ID 6890 from 1 to 0 combined 1.275 ms issue lag and 13.883 ms RTT, exceeding the next scheduled opportunity by 157,957 ns. ID 6892 from 2 to 0 was 40,393 ns late but its sender was already disabled. At the first missed deadline 64 GETs remained outstanding, including 56 on the two followers. Receiver delay, scheduling and storage are still confounded. A sender can miss a slot with an RTT below 15 ms. The stop after a late exchange is established. The cause of the slowdown is open.

#### 189.3 Controls and disposition

The [independent stop audit](../../../../scripts/imap/od7-h4-prime/local189/audit_stop.py) found asynchronous cancellation. Additional IDs were issued after the first sender's finish stamp in 02 and 03. That stamp precedes publication of the stop signal. The generic disk-stop label cannot identify this cause. Recorded free space never approached the 64 MiB limit. Two explicit cancellation controls preserved 523 and 524 replies. The first wrapper returned 1 despite a zero test exit. The second returned zero and all six extracted archives matched their original files.

Run 04 lacked local consensus indexes and its paced background clocks had small offsets. Version 3 checked disk availability before startup, gated further issuance on accounting, used a common clock and read the management dashboard. In 05 all three ON boundaries aligned exactly. All 45 observations had equal committed and applied indexes. Closed read windows had stable boundary indexes. The final interrupted window lacks an end snapshot. These observations cannot establish bytewise application invariance. A final regression requires C1 completion through the cutoff even when reaping is late. [Verification](od7-local-189/verification.json) includes the negative controls.

**Decision.** Preserve the failed canonical write and both 80% stops. Withhold all six budgets, R10 and any release inference. [§190](od7-h3-fixture-and-h2-process-plan.md#od7-189-next) isolates sender, receiver and cancellation times before another full series. [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-189) · [Status](od7-pipeline-status.md#od7-status-189). No changes to the ±5% gate, ADR-0024, 500 ms read cap or budget. No external run, qualification, commit or push.

<a id="od7-190"></a>
### 190. R9 stop propagation, a complete write window and failed OFF repeatability

**21 December 2026. Local decision.** Accept the stop controls and the complete write observation. Withhold the reciprocal comparison. Only two of four C1 OFF pairs met ±5%, and none of the six D1 cells passed its own p99 control. No observer cost, qualified L or R, I5 budget or release result follows. [Evidence](od7-local-190/verification.json) · [Replay](od7-local-190/REPLAY.md) · [Independent review](od7-local-190/REVIEW.md).

#### 190.1 Archived misses and controlled cancellation

The [independent reader](../../../../scripts/imap/od7-h4-prime/local190/late.py) verified 525 files from §189. RTT alone exceeded the 15 ms direction interval for 161, 989 and 990. For 8190, 6890 and 6892 the issue lag was necessary to explain the miss. ID 6892 ended with its sender disabled. It cannot establish a second independent stop. Two slow incoming directions shared a receiver in several cases, but the receiver changed from slot 1 to 0. At the first missed deadlines in 04 and 05, 394 and 64 GETs were inside the SDK, against 13 and 3 at matching elapsed times in the separate OFF windows. The earlier 04 OFF failed accounting. Those observations cannot price R9.

With explicit local instrumentation the [worker](../../../../crates/hydracache-server/src/od7_worker189.rs) signals detection before draining previously issued requests. The [bounded trace](../../../../crates/hydracache-server/src/od7_rtt/local190.rs) joins both ends by run, direction and ID. Separate processes observed a shared marker on the same monotonic clock. The reader checks the publication interval, clock uncertainty, last admission, local observation and final completion. The test held only the response to 161. Both runs prevented 167. In 02 the observed hold was 22.940 ms and the RTT was 23.415 ms. Publication preceded completion of 161. In 03 a zero-capacity receipt write produced WriteZero with real free space available. This tests the monitor failure path without exhausting the volume.

| Attempt | Cause | R9 replies | GET replies | R9 / GET starts after publication and before local observation |
|---|---|---:|---:|---:|
| 01 | held 161 | 169 | 1,477 | 2 / 1 |
| 02 | repeated hold | 167 | 1,478 | 0 / 2 |
| 03 | monitor failure | 172 | 1,478 | 2 / 0 |

No further issuance was observed after each participant's own stop boundary. Publication alone did not stop every process immediately. All accepted calls drained. The three commit and applied indexes remained at 277 and the 271 sampled keys and values matched before and after each read control, including 04. This checks the recorded sample only.

#### 190.2 Two complete R9 windows

Three processes ran on local Linux loopback with 100 µs configured per direction for member traffic. Each independent registration yielded 10,002 measured replies across six directions after 18 preparatory exchanges. Neither full window missed a direction deadline. The [per-ID decomposition](../../../../scripts/imap/od7-h4-prime/local190/attribution.py) uses the 101 ranks starting at 9,902, including the p99 observation.

| Attempt | IMap background | R9 p99 | More than half before handler entry | More than half in handler | Slowest ID, RTT |
|---|---|---:|---:|---:|---|
| 04 | 300 owner GET/s, 128 B | 714,268 ns | 71/101 | 0/101 | 6002, 4.841 ms |
| 05 | 50% fresh write saturation, 128 B | 3,069,078 ns | 96/101 | 0/101 | 8760, 6.481 ms |

In 04 all 9,600 GETs completed including 600 during warmup. In 05 the target was 93.668 operations/s. There were 186 warmup completions, 2,810 in 30 seconds and two after close. Two were active at both boundaries. Each member advanced commit and applied from 5,458 to 8,456, exactly 2,998 acknowledged writes. The write check establishes index progress and replies. The read controls separately verify sampled state.

For the two slowest IDs, 4.441 and 6.078 ms elapsed from HTTP call to handler entry. This includes client work, transport, TLS, parsing and scheduling. The return interval includes tracing, response delivery and client wake-up. The controlled hold validates sensitivity. The natural §189 misses did not recur here and their cause remains unresolved. The separate 10,000-sample 4 KiB sync probe on the same journal device and boot began 11.851 s after 05. Its p50, p99 and maximum were 1.326, 40.719 and 322.694 ms. It cannot attribute a concurrent delay.

#### 190.3 Reproducibility gates

Attempt 06 failed before the first window because the controller looked under the arm for a shared journal. Attempt 07 used the registration directory. The [reader](../../../../scripts/imap/od7-h4-prime/local190/aa.py) and independent review reproduced all eight p99 values. One registration and one key plan covered 221,113 closed 128 B GETs with R9 off. Of these, 207,385 completed in the eight 30 s windows following 2 s warmup. Each arm drained one final request. Each used the nearest rank of primary reply minus scheduled time for completions in [2, 32) seconds.

| Pair | A p99, ns | B p99, ns | B/A change | Within ±5% |
|---|---:|---:|---:|---|
| 1 | 1,671,549 | 2,553,953 | +52.79% | no |
| 2 | 1,840,157 | 2,050,119 | +11.41% | no |
| 3 | 1,937,828 | 2,005,549 | +3.49% | yes |
| 4 | 2,021,368 | 2,040,285 | +0.94% | yes |

[Post-run breakdown](od7-local-190/dispersion.json) places 215 of 246 upper ranks of 1B in seconds [12, 18) of the scored window. The two followers served 138,518 of 207,385 completions and 2,007 of 2,078 upper ranks. No upper-rank row spent most of its latency before SDK entry. These are associations. All observations remain in the gate.

D1 ran separately before the network experiments. The two pinned binaries on CPU 7 produced 150 sequential processes with six A/A and six A/B pairs per cell plus calibration. The p99 ratio intervals failed the 0.74 repeatability requirement of 0.97–1.03 in all six cells. Across the paced controls, pre-dispatch delay exceeded dispatch time in 11,955 of 12,048 upper rows. C1 also failed despite having no such lag by definition. [Candidate ranks and limitations](od7-local-190/README.md).

#### 190.4 Verification and next action

After review, replay checks complete write accounting, exact index change, disk monitor coverage and clock uncertainty. The isolated archive replay matched 341 primary files and 648 D1 entries. Optimized I5 and library filters passed 8 and 14 tests respectively, with one ignored in each. Python passed 5 archive, 5 D1 and 6 replay tests. The default binary check passed. Strict Clippy stopped on the eight-argument function at grid_host.rs line 721, unchanged since §189. Repeating with only that lint allowed passed. The archive retains all failures.

[§191](od7-h3-fixture-and-h2-process-plan.md#od7-190-next) starts with phase and role analysis, then a controlled placement check. Require 4/4 OFF pairs before reciprocal measurements. Preserve R11, the 100,000-slot cap, 15 ms direction interval, 100 ms RPC limit, 64 MiB reserve, ADR-0024, 500 ms read cap and budget. [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-190) · [Status](od7-pipeline-status.md#od7-status-190). No external experiment, qualification, commit or push.

<a id="od7-191"></a>
### 191. C1 role crossover, thread placement and D1 scheduling controls

**21 December 2026. Local decision.** The latency advantage followed the leader in both directions. The original C1 spike affected all slots inside the SDK interval, even on the same IDs. The experiment identifies a role effect on individual slots. It does not identify a unique cause of the shared slowdown. Neither grid pinning nor a different guest CPU earned a deployment recommendation. [Results](od7-local-191/README.md) · [Tables](od7-local-191/tables.md) · [Review](od7-local-191/REVIEW.md) · [Evidence](od7-local-191/verification.json).

#### 191.1 What changed inside the failed §190 pairs

The [archive reader](../../../../scripts/imap/od7-h4-prime/local191/archive_analysis.py) verified the 88 original files of attempt 07, both binary identities and all eight C1 p99 ranks over 207,385 scored completions. Reweighting each arm to its partner's slot shares moved neither failed pair's p99 by even one nanosecond. On matching scored IDs the shifts persist.

| Pair | Shared IDs | Scheduled to reply p99, ms | SDK start to reply p99, ms |
|---|---:|---:|---:|
| 1 | 24,590 | 1.679 → 2.554 | 1.602 → 2.443 |
| 2 | 25,969 | 1.840 → 2.050 | 1.759 → 1.959 |

During seconds [12, 18) of 1B the completion rate fell to 605.3/s from 849.5–888.0/s in the other fifths. The SDK was occupied for 93.91% of this segment versus 94.19–94.36% elsewhere. Within the segment the three slot p99s were 5.057, 5.983 and 2.860 ms. The leader also slowed. All 2,078 upper-rank observations across the eight arms spent over half their time inside the SDK call. There was no overlapping SDK work in C1. The p99 by successive position in a run to one follower was 2.868, 2.737, 2.633 and 2.603 ms for positions 1, 2, 3 and 4+ in 1B. The corresponding 2B sequence was 2.178, 2.157, 2.196 and 2.356 ms. The data reject a composition-only explanation and a consistent increase with run length. They leave the client runtime, transport and remote work inside a single interval.

#### 191.2 Controlled changes in role and guest CPU placement

[Protocol](od7-local-191/design.md) · [Observer](../../../../scripts/imap/od7-h4-prime/local191/observe.py) · [Independent replay](../../../../scripts/imap/od7-h4-prime/local191/role.py). Fresh loopback registrations used ABCDDCBA order. A kept inherited masks without periodic collection. B added 100 ms task samples. C additionally pinned each slot's grid thread group to guest CPUs 2, 3 and 4. D moved only the first campaign from slot 2 to 0 under the same placement. The local Linux diagnostic branch in [grid_host.rs](../../../../crates/hydracache-server/src/grid_host.rs) runs only after the registered S2 loopback barrier. The default campaign and R11 reference stayed intact. The original owner projection and the actual role digest are separate. Netem retained 100 µs per direction on member traffic. Each window used one outstanding 128 B owner GET, seed 75007, two seconds of warmup and 30 seconds scored by completion. Closed-loop throughput is an outcome. No R9 probes were issued.

The first sequence ended task sampling 6.7–68.3 ms before close in its six observed windows. Keep its GET distributions for description only. The repeat added a terminal sample with the same test and server binaries. In 15 the last of 27,352 successful GETs finished at 31,999,986,980 ns. The coordinator reaped at 32,000,005,054 ns. It correctly refused to infer full coverage from a late reap. Position 16 was withheld. A separate B then A control was registered as 17 and 18. Neither original eight-arm sequence qualifies as a whole. Both reciprocal C→D comparisons in 11–14 precede the stop. Any contrast across the stop is descriptive only.

| C→D on matching IDs | Shared IDs | Slot 0 becomes leader | Slot 1 stays follower | Slot 2 becomes follower | Overall p99 | Full-window rate |
|---|---:|---:|---:|---:|---:|---:|
| 11→12 | 25,433 | −32.79% | +1.56% | +53.03% | +1.46% | +0.14% |
| 14→13 | 25,738 | −29.11% | +8.66% | +53.53% | +5.47% | −0.66% |

The second comparison ran D first. Dividing slot ratios by the ratio of the unchanged follower gives −33.82% and −34.76% for slot 0, +50.67% and +41.30% for slot 2. This is consistent with extra follower work. The experiment cannot assign a duration to forwarding or ReadIndex. Independent review reproduced all 32 overall and per-slot p99 ranks across the 209,307 scored completions in 09–14 and 17–18. Each accepted observation had a stable index within its own window, matching readbacks across 271 keys and no recorded netem drops.

Two grid TIDs per member shared one truncated name. Pinning the group eliminated observed changes in last CPU between samples. The pinned grid groups incurred 1,056–1,102 involuntary switches per window of complete observation bins versus 20 and 27 under inherited masks. Pinning changed matched p99 by −1.77% in 10→11. The +10.83% difference in 17→14 crosses the interruption and cannot establish a reverse effect. Sampling changed matched p99 by +2.45% in 09→10 and +9.17% in 18→17. The observer remains a potential confounder.

[Task counters](../../../../scripts/imap/od7-h4-prime/local191/counters.py) distinguish bins overlapping a slow SDK call from bins containing a slow reply. For pinned groups the involuntary switch rates in overlapping bins ranged from 35.62 to 38.81/s versus 35.16 to 35.72/s elsewhere. Client rates changed direction. The guest reported schedstats disabled despite nonzero raw deltas. A 100 ms sample cannot assign runnable wait to a specific GET. In 13 an 83.215 ms sampling traversal overlapped the slowest GET, 12.004 ms. [Sensitivity analysis](../../../../scripts/imap/od7-h4-prime/local191/sensitivity.py) excluding those 35 calls moves p99 from 2.160 to 2.146 ms. This association has no demonstrated causal direction. All rows remain in the main calculation.

#### 191.3 D1 placement and scheduling

The initial [D1 replay](../../../../scripts/imap/od7-h4-prime/local191/d1_compare.py) covers 150 sequential processes under the prior protocol and 48 additional diagnostic arms. D1 ended before the C1 experiment. The binaries matched §190. Each candidate rank covers 150,000 measured GETs. None of the six p99 A/A intervals fit 0.97–1.03. Earlier setup attempts failed before the measured child started. The CPU counter reconciliation allows two microseconds for rounding when differencing cumulative user and system counters. The paired admission thresholds are unchanged.

| Payload | Cell | Candidate p99, ns | CPU 6 / CPU 7 p99 on B74, both orders | Polling / no polling on CPU 7 |
|---|---|---:|---|---|
| 128 B | C1 | 356 | 1.147 / 0.898 | 0.990 / 1.012 |
| 128 B | util 50 | 138,156 | 0.142 / 164.261 | 33.173 / 1.263 |
| 128 B | util 80 | 527,558 | 2.179 / 5.961 | 19.234 / 1.014 |
| 4 KiB | C1 | 575 | 0.904 / 1.104 | 1.123 / 0.979 |
| 4 KiB | util 50 | 437,652 | 1.228 / 0.427 | 0.139 / 0.213 |
| 4 KiB | util 80 | 595,565 | 0.459 / 6.403 | 11.480 / 1.011 |

In 12,027 of 12,048 upper paced A/A observations the pre-dispatch delay exceeded dispatch time. C1 excludes that lag by definition and still failed. The median whole-process involuntary switch count was higher among the three slower arms in only two cells. Moving to CPU 6 reversed direction between orders in five cells. Both 128 B util 80 controls worsened without a change in involuntary switches. The poller also perturbed paced results. A process counter covering startup, warmup and export cannot locate an individual GET preemption. Of the 150 main processes, 96 recorded no involuntary switches. The guest supplied no evidence of exclusive physical cores, host SMT contention or frequency changes. L remains unavailable.

**Order correction.** The initial D1 controller and reader both reversed a palindrome, leaving all 12 short blocks in ABBA. The original D1 summary describes the intended alternation. The actual sequence above supersedes that description. A [separately registered supplement](../../../../scripts/imap/od7-h4-prime/local191/d1_supplement_review.py) ran the six missing BAAB blocks on the same boot, binaries and fixed rates. Its 24 processes ran after C1. The original 1,059 entries and 122 supplemental entries were verified. Review recomputed 1.2 million raw rows from the 48 relevant arms. Among the repeated controls only polling at 128 B util 50 increased p99 in all four pairs, by factors of 33.173, 1.263, 1.320 and 2.875. The CPU 6 versus 7 ratios for 4 KiB C1 were 1.166 and 1.151 in BAAB after opposite directions in ABBA. Time and order remain confounded between series.

#### 191.4 Tests and decision

The [isolated replay](od7-local-191/REPLAY.md) reproduced the historical and supplemental tables, counter groups and sensitivity results. Python passed 5 archive, 5 C1, 3 grid, 5 D1 and 3 supplement tests. Optimized I5 and library filters passed 8 and 14 tests with one ignored in each. The ordinary binary check passed. Clippy used the existing too-many-arguments exception. Full-file rustfmt found existing differences in grid_host.rs outside the sole changed hunk. Both fixture files passed formatting. All failures are retained.

[§192](od7-h3-fixture-and-h2-process-plan.md#od7-191-next) starts with common-time effects and D1 backlog recovery. [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-191) · [Status](od7-pipeline-status.md#od7-status-191). Require a fresh four-pair ±5% A/A gate before OFF/ON. No qualified L or R, I5 budget, external experiment, qualification, commit or push. R11, the read cap, ADR-0024 and the latency budget are unchanged.

<a id="od7-192"></a>
### 192. Shared slow intervals, ReadIndex and D1 backlog

**21 December 2026 · offline review of [§191](#od7-191).** Three slots slowed in the same seconds. Earlier marked reads show a substantial follower path through ReadIndex, but cannot assign the common slowdown in the later unmarked runs. In scheduled D1 the dominant delay was already present when the preceding operation ended. These results explain different parts of the observed tails. They do not identify a single physical stall.

[Results](od7-local-192/README.md) · [Machine-readable tables](od7-local-192/verification.json) · [Replay and review](od7-local-192/REPLAY.md) · [Next experiment](od7-local-192/EXPERIMENT.md) · [Checksums](od7-local-192/SHA256SUMS)

#### 192.1 Common time in serial C1

The [reader](../../../../scripts/imap/od7-h4-prime/local192/verify.py) covered 596 files and 136 reported ranks. Eight §190/07 windows contain 207,385 measured calls. The 16 completed §191 windows contain 411,185. Attempt 15 ended 13.020 µs early and its 25,675 measured calls remain separate. There was no attempt 16. In each 30 s window select the six slowest seconds independently per slot by median SDK duration. Count the seconds common to all three slots. Compare with all 900 pairs of circular follower shifts relative to the leader. The comparison assumes exchangeable phases within each window. It measures alignment in sequential calls, not simultaneous requests.

| Windows | Three-way overlap, SDK median | Mean under shifts | Overlap, SDK p99 | Overlap, pre-SDK median |
|---|---:|---:|---:|---:|
| §190/07 | 37 | 1.92 | 21 | 35 |
| §191 01–08, partial task coverage | 40 | 1.92 | 26 | 38 |
| §191 09–14 | 31 | 1.44 | 17 | 27 |
| §191 17–18 | 10 | 0.48 | 5 | 9 |

Equalizing slot counts retained 40, 31 and 10. Half-second and two-second bins retained the alignment. In §190 1B the three sets coincided from second 12 up to second 18. Median throughput dropped from 886 to 609 GET/s with nearly constant slot shares. Per-slot medians rose by 317–418 µs inside the SDK and 23–24 µs before it. The role mix alone cannot explain this change.

The exploratory [task counter join](../../../../scripts/imap/od7-h4-prime/local192/runtime.py) used only complete scan intervals within each second of 10–14 and 17. All six showed lower throughput and higher median summed grid and client thread runtime per observed second in the shared slow bins. Involuntary switches moved both ways. Sums across concurrent tasks cannot establish CPU cost per GET, a host pause or a specific displaced task.

#### 192.2 How much of a slow follower GET sat inside ReadIndex?

The closest marked profile is §156 C1 B, build 03. The [path analysis](../../../../scripts/imap/od7-h4-prime/local192/h6_tail.py) matched all 49,152 IDs across blocks 1, 2, 4 and 7 to §169 stages. Four releases used a decisive acknowledgement for a later context. The first ACK for the waiting context would misidentify those releases. The old owner map, socket policy and build differ from §191.

There were 491 GETs strictly above the pooled p99 of 1,009,942 ns, or 492 including the boundary. Of 455 strict follower tails, 397 spent more than half their latency waiting on the owner read barrier and 327 also exceeded the follower wait p99. For the 36 leader tails the counts were 15 and 15. Relative to ordinary rows of the same block and slot, the [median shifts](../../../../scripts/imap/od7-h4-prime/local192/h6_medians.py) for followers were +318.099 µs end to end, +231.521 µs in owner wait and +151.748 µs across the two HTTP legs. Marginal medians cannot be added.

For an additive check, subtract the corresponding non-tail mean in the same block and slot for each ID. The two HTTP legs and the leader step through decisive ACK are **inside** owner wait. Both include execution or scheduling time. Neither measures pure link RTT.

| Follower population | Owner share of mean excess | HTTP legs | Leader step to decisive ACK | Outside owner wait |
|---|---:|---:|---:|---:|
| All 455 | 21.25% | 13.86% | 6.44% | 78.75% |
| Sensitivity, same cutoff without 14 extreme calls | 66.35% | 43.30% | 20.10% | 33.65% |

All 20 calls above 5 ms also exceeded 30 ms, including six leader calls. In each, the lower bound from gRPC reply poll to decode was at least 39,344,888 ns and covered at least 90% of latency. These calls remain in the primary analysis. The post hoc split explains why typical and mean results differ. Five nearest ordinary IDs per stratum gave 21.04% and 66.26% for owner wait. Health overlapped 110 of 491 tails and 194 of 49,152 calls, including none of the 20 extremes. Longer calls have more opportunity to overlap. This is insufficient to attribute causation to a probe.

#### 192.3 D1 inherited delay and recovery

The [backlog replay](../../../../scripts/imap/od7-h4-prime/local192/d1_backlog.py) verified 1,059 original and 122 supplemental entries and read 5,940,000 operations from 222 processes. For scheduled calls, inherited delay is max(0, previous terminal − deadline), zero on the first row. Fresh delay is start − max(previous terminal, deadline), excluding intentional waiting before the deadline. Adding reply − start closes the measured latency. Each arm contributes its sorted suffix from the p99 rank inclusive, breaking ties by position.

Inherited delay exceeded half the full latency in **11,994 of 12,048** main paced A/A tails (99.55%). Only 33 had a fresh majority. The separate short ABBA and later BAAB counts for inherited majority were 7,972/8,032 and 3,962/4,016. Order and time remain confounded. At four rounded-up schedule steps of start lag, 12,031 tails fell in consecutive late runs, 11,809 in the top three runs by tail count per arm. Only 856 tails fit the strict single-pause pattern, which requires an initial fresh delay at threshold and no further such delay or long dispatch through terminal in the multi-call episode. Thresholds of one and sixteen steps retained the concentration.

After the largest peak, recovery below threshold was observed in 47/48 arms. Median distance and elapsed time were 734 GETs and 0.575 ms, maxima 10,323 and 8.054 ms. In 4 KiB util 80 arm 06 B, initial delay of 359.747 µs at ID 10,178 grew to 2.206 ms at 12,942 after repeated delays. The series identifies propagation and leaves the triggering event open. In unscheduled D1 C1 only 110/6,024 tails followed gaps of at least 10 µs and 3,327 had no adjacent tail. The paced backlog finding does not generalize to C1.

#### 192.4 Acceptance and next control

Independent review and an isolated replay reproduced the tables. The 5 C1, 4 D1 and 4 path and counter tests passed. The archive retains the failed first H6 schema check, revisions and excluded controls. [§193](od7-h3-fixture-and-h2-process-plan.md#od7-192-next) will validate variable-length C1 prefixes against H6 on copies and compare isolated and repeated pauses on virtual clocks. The fixed-length §156 reader must retain its checks. Before any OFF/ON comparison require 4/4 OFF A/A pairs within ±5% on one registration. No qualified L or R, accepted I5 budget or deployment change. No new load, product edits, external run, qualification, commit or push.

[Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-192) · [Status](od7-pipeline-status.md#od7-status-192)

<a id="od7-193"></a>
### 193. Time-bounded C1 joins and D1 on virtual clocks

**21 December 2026 · offline acceptance.** The prefix reader reproduced the retained marked GET paths. The actual §191 OFF windows have no H6 trail. No assignment of a specific §191 stall to ReadIndex, the scheduler or transport follows. The D1 control reproduced delay propagation under fixed service time without identifying the source of the historical interruptions.

[Results](od7-local-193/README.md) · [Data](od7-local-193/verification.json) · [Replay and independent review](od7-local-193/REPLAY.md) · [Checksums](od7-local-193/SHA256SUMS)

#### 193.1 Closed C1 windows and one rejected control

The [dispatch reader](../../../../scripts/imap/od7-h4-prime/local193/c1_prefix.py) checked all 17 available §191 archives against the §192 manifest pins. For each, it verified the entire 100,000-slot plan, the 271-partition placement and readback, registration, sequential IDs, one release and reap per attempt and the primary call inside the permit-to-completion interval. No permit can cross 32 s. The last GET must finish at or after 32 s. The clock of the final reap alone is insufficient.

The 16 closed windows issued 437,014 operations. Of these 25,813 finished before 2 s, 411,185 in the following 30 s and 16 in drain. There were 1,162,986 unissued plan positions. The incomplete task coverage in 01–08 remains. Attempt 15 had 27,352 calls but missed closure by 13,020 ns and remained rejected. Attempt 16 is absent. Registration of the three members does not establish a successful connection generation for each GET.

#### 193.2 Marked paths and synthetic cuts

The [unchanged fixed-length reader](../../../../scripts/imap/od7-h56/h6/replay.py) reproduced all 49,152 §156 C1 B paths in blocks 1, 2, 4 and 7. The uncompressed JSONL matched the §192 input byte for byte. Four releases used a decisive ACK from another context. The strict reader still rejected a short prefix. The [adapter](../../../../scripts/imap/od7-h4-prime/local193/h6_prefix.py) checked the client stages against each primary interval and linked slot, generation and correlation to native marks, a unique ReadIndex context, the decisive ACK and ordered time bounds. The two HTTP legs closed against both cross-clock bounds and the owner wait decomposition. Separate directions remain intervals.

| Block 1 copy | Follower | Leader | Later-context ACKs |
|---|---:|---:|---:|
| 64 IDs | 40 | 24 | 0 |
| 5,000 IDs | 3,407 | 1,593 | 2 |
| 6,491 IDs selected by completion time | 4,430 | 2,061 | 2 |

The [combined test](../../../../scripts/imap/od7-h4-prime/local193/bridge.py) extended the archived partition cycle to 100,000 slots with a separate digest, preserving the original 12,288 slots. The archived block lasted under 10 s. A synthetic cutoff 5 s from phase origin, including 2 s of warm-up, gave 2,668 warm-up, 3,822 measured and one draining GET. The last finished 357,702 ns past the cutoff. All 6,491 matched the strict reader on identity, route, decisive ACK, causal path and wait. IDs 1,959 and 4,941 retained later-context releases. Changing the final unused plan slot caused rejection. None of these cuts represents a new 32 s window or a join between runs.

The first smoke check rejected control traffic. Review then found that a lone lookup_finish from an unissued GET could escape the initial suffix check. The revised check separates control and GET contexts and rejects the orphan. Independent retesting confirmed the rejection. [H6 controls](od7-local-193/H6.md) include duplicate and missing stages, swapped IDs on one connection, generation, correlation, direction, context, ACK and clock ambiguity.

#### 193.3 D1 propagation at equal total delay

The [virtual control](od7-local-193/D1.md) used the four scheduled rates from §191 A/A 06 B, 8,192 operations each and constant terminal service time of 80% of the rounded step, rounded down. Lag is start minus scheduled time. Pauses occur after both the deadline and preceding completion. At each rate compare 350 µs at ID 200 with 70 µs at IDs 200, 300, 400, 500 and 600. Recovery is the first subsequent start below the threshold. The table uses four steps.

| Payload and utilization | Peak, five pauses (µs) | GETs from peak to recovery, one / five | First ID below threshold, both |
|---|---:|---:|---:|
| 128 B 50% | 261.782 | 1,567 / 1,167 | 1,767 |
| 128 B 80% | 294.664 | 2,511 / 2,111 | 2,711 |
| 4 KiB 50% | 222.952 | 1,082 / 682 | 1,282 |
| 4 KiB 80% | 270.594 | 1,744 / 1,344 | 1,944 |

One pause peaked immediately at 350 µs. Five peaked 400 GETs later, after 500.8–788.8 µs from the first delayed start. The backlog never emptied between pauses. With equal service time and total delay, each pair recovered at the same ID at thresholds of one, four and sixteen steps. Ending at ID 620 left recovery unobserved. A [post hoc spacing check](../../../../scripts/imap/od7-h4-prime/local193/spacing.py) separated the five pauses by 1,000 GETs. All four rates then showed five distinct episodes and peaks of only 70 µs. Recovery alone cannot identify the original pause count.

In virtual C1 the same pauses before dispatch produced gaps with unchanged 800 ns dispatch duration. Moving them inside the call raised maxima to 350,800 or 70,800 ns while p99 stayed at 800 ns. Tied maxima exposed a reader edge case. The new C1 analysis takes the earliest maximum inside the ranked suffix. The original §192 reader and measured ranks were preserved. All six archived 06 B p99 values reproduced. In the actual 4 KiB util 80 episode, lag rose from 359,747 ns at ID 10,178 to 2,206,047 ns at 12,942 and returned below threshold at 23,265 after 8.053713 ms. The virtual times are illustrative.

#### 193.4 Decision

The isolated replay passed 10 dispatch, 16 H6 and 6 D1 tests and the full historical journal check. The [proposed control](od7-local-193/REGISTRATION.md) requires actual connection receipts and three local traces before attributing a GET. [§194](od7-h3-fixture-and-h2-process-plan.md#od7-193-next) prepares that fixture and its negative tests before any load. Require 4/4 OFF A/A pairs within ±5% before measuring joint SDK, H4 and H6 overhead in both orders. L, R and all six I5 budgets remain open. No new load, product edits, external execution, qualification, commit or push.

[Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-193) · [Status](od7-pipeline-status.md#od7-status-193)

<a id="od7-194"></a>
### 194. Local C1 and H6 fixture, offline checks

**21 December 2026 · preparation accepted for local testing.** The opt-in fixture and receipt reader were built and tested without starting the cluster. There is no new C1 sample, A/A result or overhead estimate. No new evidence attributes the §191 pauses to ReadIndex.

[Implementation and limits](od7-local-194/README.md) · [Reader](od7-local-194/READER.md) · [Reproduction and review](od7-local-194/REPLAY.md) · [Machine-readable checks](od7-local-194/verification.json) · [Checksums](od7-local-194/SHA256SUMS)

#### 194.1 Registration and call boundaries

The [local entry point](../../../../crates/hydracache-server/tests/support/imap_od7_local189.rs) keeps the existing role selector. Only the additional position switch selects [the new fixture](../../../../crates/hydracache-server/tests/support/imap_od7_local194.rs). The [grid setup](../../../../crates/hydracache-server/tests/support/od7_grid189.rs) records each completed SDK connect attempt, its outcome, generation supplied to the validated handshake, PID, registration and monotonic times. Member generation alone is insufficient. The fixture checks the original TCP pair, the executing grid thread identity and placement before and after the block. The observations cannot prove continuous placement.

Each position uses one registration and one set of clients. The plan name stays c1-off even when marked. After the preload and readback, ON starts before the two-second warm-up. RPC stage IDs follow plan IDs. Completed calls in the next 30 seconds contribute to the nearest-rank p99 of reply minus scheduled time. The final completion must reach 32 seconds. ACK counters use all issued GETs including warm-up and drain. The [trace adapter](../../../../crates/hydracache-server/tests/support/imap_od7_h6_local.rs) requests OFF before preload and after drain. It checks all three gate receipts, file boundaries and prior hashes, reports losses and checks the files again after shutdown. The controller monitors the evidence volume and separate diagnostic tmpfs with the existing 64 MiB floor.

The [reader](../../../../scripts/imap/od7-h4-prime/local194/reader.py) verifies the series and binary pins, member and role receipts, the full 100,000-slot plan, issued prefix, socket identity, stable journals, SDK and server stages, clock bounds and seals. Each ON quorum index must match the common committed and applied index. The next preload must add exactly 271 writes. Before admitting an ON position the controller must independently replay the pinned OFF registration. The Rust summary check alone cannot replace this step.

#### 194.2 Test evidence and corrections

| Check | Result | Scope |
|---|---:|---|
| Optimized Linux test binary | 14/14 | Selected file, gate, socket, affinity, budget, closure, index and ACK controls. No member launch. |
| Separate offline Rust archive test | 1/1 | Three §156 TSV streams, epochs 2, 4, 7 and 11. All 12 file and epoch combinations closed correctly. |
| New receipt reader | 13/13 | Model OFF registration and marked historical ON inputs, including rejection controls. |
| Existing H6 replay suite | 8/8 | Historical linkage, clocks, loss and ACK handling. |

The OFF model reuses one §191 plan and ledger with synthetic registration, gate and shifted time evidence. Its eight blocks can test import and arithmetic only. Attempt 15 remains rejected. The separate ON check exercised 12,288 historical GET paths from §156 block 1, including two later-context ACKs. It does not exercise a live handshake or a newly captured ON series.

Review found that the first model could reuse overlapping A/A windows. The reader now checks cross-block time order, clock and journal identity, role hashes, duplicated SDK and server evidence and the quorum index. The first file-control simulation incorrectly created H6 files before the ON request. The fixture rejected that sequence. The corrected simulation publishes them only after the request. The initial Rust hash helper failed to compile and was replaced by the existing streaming helper. The original failures and reruns are preserved. No production source, architecture contract or latency budget changed.

#### 194.3 Decision

[§195](od7-h3-fixture-and-h2-process-plan.md#od7-194-next) must first bind the launcher, placement receipt, build hashes and export to a fresh local registration. The first proposed live gate is limited to four pairs OFF/OFF in C. Require all four within ±5% with no substitutions and an independent import before any C/D comparison. That comparison would measure the combined SDK, H4 and H6 overhead. L, R and six I5 budgets remain unaccepted. No load, external execution, qualification, commit or push.

[Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-194) · [Status](od7-pipeline-status.md#od7-status-194)

<a id="od7-195"></a>
### 195. Local C1 controller and four OFF/OFF pairs in registration C

**21 December 2026. A/A failed, 1 of 4 within ±5%.** All eight OFF blocks completed in the registered order. Both readers and independent review reproduced the negative decision. No retries, substitutions or ON blocks. [Local evidence](od7-local-195/README.md) · [Verification data](od7-local-195/verification.json) · [Offline replay](od7-local-195/REPLAY.md) · [Protocol](od7-local-193/REGISTRATION.md).

#### 195.1 Admission and export

The [controller](../../../../scripts/imap/od7-h4-prime/local195/control.py) verified the §194 optimized server and fixture at the actual launch paths. The working tree was dirty. The 1,093 Rust file hashes, 60 other inputs and both binaries matched before and after the run. The controller used an isolated Linux loopback namespace, ext4 journals, a fresh tmpfs directory and a 600 s timeout within the 900 s registration. Before load, two environment checks stopped on namespace visibility and the displayed delay. The corrected check compared the namespace against the parent before unshare. The same six port filters and 100 µs per direction command as §191 displayed 99 µs in tc. This is a configuration record, not a measured member RTT. Netem counted 2,690,955 packets and no drops. Both reserve logs stayed above 64 MiB. The first Windows control suite hit a temporary directory permission error. All 15 checks passed with workspace scratch space, including lost receipts, a foreign registration, the archived early close and transfer loss.

One C registration used S2, leader 2 in term 1, R11, QUICKACK E, 128 B owner GET, seed 75007 and the same 100,000-slot plan in each block. Slot 0 recorded an initial Unavailable during connection setup and succeeded on attempt 2. Slots 1 and 2 succeeded on attempt 1. [Placement](../../../../scripts/imap/od7-h4-prime/local195/place.py) verified three accepted generations, child PIDs and grid task identities and pinned the groups to CPUs 2, 3 and 4 before release. It then exited. All 16 boundary checks agreed. No thread polling in measurement, concurrent build, D1 or R9 probes. Commit indices went from 277 to 2,174 with exactly 271 between successive blocks. All 231,176 Value and 85 WINDOW_UPDATE QUICKACK attempts succeeded.

The fixture completed in 277.8 s. The separate source inventory pinned the series SHA‑256 to `1b9bc55b1ed404ee93ac321fbbe9e193aca4f4dac80edb4bc1a9f7981b357d18`. All 151 public run files and 37 diagnostic files matched after export. Private process material was excluded. The [§194 reader](../../../../scripts/imap/od7-h4-prime/local194/reader.py) and [independent audit](../../../../scripts/imap/od7-h4-prime/local195/audit.py) both returned 2 with a complete negative verdict. Independent replay from the archives reproduced five JSON outputs byte for byte.

#### 195.2 Registered result and sensitivity

C1 issued 231,176 GETs. By completion time, 14,424 were warmup, 216,744 were scored in [2, 32) seconds and eight drained. Each last completion covered the end boundary. Rank is ceil(0.99 × scored count) on primary reply minus scheduled time. Full blocks alone determine admission using 100 × abs(second − first) ≤ 5 × first in ns. The common-ID view keeps only IDs scored in both arms. The sensitivity column counts paired deletions of one corresponding elapsed second that still exceed ±5%. Each deletion is descriptive.

| Blocks | p99 ms | Relative to first | Common IDs | Common p99 change | Outside after deletion | Gate |
|---|---:|---:|---:|---:|---:|---|
| 1→2 | 1.966380 → 2.199864 | +11.874% | 24,808 | +10.898% | 30/30 | FAIL |
| 3→4 | 2.085408 → 1.613259 | -22.641% | 25,875 | -22.317% | 30/30 | FAIL |
| 5→6 | 1.722858 → 1.601543 | -7.041% | 27,595 | -7.022% | 28/30 | FAIL |
| 7→8 | 1.671646 → 1.611389 | -3.605% | 27,592 | -3.656% | 0/30 | PASS |

| Block | Issued / scored | Scored GET/s | p50 µs | Slot p99 µs, followers 0 / 1 and leader 2 | p99 µs before / inside call | >5 ms |
|---|---:|---:|---:|---:|---:|---:|
| 1 | 28226 / 26420 | 880.67 | 1167.8 | 2069.4 / 2072.4 / 1425.2 | 160.4 / 1867.2 | 4 |
| 2 | 26614 / 24899 | 829.97 | 1199.8 | 2283.9 / 2299.5 / 1547.5 | 177.4 / 2096.3 | 4 |
| 3 | 27720 / 26052 | 868.40 | 1173.4 | 2148.9 / 2219.4 / 1488.1 | 158.7 / 1979.6 | 10 |
| 4 | 30002 / 28157 | 938.57 | 1141.1 | 1688.0 / 1686.2 / 1139.7 | 119.6 / 1537.0 | 0 |
| 5 | 29448 / 27595 | 919.83 | 1155.1 | 1851.2 / 1820.2 / 1237.1 | 132.0 / 1650.8 | 1 |
| 6 | 29930 / 28101 | 936.70 | 1142.4 | 1672.5 / 1663.2 / 1132.5 | 119.2 / 1541.3 | 0 |
| 7 | 29545 / 27782 | 926.07 | 1152.1 | 1762.3 / 1748.4 / 1180.6 | 123.1 / 1593.7 | 0 |
| 8 | 29691 / 27738 | 924.60 | 1163.7 | 1699.6 / 1685.4 / 1127.5 | 117.7 / 1545.1 | 0 |

#### 195.3 Interpretation and stop

Every pair moves in the same direction on all three slots. Matching IDs preserves all four decisions. Independently ranking primary reply minus call start gives +12.275%, −22.357%, −6.633% and −3.050%. Delay before SDK entry alone cannot explain the changes. The two interval ranks are neither added nor subtracted.

Block 3 includes a severe slowdown in scored second 14 (632 completions, p99 9.751 ms). Even excluding that second in both blocks cannot rescue pair 3→4. Block 4 has lower total and in-call p99 in all 30 corresponding seconds. Pair 1→2 also fails every single-second omission. Pair 5→6 is more sensitive. Omitting scored second 1 or 11 separately puts it within tolerance. Both seconds remain scored. These data support a shared time-varying slowdown with additional short episodes. They cannot distinguish guest scheduling, SDK, network, Raft or response delivery within the call. The single pre-run connection retry does not establish a cause.

**Stop before ON.** [§196](od7-h3-fixture-and-h2-process-plan.md#od7-195-next) will compare these transitions with the historical C controls offline. The fixed A/A rule, R11, ADR-0024, 500 ms read cap, latency budget, 15 ms per direction and 100 ms RPC limits stand. Observer cost, L, R and six I5 budgets remain open. No external run, qualification, production edit, commit or push.

[Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-195) · [Status](od7-pipeline-status.md#od7-status-195)

<a id="od7-196"></a>
### 196. Shared slow periods and short stalls in archived C1 OFF

**21 December 2026. The §195 gate remains closed at 1/4.** A wider change in service time survives owner matching and removal of the longest GETs. Client dispatch also slowed during the same periods. The OFF clocks isolate one large pre-dispatch delay but cannot identify which layer inside the call accounts for most of the change. [Analysis](od7-local-196/README.md) · [Numbers](od7-local-196/verification.json) · [240 seconds](od7-local-196/seconds.csv) · [19 pauses](od7-local-196/pauses.csv) · [Replay](od7-local-196/REPLAY.md).

#### 196.1 Eligibility and controls

The [§193 archive reader](../../../../scripts/imap/od7-h4-prime/local193/c1_prefix.py) checked all 17 available §191 attempts against the §192 timeline and manifests. C attempts 11 and 14 are the primary historical references. Attempts 03 and 06 have complete GET windows with incomplete thread coverage. Their GETs are descriptive only. Attempt 15 is B, unpinned and 13,020 ns short of closure. Attempt 16 never started. Other placements and roles stay separate. The [comparison table](od7-local-196/README.md) records the same server, R11, leader, placement, netem and plan, a different boot and fixture, thread polling in §191 and a different registration lifecycle. No cross-series A/A or estimate of polling cost.

The [§194 importer](../../../../scripts/imap/od7-h4-prime/local194/reader.py) and [§195 audit](../../../../scripts/imap/od7-h4-prime/local195/audit.py) reproduced 231,176 issued and 216,744 scored GETs. All 188 public files matched. Thirteen checks passed and isolated replay reproduced five analysis JSON files byte for byte. A first offline script invocation stopped on an incorrect lookup of nested registration inputs. The corrected lookup checks the original pins. Original inputs remain unchanged.

#### 196.2 Distribution and owner history

Percent changes are relative to the first arm. The gate uses the full scored windows. The third column removes primary latencies above 5 ms independently in each arm. The last column removes the union of such IDs from both matched samples. All sensitivity views preserve the four decisions.

| Blocks | Full p99 | Full excluding >5 ms | Matched IDs | Matched p50 | Matched p90 | Matched p99 | Matched p99 after joint cut |
|---|---:|---:|---:|---:|---:|---:|---:|
| 1→2 | +11.874% | +11.658% | 24,808 | +2.64% | +10.75% | +10.898% | +10.909% |
| 3→4 | −22.641% | −22.104% | 25,875 | −2.81% | −12.66% | −22.317% | −21.778% |
| 5→6 | −7.041% | −7.037% | 27,595 | −1.07% | −2.52% | −7.022% | −7.017% |
| 7→8 | −3.605% | −3.605% | 27,592 | +1.04% | −0.64% | −3.656% | −3.656% |

The [history check](../../../../scripts/imap/od7-h4-prime/local196/owners196.py) matched current slot, predecessor and run length for 105,870 within-pair ID matches. In the first three pairs every one of the nine slot transitions retained the direction of change. Reweighting each arm to its shared slot, predecessor and run-length mix gave +11.769%, −22.641%, −7.041% and −3.605%. Static composition does not explain the failures. This fixed order does not rule out an interaction with previous work.

For the first three pairs the signed changes in **summed latency on matched IDs** were +1,645.62, −2,206.61 and −530.21 ms. The corresponding summed in-call changes were +1,540.46, −2,030.76 and −486.88 ms. These are additive interval totals, not a decomposition of p99. In the control pair the sum increased by 51.68 ms despite lower p99.

#### 196.3 Common windows and dispatch

[Window replay](../../../../scripts/imap/od7-h4-prime/local196/windows196.py) ranked the slowest fifth of each slot's bins by median call duration within each block. All three lists overlapped in 28 of 240 seconds versus 1.92 on average under independent circular shifts of the followers. Corresponding counts were 57 versus 3.84 at 0.5 s, 32 versus 2.055 for 29 complete one-second windows offset by 0.5 s per block, and 15 versus 0.96 at 2 s. Equalizing per-slot counts gave 58, 28, 32 and 16 in grid order. The three-slot intersection for pre-call time covered 27 seconds, 19 also selected by the call metric. These are descriptive alignments of serial GETs. They do not prove simultaneous machine stalls.

In [all eight blocks](../../../../scripts/imap/od7-h4-prime/local196/joint196.py), common call-slow seconds had lower median completion rates, higher median time from prior completion to reap and higher median permit-to-worker delay than the remaining seconds. Rotating the selected seconds relative to the two client series gave 3.13 blocks on average with both increases. Each comparison uses medians of per-second medians. A shared execution slowdown is plausible. This comparison alone does not distinguish scheduling, transport, service or their interactions.

* **1→2.** GETs above 2 ms rose from 234 to 531 while the count above 5 ms stayed at four. No deletion of a single paired bin on any grid rescues this pair.
* **3→4.** Block 3 second 14 had 632 completions and nine GETs above 5 ms. Second 15 still had 46 GETs above 2 ms. Total p99 decreased in 52/60, 30/30, 28/29 and 15/15 paired bins. No single-bin deletion rescues the pair.
* **5→6.** Scored seconds 1 and 11 had 788 and 781 completions versus 911 and 909, with 25 and 17 GETs above 2 ms versus 2 and 3. Neither arm had any above 5 ms in those seconds. Removing either aligned second alone changes the decision. None of the 29 offset single-bin deletions does. The offset grid leaves out partial edge bins only when selecting deletions. The full gate is unchanged.
* **7→8.** All single-bin deletions preserve the pass. The median paired latency change was +6.319 µs despite the lower p99.

#### 196.4 Long GETs and decision

The [event reconstruction](../../../../scripts/imap/od7-h4-prime/local196/episodes196.py) found the same 19 IDs above 5 ms by scheduled-to-reply latency and by inter-completion time. In 18, the call occupied more than half of total latency. Block 3 ID 13304 took 25.618 ms including 25.535 ms in the call. Block 1 ID 17116 took 14.497 ms. The previous task was [recorded](../../../../crates/hydracache-server/tests/support/imap_od7_measurement.rs#L680) after 26,008 ns. The next [dispatch decision](../../../../crates/hydracache-server/tests/support/imap_od7_measurement.rs#L537) followed 12,750,443 ns later, release took another 114 ns, and the call took 1,664,159 ns. That delay preceded its RPC. The nearest [free-space completion timestamp](../../../../crates/hydracache-server/tests/support/imap_od7_local189.rs#L420) was at least 137.69 ms from the 19 intervals. The start of each check and the stop polls are unobserved.

[§197](od7-h3-fixture-and-h2-process-plan.md#od7-196-next) proposes a minimal scheduler control with offline tests first. No additional workload or ON is authorized here. R11, ADR-0024, the 500 ms read cap, the 64 MiB reserve, latency budget and four-pair ±5% gate stand. L, R and six I5 decisions remain open. No production edit, external run, qualification, commit or push.

[Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-196) · [Status](od7-pipeline-status.md#od7-status-196)

<a id="od7-197"></a>
### 197. Linux scheduler counters and C1 boundary snapshot preparation

**21 December 2026. Proceed to test-fixture integration checks only.** Runnable wait changed on the local archive reader and in historical C processes. No new C1 process or GET was started. No existing block has a verified before/after CPU pair at the required fences. The §195 gate remains closed at 1/4. [Evidence](od7-local-197/README.md) · [Metrics](od7-local-197/verification.json) · [Offline replay](od7-local-197/REPLAY.md) · [Proposed integration](od7-local-197/EXPERIMENT.md).

#### 197.1 What the local counters can show

On local Linux 6.6 under WSL2, CONFIG_SCHEDSTATS was enabled at build time and sched_schedstats read 0. No settings were changed. Per-thread schedstat exposes runtime, runnable wait and dispatch counts. The upstream implementation reads task scheduler information. [Linux scheduler statistics](https://docs.kernel.org/scheduler/sched-stats.html) · [Linux 6.6 proc implementation](https://raw.githubusercontent.com/torvalds/linux/v6.6/fs/proc/base.c). The integer proc stat clock was 100 ticks/s, or 10 ms per tick, independent of the reported kernel CONFIG_HZ of 250. [Linux stat fields](https://man7.org/linux/man-pages/man5/proc_pid_stat.5.html).

Two observation pairs read only their own Python task on the same guest boot. Around one voluntary sleep the deltas were 629,569 ns CPU, zero recorded wait and one timeslice. Around the offline §195 metadata read the corresponding deltas were 12,625,957 ns CPU, 195,908 ns wait and 798 timeslices. The four single-task sweeps took 0.384–1.887 ms. These measurements include work by the reader. They neither estimate C1 overhead nor establish sensitivity for every target TID. A zero sysctl or a single zero delta is insufficient to declare the task field unavailable. A missing field, a counter reset and a valid zero are distinct outcomes.

#### 197.2 Historical coverage

[Manifest replay](../../../../scripts/imap/od7-h4-prime/local197/history197.py) checked all 17 available §191 attempts using the §192 timeline and §193 prefix checks. Attempt 15 failed closure again. The four C observations below use 300 complete sweeps inside the 30 s scored interval. Nominal bounds are the ends of the first and last included sweeps, approximately 29.90 s apart. Counts include only GETs completed within those bounds. CPU time is summed across the observed group and includes background activity. All six grid threads and five of six client threads in each C observation reported increasing wait with the switch at 0.

| C attempt | Nominal GETs | Grid CPU ms/s | Grid CPU µs/GET | Client CPU ms/s | Client CPU µs/GET | Grid / client wait µs/GET |
|---|---:|---:|---:|---:|---:|---:|
| 03 | 24,211 | 567.10 | 700.37 | 140.91 | 174.03 | 13.978 / 1.208 |
| 06 | 25,496 | 559.57 | 656.23 | 135.27 | 158.63 | 10.935 / 1.195 |
| 11 | 25,488 | 555.28 | 651.39 | 134.38 | 157.63 | 11.048 / 1.160 |
| 14 | 25,839 | 556.90 | 644.43 | 134.17 | 155.25 | 10.328 / 1.132 |

Attempts 03 and 06 ended thread observation early. In the primary references 11 and 14 the possible GET counts from sweep timing were 25,485–25,490 and 25,836–25,842. Neither had a full sweep between pre-readback completion and phase start. Only 14 had one between phase end and post-readback start. The earlier schema lacks thread birth ticks and individual read timestamps. No historical rate above is a direct cost per foreground GET, a complete boundary measurement or an explanation for a specific §195 pause. [Group data](od7-local-197/historical.csv).

#### 197.3 Prototype, fences and decision

The [one-shot reader](../../../../scripts/imap/od7-h4-prime/local197/snapshot197.py) and [pair validator](../../../../scripts/imap/od7-h4-prime/local197/edges197.py) are independent diagnostic tools. They bind each side to a block and registration, check clock namespace, boot, process and thread identities, affinity, monotonic counters and an external context and manifest digest. Missing or flat group wait yields no normalized wait estimate. Separate client, grid and other member groups report per-second and per-issued-GET values. Duration bounds include the uncertainty of both sweeps. Endpoint equality cannot detect tasks born and lost between observations.

The [eight archived fences](od7-local-197/fences.csv) leave only 497–11,774 ns between observed drain and the OFF gate request. The connection-to-bridge interval is an upper bound on the space available before the phase. File polling cannot prove either placement. The [model](../../../../scripts/imap/od7-h4-prime/local197/model197.py) uses a separate synthetic timeline and synthetic counters, with the original counts and durations. All eight receipt pairs passed independent import. The isolated replay passed 27 tests and verified 32 model files. No synthetic counter was attached to an archival latency sample.

[§198](od7-h3-fixture-and-h2-process-plan.md#od7-197-next) should test synchronous boundaries after [Window::start](../../../../crates/hydracache-server/tests/support/imap_od7_local194.rs#L191) and immediately after [drain](../../../../crates/hydracache-server/tests/support/imap_od7_local194.rs#L222) before finishing trace control or exporting the ledger. A changed fixture needs its own build registration. Preserve the §195 pins. No load or ON is admitted here. R11, the four-pair ±5% gate, ADR-0024, the 500 ms read cap, the 64 MiB reserve, the latency budget and L/R/I5 decisions stand. No production edits, external run, qualification, commit or push.

[Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-197) · [Status](od7-pipeline-status.md#od7-status-197)

<a id="od7-198"></a>
### 198. C1 boundary CPU snapshots in the test fixture

**21 December 2026. Accepted for offline use.** The opt-in fixture built against the unchanged server. The Rust controller exchanged eight synthetic blocks with a resident Python observer. An independent reader verified all eight. No daemon cluster, new GET, new A/A result or ON admission followed. The §195 result remains **1/4**. [Evidence](od7-local-198/README.md) · [Builds and pins](od7-local-198/verification.json) · [Model intervals](od7-local-198/model.csv) · [Replay](od7-local-198/REPLAY.md).

#### 198.1 Boundary and export contract

[Registration](../../../../crates/hydracache-server/tests/support/imap_od7_local198.rs#L81) requires the local aa position, the fixture and server digests, pinned helper sources, positive sweep and edge limits and a bounded response timeout. The old §195 binary and registration remain separate. The test refuses to use a CPU series as authorization for marked work.

The [preflight](../../../../crates/hydracache-server/tests/support/imap_od7_local198.rs#L164) binds placement C, R11, leader 2, term 1, registration, plan, boot, time namespace and four process identities. The [observer](../../../../scripts/imap/od7-h4-prime/local198/observer198.py) verifies process and task birth, masks, grid membership and required counters. It keeps the first boundary in memory. There is no polling loop in the measured window.

1. [Before](../../../../crates/hydracache-server/tests/support/imap_od7_local194.rs#L199) follows trace setup and the QUICKACK baseline. Its acknowledgement precedes clock capture and the 20 ms lead.
2. [After](../../../../crates/hydracache-server/tests/support/imap_od7_local194.rs#L238) follows drain immediately and precedes trace shutdown. Publication of the phase ledger precedes propagation of the observation error.
3. [Flush](../../../../crates/hydracache-server/tests/support/imap_od7_local194.rs#L304) carries the actual bridge, start, drain, OFF request, socket fences and counts including warm-up and drain. The controller records request bytes, response, send and acknowledgement times. The independent [reader](../../../../scripts/imap/od7-h4-prime/local198/import198.py) checks external init and index pins, nine journals and the receipt hashes. For a diagnostic import it additionally replays the C1 ledger and requires the last connection observation before flush.

#### 198.2 Tests, corrections and limits

| Check | Result |
|---|---|
| Locked offline optimized build, Rust 1.94.0 | Fixture `37cd638a…f918`, server `ad05b39e…f005` identical to §195. Only three Rust test files differ from the pre-step inventory. Clippy passed with the recorded argument-count allowance. |
| Rust and Python | 16 selected Rust checks plus two explicitly selected offline tests for archived frames and the protocol. Python passed 28/28. Isolated [archive replay](od7-local-198/isolated-replay.log) reproduced the independent import. |
| Historical control | Reconstructed 8/8 §195 contexts, 231,176 issued and 216,744 scored. All had a 20 ms lead. None had a CPU index. |
| Synthetic exchange | The first attempt failed because the model made bridge and start equal. Both model clocks now advance by 32.020 s per block. The validator is unchanged. The repeat verified 24 block acknowledgements plus initialization. |
| Failure paths | Missing response after drain and cancellation after both responses retained both available snapshots, a reason, the controller record and a two-ID stand-in for the ledger. Neither wrote an index or continued to block two. Partial reads timed out. Early flush was rejected even with a recomputed index. |

Review found two gaps. The observer now retains pending samples on recoverable failure or EOF, and controller teardown records pending acknowledgements. The importer also checks the registered lead and the order of connection observations and flush. Hard termination and failed storage can still lose pending data. The first exchange and earlier controls remain in the archive.

The model exercised the transport and publication code with artificial counters and virtual elapsed time. The full C1 session did not run. Its actual task lifetime, sweep cost, edge limits and effect on p99 are unknown. [§199](od7-h3-fixture-and-h2-process-plan.md#od7-198-next) proposes a separate readiness check without issuing GET. Retain four adjacent OFF/OFF pairs within ±5%, independent replay and separate authorization before ON. R11, the 64 MiB reserve, ADR-0024, the 500 ms read cap and latency budget are unchanged. No external run, qualification, product edit, commit or push.

<a id="od7-199"></a>
### 199. Local CPU observer readiness and timing with no IMap operations

**21 December 2026. Accepted for idle observation only.** Two independent local registrations each completed eight idle intervals with one preflight and sixteen boundary snapshots. All seven scheduler and CPU fields were readable on 69 stable tasks per registration. No IMap GET, preload, warm-up, A/A series or p99 sample was issued. The §195 gate remains **1/4**. [Evidence](od7-local-199/README.md) · [Timings](od7-local-199/timing.csv) · [Checks and hashes](od7-local-199/verification.json) · [Replay](od7-local-199/REPLAY.md).

#### 199.1 What ran

The [controller](../../../../scripts/imap/od7-h4-prime/local199/control199.py) selected only the [idle test](../../../../crates/hydracache-server/tests/support/imap_od7_local199.rs#L87). Each registration fixed the binaries, sources, order, monotonic clock, 20 ms lead, one second idle per interval, eight repetitions, storage checks and watchdogs before launch. The three local daemons used S2, placement C, R11, leader 2 in term 1, one HC/2 connection per slot and QUICKACK E. The loopback delay applied only in an isolated network namespace. The fixture used administrative HTTP GETs for readiness, roles and ownership. No key was read or written.

The [helper](../../../../scripts/imap/od7-h4-prime/local199/idle199.py) reused the §198 exchange and checked identity, time namespace, boot, task lifetimes, masks, monotonic counters and fences. It additionally sampled process ticks. Its idle export carries zero issued operations, separate timing and an idle-only index. The diagnostic position tag inherited from §198 cannot authorize ON. The idle clock markers replace actual start, drain and OFF control. This check measured no service or queue latency.

#### 199.2 Timing

All figures are milliseconds. Initialization and shutdown occurred once per registration. Other rows are maxima over eight intervals in that registration. The second fixture added denial checks after review. Keep the two registrations separate.

| Measurement | 01 | 02 with guards |
|---|---:|---:|
| Initial sweep | 7.604 | 6.738 |
| Initial request to ACK, including helper startup | 336.278 | 209.148 |
| Before sweep / after sweep | 7.303 / 6.163 | 5.349 / 5.231 |
| Before request to ACK / after request to ACK | 8.843 / 7.645 | 6.559 / 6.829 |
| Beginning of first sweep to clock bridge | 8.331 | 6.260 |
| Beginning of first sweep to scheduled start | 28.331 | 26.260 |
| Idle end to second sweep completion | 6.742 | 5.850 |
| Four file writes / complete flush exchange | 0.189 / 2.577 | 0.608 / 3.185 |
| Helper shutdown | 3.329 | 3.264 |

The 20 ms lead starts after the first acknowledgement. A 20 ms cap on the entire first edge would reject every observation. The [full interval list](od7-local-199/timing.csv) separates both ends and the round trips. File writes include close, with serialization and verification outside that interval. Stable storage latency was not measured.

#### 199.3 Coverage and negative controls

The six client tasks and 21 tasks per member remained stable within each run. Each member had two grid tasks on its assigned CPU, matching §195. The historical registration lacks a full task inventory. The placement helper's CPU 7 mask does not establish the resident observer's affinity. The observer is outside the four target processes. The [group deltas](od7-local-199/counters.csv) show one stationary client wait interval in 01, pair five. Both adjacent client intervals and every grid group showed positive wait growth. Stationary wait during idle is inconclusive.

[Process and thread ticks](od7-local-199/ticks.csv) differed in 22/32 and 20/32 comparisons. Maximum absolute differences were two and three ticks, respectively. At 100 ticks per second and with sampling skew up to 5.794 ms, these differences cannot identify missing short-lived work.

Review found two gaps. The first offline import required empty directories that a files-only export omits. The [auditor](../../../../scripts/imap/od7-h4-prime/local199/audit199.py) now verifies the inventory and rejects unexpected content. The original persistent directories were checked separately. For 02 the empty diagnostic volume was also checked before the local environment exited. Copies missing a snapshot or a journal event failed.

The initial model checked only controller dispatch. The [Rust guards](../../../../crates/hydracache-server/tests/support/imap_od7_idle_guard.rs#L18) now reject entry to seven C1 workload paths before work starts. A nested call to the actual plan builder was rejected. All seven counts were zero in 02. These guards cover the reviewed fixture paths. They cannot detect arbitrary SDK calls outside those paths. No such calls were found. Both registrations kept server digest `ad05b39e…f005`. The two optimized builds passed their selected Rust checks and Clippy. The final Python suite passed 23/23, and [isolated replay](od7-local-199/isolated-replay.log) reproduced both registrations.

#### 199.4 Decision

The observed maxima support separate startup and steady-state checks. Loaded limits remain open. [§200](od7-h3-fixture-and-h2-process-plan.md#od7-199-next) proposes [one separately authorized local OFF calibration](od7-local-199/EXPERIMENT.md) before considering a new series. Neither registration estimates p99, proves a scheduler cause or admits load. Preserve the four-pair ±5% gate, R11, ADR-0024, the 500 ms read cap, the 64 MiB reserve and the latency budget. No external run, qualification, product edit, commit or push.

<a id="od7-200"></a>
### 200. One local C1 OFF calibration with CPU snapshots

**Accepted for observer feasibility in one block.** The [§199 proposal](od7-local-199/EXPERIMENT.md) covered a separate registration and exactly one local OFF block. The [result](od7-local-200/verification.json) does not enter the four-pair test. §195 remains at 1/4. No ON run was admitted.

#### 200.1 Registration and boundary checks

The [controller](../../../../scripts/imap/od7-h4-prime/local200/control200.py) launched three local members in an isolated network namespace. The [fixture](../../../../crates/hydracache-server/tests/support/imap_od7_local200.rs) enforced S2, placement C, R11, leader 2 in term 1, E, one connection per slot, owner reads of 128 bytes and seed 75007. The server digest remained `ad05b39e…f005`. The optimized fixture digest was `5810b5f3…f475`. CPU sampling was active while H6 markers were OFF. Both storage monitors recorded 36 samples above the 64 MiB reserve.

The [block path](../../../../crates/hydracache-server/tests/support/imap_od7_local194.rs) checked the roster and connections after 271 preload writes and before the first state GET. The two state checks each read 271 keys and agreed. Their 542 reads were outside the block ledger. Of 29,928 issued GETs, 1,792 were warm, 28,135 scored and one drained. The scored counts were 9,448 / 9,344 / 9,343. The two-second warmup and 30-second scoring window left 70,072 unused plan entries. Independent reconstruction matched the fixture p99 of 1,593,570 ns. This is a ledger check only. No replacement or second block ran.

#### 200.2 Clock coverage under load

| Interval | Observed ms | Registered limit ms |
|---|---:|---:|
| Helper launch to initial acknowledgement | 234.485 | 1,000 |
| Maximum of four sweeps | 7.103 | 16 |
| Prepared / before / after acknowledgement | 7.889 / 6.153 / 6.719 | 20 each |
| First boundary sweep start to clock bridge | 5.902 | 20 |
| First boundary sweep start to scheduled start | 25.902 | 40 |
| Drain to second boundary sweep finish | 5.854 | 16 |
| Flush acknowledgement | 2.433 | 10 |

The [timings](od7-local-200/timing.csv) include a fixed 20 ms lead after the bridge. The close request began 6,741,586 ns after drain and 14,558 ns after the second boundary acknowledgement. All members confirmed OFF at epoch 2 with zero H6 marker counts. The sweep midpoint interval was 32.027422 s, bounded by 32.022186 and 32.032659 s. This interval covers warmup, drain and boundary gaps. It cannot resolve a single stall.

#### 200.3 CPU coverage and interpretation

All four snapshots retained the same 69 threads and matched the names and CPU masks of the second §199 preflight by role. Six client threads and 21 threads per member included two grid threads per member on CPUs 2, 3 and 4 respectively. The placement program used CPU 7. The [sampling helper](../../../../scripts/imap/od7-h4-prime/local200/loaded200.py) had CPUs 0–7 available.

| Mandatory group | CPU ms | Runnable wait ms | Timeslices |
|---|---:|---:|---:|
| Client | 4,051.846 | 32.995 | 154,601 |
| Grid 0 | 4,950.427 | 71.007 | 80,628 |
| Grid 1 | 5,023.131 | 66.995 | 81,387 |
| Grid 2 | 7,038.062 | 68.750 | 94,581 |

[Group deltas](od7-local-200/groups.csv) show movement in all three counters for every mandatory group. Some individual threads were stationary. Per-GET figures use all 29,928 issues. [Process and summed thread ticks](od7-local-200/ticks.csv) differed by up to five ticks in one field at 100 Hz. Sampling skew reached 4.538 ms. Endpoint agreement cannot exclude transient threads. These observations establish coverage only. Neither observer cost nor the cause of block-to-block p99 variation can be estimated from this block.

#### 200.4 Review, preservation and next step

Selected Rust checks passed 18 with five ignored, plus the separate §199 tripwire. Clippy passed with the existing argument-count allowance. Python passed 30/30 on Windows and the controller and helper subset passed 17/17 on Linux. Before launch, review led to a cancellation path that publishes stop, allows up to 20 seconds for shutdown and preserves the export. Interruption tests used models. The [auditor](../../../../scripts/imap/od7-h4-prime/local200/audit200.py), independent raw checks and review agreed on the real block. Review verified 71 exported files.

The first offline replay failed because its expected input digest was the grid run ID. The corrected [reader](../../../../scripts/imap/od7-h4-prime/local200/replay200.py) verifies both values separately. The failed log is preserved. [Isolated replay](od7-local-200/REPLAY.md) reproduced four output files byte for byte from the first two archives of `c1-calibration-section-200-20261221`. See [checksums](od7-local-200/SHA256SUMS).

Keep these bounds for the [proposed eight-block check](od7-local-200/EXPERIMENT.md) under a fresh registration. [§201](od7-h3-fixture-and-h2-process-plan.md#od7-200-next) requires separate authorization for local GETs. Keep the four adjacent pairs within ±5% requirement, independent review and a separate decision before OFF/ON. ADR-0024, MAX_READ_WAIT of 500 ms and the latency budget are unchanged. No external run, qualification, product change, commit or push.

<a id="od7-201"></a>
### 201. Four local C1 OFF/OFF pairs with boundary CPU observations

**The evidence passed review. The stability gate failed, 0/4 within ±5%.** One registration completed all eight blocks without replacements. §195 remains a separate 1/4 control. No ON run was admitted.

#### 201.1 Scope and integrity

The [preregistered protocol](od7-local-200/EXPERIMENT.md) used three local S2 members, placement C, R11, leader 2 in term 1, E, one connection per slot, owner GET of 128 bytes and seed 75007. H6 event capture stayed OFF. The [series controller](../../../../scripts/imap/od7-h4-prime/local201/control201.py) used the §195 outer deadline of 600 seconds for eight 32-second blocks. All individual §200 limits remained in force. The optimized test binary was `ce8325c9…287d` and the server stayed at `ad05b39e…f005`. The process run took 279.718 seconds.

The [fixture](../../../../crates/hydracache-server/tests/support/imap_od7_local194.rs) checked initial and prepared connections and the [observer](../../../../scripts/imap/od7-h4-prime/local201/loaded201.py) checked thread identity before each first state GET. All 16 OFF epochs were verified against all three members. Commit advanced by exactly 271 between consecutive blocks. Each block used 271 preload PUTs and two 271-key readbacks outside its ledger. Of 211,691 issued GETs, 12,926 completed during warmup, 198,757 scored and eight drained. Both reserve logs had 278 observations above the 64 MiB floor.

#### 201.2 Stability and sensitivity

| Pair | p99 ms | Full change | Pairwise common IDs | Both sides ≤5 ms on common IDs | Lower throughput in the slower block |
|---|---:|---:|---:|---:|---:|
| 1→2 | 1.713 → 2.711 | +58.28% | +58.34% | +55.54% | 30/30 seconds |
| 3→4 | 3.120 → 2.158 | −30.84% | −30.68% | −27.94% | 23/30 seconds |
| 5→6 | 1.664 → 2.590 | +55.68% | +55.42% | +49.63% | 25/30 seconds |
| 7→8 | 2.532 → 1.869 | −26.19% | −25.52% | −24.12% | 25/30 seconds |

Only the [full scored distributions](od7-local-201/ledger201.json) determined admission. The [21,053 IDs common to all eight blocks](od7-local-201/common.csv) gave +56.52%, −30.68%, +24.14% and −26.46%. Pair 5→6 was sensitive to the population but stayed outside the gate. All three [slots](od7-local-201/slots.csv) moved in the same direction in every pair. The slower block completed fewer GETs in 103 of 120 [aligned seconds](od7-local-201/seconds.csv).

The [176 GETs over 5 ms](od7-local-201/pauses.csv) included a maximum of 33.225 ms in block 2. Removing the affected IDs from both sides did not restore any pair. On matched IDs the SDK call interval accounted for 92.24–93.26% of the difference in summed elapsed time. This is a ratio of sums. It cannot attribute a proportion of p99 or isolate server time.

#### 201.3 Timing and scheduler evidence

The [17 controller journals](od7-local-201/verification.json) covered one initial observation and eight prepared, before and after sequences. All 25 snapshots retained 69 threads. The placement program used CPU 7 and the helper retained CPUs 0–7. [Maximum times](od7-local-201/timing.csv) in ms were 617.343/1,000 for launch to initial ACK, 6.824/16 for a sweep, 11.086/20 for a normal snapshot ACK, 27.016/40 before start, 6.251/16 after drain and 3.064/10 for a flush ACK. No threshold was relaxed.

| Pair | CPU per GET | CPU per second | CPU per timeslice | Grid runnable wait per GET | Client runnable wait per GET |
|---|---:|---:|---:|---:|---:|
| 1→2 | +58.58% | +22.92% | +48.00% | +177.31% | +41.13% |
| 3→4 | −25.56% | −13.55% | −21.65% | −41.65% | +25.04% |
| 5→6 | +22.82% | +6.78% | +19.61% | +57.57% | −1.09% |
| 7→8 | −15.02% | −5.88% | −15.24% | −32.67% | −3.15% |

[CPU totals](od7-local-201/totals.csv) include client, grid and other member threads. Per-GET denominators include warmup and drain. Per-second rates use the sweep midpoint span. The [seven groups](od7-local-201/cpu.csv) all tracked p99 by both CPU measures in every pair. Their aggregate timeslices per GET changed by −4.99% to +7.15%. The larger change was in mean execution time per timeslice. Both user and system time per GET derived from [process ticks](od7-local-201/ticks.csv) agreed in direction. Combined process time differed from summed scheduler runtime by less than 0.5 µs per GET in each block. Single-field process versus thread differences reached seven ticks at 100 Hz with up to 5.187 ms sampling skew.

[Runnable wait](od7-local-201/directions.csv) tracked p99 for each server group in all four pairs, for the client in two pairs per GET and one per second. The +177.31% grid change in pair 1→2 was from 7.62 to 21.14 µs per GET. An aggregate mean across concurrent threads cannot explain a tail percentile by subtraction. These are associated changes in one series. The observations cannot distinguish additional work from slower execution, virtual CPU scheduling or observation cost.

#### 201.4 Review and decision

Review added stop checks before each state read and rejection of empty, substituted and interrupted exports. The cancellation model exercised the permit function. No live interruption was injected. An intermediate controller test used missing simulated pins and was corrected before the run. The final Rust selection passed 19 tests plus the §199 tripwire, with six ignored. Clippy passed with the prior argument-count allowance. Python passed 16 tests on Windows and 15 on Linux. Five additional ledger tests covered the admission boundaries and invalid inputs.

Independent checks verified 274 files, all eight blocks and the [pair contrasts](od7-local-201/effects.csv). [Isolated replay](od7-local-201/REPLAY.md) reproduced 13 files byte for byte from the first two archives of `c1-cpu-pairs-section-201-20261221`. See [checksums](od7-local-201/SHA256SUMS).

Keep OFF/ON closed. [§202](od7-h3-fixture-and-h2-process-plan.md#od7-201-next) starts with [thread contributions and sensitivity to the sampled interval](od7-local-201/EXPERIMENT.md). A new GET series requires separate authorization. Keep R11, the four-pair ±5% gate, ADR-0024, MAX_READ_WAIT of 500 ms and the latency budget unchanged. No external run, qualification, product change, commit or push.

<a id="od7-202"></a>
### 202. Thread contributions, changing completion rates and the limits of WSL attribution

**Offline review accepted. The §201 gate remains 0/4.** We reused the existing eight OFF blocks, with separate historical controls. No live probes, fixed-work loops, new GETs or external runs occurred. [Selection rules](od7-local-202/METHOD.md) were frozen before segmentation. The full-block direction and the sensitivity of 5→6 were known, so these contrasts are descriptive.

#### 202.1 Thread contributions

The [reader](../../../../scripts/imap/od7-h4-prime/local202/threads202.py) recovered 3,864 deltas from 69 threads, seven fields and eight blocks. The 16 boundary snapshots cover warmup, drain and observation gaps. Per-GET denominators include all 211,691 issues. The [group replay](od7-local-202/thread-summary.json) matched 392 CPU, 196 direction and 64 tick rows. Ten threads recorded no CPU increase and one increased in only one or two blocks. Forty-three showed no involuntary switches and four showed them in only one or two blocks. These were observed zeros, distinct from missing counters.

| Pair | Total CPU change µs/GET | Grid drive | Tokio workers | Other | Aggregate system share |
|---|---:|---:|---:|---:|---:|
| 1→2 | +607.96 | +297.04 | +284.77 | +26.15 | 21.83 → 28.67% |
| 3→4 | −415.33 | −205.66 | −193.56 | −16.11 | 27.58 → 21.74% |
| 5→6 | +240.22 | +135.86 | +94.47 | +9.88 | 21.54 → 23.97% |
| 7→8 | −195.01 | −108.22 | −77.43 | −9.35 | 23.48 → 22.09% |

The three witnessed grid drive threads and 27 threads named `tokio-rt-worker` accounted for [95.21–96.12% of the CPU change](od7-local-202/cpu-contributions.csv) and [96.35–96.79% of CPU itself](od7-local-202/cpu-baseline.csv). These shares give no evidence of a disproportionate contribution. Recorded CPU masks constrain where a thread may run. They do not establish residency. Thread names alone cannot identify individual tasks.

[Removing the same highest-CPU TID](od7-local-202/thread-sensitivity.csv) from both sides of each group and pair preserved the p99 direction for CPU per GET and per second in 28/28 comparisons. The TID was chosen by combined raw CPU across both blocks, breaking ties by lower TID. In grid groups this removed about 99.7–99.8% of CPU, leaving only about 12–19 ms per block. The seven groups in a pair are dependent. This sensitivity check cannot simulate removing a thread from a running server.

The [system fraction](od7-local-202/process-mix.csv) uses four processes' system ticks divided by user plus system ticks. It rose in every slower block, independent of the GET denominator. A single exact multiplier for both observed tick classes cannot fit that change. Individual processes differ. In 7→8 the client fraction rose from 40.00% to 42.03% while the aggregate fell. Work mix, background work, quantization and execution speed remain possible contributors.

#### 202.2 Sustained slowdowns and matched IDs

The [timing replay](../../../../scripts/imap/od7-h4-prime/local202/pace202.py) used 30 completion bins after warmup and recalculated each ten-second p99 from individual operations. A sustained episode required at least three consecutive seconds with at least 10% fewer completions in the slower full-block arm. Each p99 change below is second versus first in registration order.

| Pair | Slower block | Sustained seconds | First 10 s | Middle 10 s | Last 10 s |
|---|---:|---|---:|---:|---:|
| 1→2 | 2 | 1–23, 26–29 | +115.95% | +57.65% | +21.49% |
| 3→4 | 3 | 1–10, 15–18 | −49.93% | −32.96% | +2.65% |
| 5→6 | 6 | 15–19, 22–30 | +3.51% | +37.04% | +171.40% |
| 7→8 | 7 | 3–7, 14–18 | −36.88% | −36.25% | +8.24% |

[Episode coverage](od7-local-202/episodes.csv) was 65/120 aligned seconds, or 82 and 63 seconds at the 5% and 15% sensitivity thresholds. Nine of 66 seconds with a p99 increase of at least 25% lay outside the primary episodes. The final third reversed direction in two pairs. The [historical controls](od7-local-202/windows.csv) yielded 11/120 sustained seconds in §195 and 0/30 for §191 C windows 11 and 14. They share the plan, server, placement and scoring boundaries. Registration, fixture build and monitoring differ. No pooled admission or observer cost estimate follows.

In [pair 5→6](od7-local-202/pair56.svg), the full change was +55.68%, the 23,861 pairwise common IDs gave +55.42% and the 21,053 IDs common to all eight blocks gave +24.14%. The [additional 2,808 IDs](od7-local-202/id-ranges.csv), 22,867–25,674, completed at 22.814–25.828 s in block 5 and 25.022–29.999 s in block 6. Their p99 rose from 1.617 to 6.736 ms. Of 238 values strictly above each arm's pairwise p99, they accounted for 23 in block 5 and 207 in block 6. All 56 GETs over 5 ms in block 6 fell in the last three seconds. Removing only these IDs still left +49.63%. Matching operation IDs controls key order but can discard a different time interval in each block. No CPU delta was assigned to a subinterval.

#### 202.3 What remains unknown and how to test it

The [environment evidence](od7-local-202/verification.json) shows 100 ticks per second in §201 and a different boot from the §197 WSL2 observation. The [§191 probe](../../../../scripts/imap/od7-h4-prime/local191/d1_observe.py#L87) found no perf executable in PATH and recorded no frequency readings on guest CPUs 5–7. It did not determine current hardware event availability. The archives contain no matched retired instruction, cycle or host vCPU execution measurements. Neither CPU frequency nor WSL scheduling is an established cause.

[§203](od7-h3-fixture-and-h2-process-plan.md#od7-202-next) proposes [one fixed-work control](od7-local-202/EXPERIMENT.md) before considering further GETs. Its [24-position design](od7-local-202/control-design.json) and synthetic receipt checks are ready. A live collector and separate run authorization remain outstanding. User-only events cannot cover the observed kernel component. The proposed measurement checks leave the four-pair ±5% gate unchanged.

Independent review confirmed the thread deltas, all four pair decisions and the time and ID contrasts. The [isolated replay](od7-local-202/REPLAY.md) matched 2,176 published GET fields, passed 14 tests and reproduced 18 files byte for byte. The preserved kit is `c1-thread-analysis-section-202-20261221`. See [checksums](od7-local-202/SHA256SUMS). OFF/ON remains closed. No product edits, qualification, budget or contract changes, commit or push.

<a id="od7-203"></a>
### 203. Fixed-work collector and the first hardware event failure

**The stop is verified. The hardware comparison is incomplete.** The owner authorized one 24-position local control under [§6.1.4р](od7-h3-fixture-and-h2-process-plan.md#od7-202-next). We issued two empty positions on guest CPU 2. Only A completed. No nonempty work, IMap, GET, ON, external run or qualification occurred. No product code, settings, contracts or latency limits changed. No commit or push.

#### 203.1 Registration and boundaries

The [sealed registration](od7-local-203/sealed.json) binds the unchanged [design](od7-local-202/control-design.json), source, binary, [disassembly](od7-local-203/work203.asm), importer and independent references. GCC 13.3.0 retained the zero branch and dependent recurrence. The [collector](../../../../scripts/imap/od7-h4-prime/local203/collector203.c) uses one worker thread. For B it opens a fresh per-thread user-only instructions and cycles group before the outer clocks, with enable, disable and read inside the outer interval. The [controller](../../../../scripts/imap/od7-h4-prime/local203/control203.py) writes each frame before [validation](../../../../scripts/imap/od7-h4-prime/local203/verify203.py) and releases one position at a time.

#### 203.2 Observed prefix

| Position | [Raw observations](od7-local-203/raw.jsonl) | Decision |
|---|---|---|
| 1 · A · 0 | Result 1, CPU 2 at both boundaries. Outer monotonic / thread CPU 1,088 / 757 ns. Inner 53 / 307 ns. | Valid empty control. Inner CPU brackets the monotonic reads. These spans have different boundaries. |
| 2 · B · 0 | Same boot and TID, CPU 2 before opening. Direct perf_event_open for instructions returned ENOENT (2) before the outer interval. No result or group data. | Native exit 1. No cycles open was attempted. |
| 3–24 | No more [requests](od7-local-203/requests.txt) | Unissued. No replacements or clocks-only continuation. |

[Environment](od7-local-203/environment.json) · [Identity](od7-local-203/case.json) · [Decision](od7-local-203/result.json)

ENOENT can indicate an invalid type or an unsupported generic event. [Linux perf_event_open(2)](https://man7.org/linux/man-pages/man2/perf_event_open.2.html) The requested hardware event was unavailable in this configuration. The absent perf executable was outside this syscall path. The sampled CPU PMU type and frequency paths yielded no readings. [Windows inventory](od7-local-203/host-inventory.json) found counter classes but supplied no guest mapping or aligned samples. The exact host cause, effective speed, observation cost and vCPU scheduling remain unknown. Neither C1 attribution nor a hardware pass follows.

#### 203.3 Independent acceptance and next decision

The tester independently matched all ten registered digests and six build digests and recovered the empty intervals. Review accepted the stop. [Isolated replay](od7-local-203/isolated-replay.txt) reproduced the decision, 16 passing tests and [13 rejected mutations](od7-local-203/mutations.json). [Evidence and replay instructions](od7-local-203/README.md) · [Checksums](od7-local-203/SHA256SUMS).

[§204](od7-h3-fixture-and-h2-process-plan.md#od7-203-next) proposes a separate clock-only experiment subject to owner approval. It could compare fixed-work elapsed and thread time without providing instruction counts or a physical frequency. [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-203) and [pipeline status](od7-pipeline-status.md#od7-status-203) retain the §201 outcome of 0/4. OFF/ON remains closed.

<a id="od7-204"></a>
### 204. A mirrored clock-only series on one guest CPU

**Accepted as one complete local diagnostic series.** All 24 positions returned the expected values. In the second half, median thread time was 11.33% higher for 10 million iterations and 7.27% higher for 20 million. One visible guest scheduling episode cannot account for the direction across the other pairs. The cause of the broader shift remains open.

#### 204.1 Scope and evidence

The owner authorized one [separate clock-only control](od7-h3-fixture-and-h2-process-plan.md#od7-203-next). The §203 hardware stop stands. The [registration](od7-local-204/sealed.json) binds the [24 positions](od7-local-204/design.json), source, binary, [loop disassembly](od7-local-204/work204.asm), references, importer and primary analysis. The [collector](../../../../scripts/imap/od7-h4-prime/local204/collector204.c) made no hardware event calls. Each result was checked against an affine composition and a separate power formula. The [controller](../../../../scripts/imap/od7-h4-prime/local204/control204.py) persisted each receipt before [validation](../../../../scripts/imap/od7-h4-prime/local204/verify204.py) and issued no replacements.

The [worker](od7-local-204/case.json) stayed on guest CPU 2 at all 48 snapshots with one TID and one [boot](od7-local-204/environment.json). Each half contained four positions per length. With N = 10 million, the first half used 012 120 201 021 in units of N. The second reversed it. The [requests](od7-local-204/requests.txt) and [raw receipts](od7-local-204/raw.jsonl) cover 240 million iterations. [Exit and digests](od7-local-204/result.json).

#### 204.2 Observed changes

[Per-position durations and ns per iteration](od7-local-204/positions.csv) · [Ranges and medians](od7-local-204/medians.csv) · [Ratios](od7-local-204/ratios.csv)

| Clock and boundaries | Median N, ms, first → second | Median 2N, ms, first → second | First half 2N/N, raw → blank adjusted | Second half 2N/N, raw → blank adjusted |
|---|---:|---:|---:|---:|
| Inner monotonic | 4.356 → 4.848 | 8.752 → 9.519 | 2.009251 → 2.009261 | 1.963585 → 1.963595 |
| Inner thread | 4.356 → 4.850 | 8.753 → 9.390 | 2.009266 → 2.009321 | 1.935968 → 1.936017 |
| Outer monotonic | 4.358 → 4.852 | 8.754 → 9.522 | 2.008745 → 2.008937 | 1.962690 → 1.962868 |
| Outer thread | 4.358 → 4.851 | 8.754 → 9.391 | 2.008818 → 2.008952 | 1.935832 → 1.935951 |

The [analysis](../../../../scripts/imap/od7-h4-prime/local204/analysis204.py) subtracts each half's own median zero-length interval from both medians before division. All denominators were positive. These are descriptive ratios. The hardware thresholds do not apply.

An [exploratory check](od7-local-204/mirrors.csv) added after inspection pairs positions i and 25 − i. All eight nonempty pairs took longer in the second half on all four measures. The median paired increase in inner thread time was 11.05%. The [plot](od7-local-204/mirrors.svg) shows the spread. These pairs share a single run.

Only position 14 had an involuntary switch and positive guest queue time (551,356 ns). Its outer monotonic interval exceeded thread time by 551,532 ns. The nearby values are consistent with a local delay. The [scheduler snapshots](od7-local-204/totals.json) are wider than the timed work. Dropping pair 11→14 preserves the direction in 7/7 remaining nonempty pairs.

The 249.878 ms span comprises 110.150 ms of outer intervals and 139.728 ms between positions (55.92%). The 23 gaps include controller work and unassigned time. They are excluded from the per-position durations. This short record cannot identify physical frequency, WSL causality, hardware observation cost or C1 drift.

#### 204.3 Acceptance and next question

Independent review confirmed all 96 durations, 168 counter deltas and 23 gaps. [Isolated replay](od7-local-204/isolated-replay.txt) reproduced six files byte for byte, eight tests passed and [20 mutations](od7-local-204/mutations.json) were rejected. [Evidence, checksums and instructions](od7-local-204/README.md).

[§205](od7-h3-fixture-and-h2-process-plan.md#od7-204-next) proposes comparing controlled gaps with immediate issue on one common path under separate authorization. [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-204) and [status](od7-pipeline-status.md#od7-status-204) retain §201 at 0/4. OFF/ON remains closed. No IMap, GET, external run, qualification, product or contract change, commit or push.

<a id="od7-205"></a>
### 205. Eight clock-only repeats with scheduled and immediate issue

**Accepted as a complete diagnostic comparison. The §204 slowdown did not repeat consistently.** Longer gaps were achieved in all four pairs. Both work sizes slowed in the second half of one of four A series and none of four B series. The direction of the paired effect varied. These observations cannot establish a zero effect, a host cause or C1 stability.

#### 205.1 Registered design and actual timing

The owner authorized eight local series of 24 positions under [§6.1.4т](od7-h3-fixture-and-h2-process-plan.md#od7-204-next). The [registration](od7-local-205/sealed.json) binds 19 files, the §204 binary and the order ABBA BAAB. Each series used a fresh single-threaded worker on guest CPU 2 in one [Linux boot](od7-local-205/environment.json). Both modes used the same Linux storage path and per-position checks. The [controller](../../../../scripts/imap/od7-h4-prime/local205/control205.py) verified each series export before proceeding. The [seven intervals](od7-local-205/launches.csv) from observed exit to the next launch call were 1.000124–1.000614 s against a preselected one-second minimum. All 192 positions and 1.92 billion iterations completed without replacement.

In A, each next issue was due at the previous actual outer finish plus its [§204 gap](od7-local-204/positions.csv). No delay carried forward. B issued immediately after the same checks. The [timing replay](od7-local-205/timeline.csv) reconciles all 184 intervals. For all 92 A deadlines the controller was ready on time. Median issue lateness was 0.212 ms and maximum issue lateness 0.609 ms. The outer start lagged the target by a median 0.429 ms and at most 1.237 ms. [Gap components](od7-local-205/gap_parts.csv) include time from readiness to the target separately from overshoot.

#### 205.2 Repeatability and signed contrasts

The unit of replication was a series. Each [shift](od7-local-205/shifts.csv) is 100 × (second-half median / first-half median − 1), with four positions per length per half. Positive means slower. Both lengths had to show positive inner thread shifts in every series of a mode to reproduce the pattern. A directional pause effect required larger observed A median and total gaps in every pair followed by a common nonzero sign of A minus B in all four pairs for that measure.

| Series | Gap median / total, ms | Inner thread shift, N | Inner thread shift, 2N |
|---|---:|---:|---:|
| 1 A | 5.444 / 149.618 | +4.48% | −1.57% |
| 2 B | 0.580 / 13.305 | −2.28% | −2.04% |
| 3 B | 0.547 / 17.579 | −23.34% | −1.80% |
| 4 A | 5.353 / 147.152 | −0.79% | −3.35% |
| 5 B | 0.554 / 12.794 | −5.67% | −1.81% |
| 6 A | 5.547 / 152.772 | +0.32% | +2.03% |
| 7 A | 5.463 / 151.472 | −15.64% | −3.01% |
| 8 B | 0.573 / 14.934 | −10.31% | +0.23% |

[Series](od7-local-205/series.csv) · [Plot](od7-local-205/shifts.svg) · [Medians](od7-local-205/medians.csv) · [Spread](od7-local-205/spread.csv)

| Pair in run order | A−B, N, percentage points | A−B, 2N, percentage points |
|---|---:|---:|
| 1 A → 2 B | +6.763 | +0.475 |
| 3 B → 4 A | +22.546 | −1.549 |
| 5 B → 6 A | +5.989 | +3.843 |
| 7 A → 8 B | −5.330 | −3.243 |

[All contrasts](od7-local-205/pairs.csv) · [Contrast ranges](od7-local-205/pair_spread.csv). Both separation criteria passed in 4/4 pairs. Only A6 slowed on both lengths. The signs of the contrasts agreed across inner and outer thread and monotonic clocks, with 3/4 positive at N and 2/4 at 2N. The large positive contrast at N in pair 3–4 reflects a much larger decrease in B3. Both series sped up at N.

#### 205.3 Sensitivity and decision

In [positions](od7-local-205/positions.csv) 2 of A7 and B8 the first nonempty work took 14.832 and 14.844 ms of inner thread time after gaps of 9.868 and 1.382 ms. Neither wider snapshot recorded a queue increment or a switch. Three involuntary switches occurred elsewhere, in A1 and A6. Removing positions [2 and 23 together](od7-local-205/sensitivity.csv) from every series preserved the mixed signs. All [32 leave-one-mirror-pair-out checks](od7-local-205/omit_pairs.csv) also retained both signs. These are exploratory checks after inspection, with the original decisions unchanged.

Independent review confirmed all 19 input digests, [48 exports](od7-local-205/campaign.json), 192 receipts, 184 timelines, 64 shifts and 32 contrasts. [Isolated replay](od7-local-205/isolated-replay.txt) reproduced all 15 outputs byte for byte and passed 12 tests. [Evidence and instructions](od7-local-205/README.md).

[§206](od7-h3-fixture-and-h2-process-plan.md#od7-205-next) proposes an offline review of position effects and the limits of transfer to C1. [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-205) and [status](od7-pipeline-status.md#od7-status-205) retain §201 at 0/4. OFF/ON remains closed. No IMap, GET, hardware events, external campaign, qualification, product or contract change, commit or push.

<a id="od7-206"></a>
### 206. First-position effects, longer slowdowns and the route to OD-7 closure

**The beginning of a block cannot account for the full C1 difference.** After removing ten scored seconds for sensitivity analysis, the original slower block still completed fewer operations and had higher p99 on every slot in every pair. The §201 gate remains 0/4. The cause of the shared slowdown is unresolved. End the fixed-work branch here and address measurement admission before requesting another campaign.

#### 206.1 Fixed-work observations

The [method](od7-local-206/METHOD.md) and its [digest](od7-local-206/protocol.json) were recorded before this replay. The large first observations in A7/B8 and the elevation in B3 were already known. The [two boots and storage paths](od7-local-206/fixed-positions.csv) remain separate. The §204 process launch boundary is unavailable.

| Series | First N, thread ms | Relative to the other seven N in that series | Relative to seven other series at position 2 | Next 2N, thread ms | Relative to other series at position 3 |
|---|---:|---:|---:|---:|---:|
| A7 | 14.832 | 3.382× | 3.145× | 8.783 | 1.013× |
| B8 | 14.844 | 3.311× | 3.148× | 9.175 | 1.059× |
| B3 | 4.716 | 0.797× | 0.944× | 11.533 | 1.331× |

[First-position comparisons](od7-local-206/fixed-first.csv). A7 and B8 reached position 2 at 12.480 and 6.575 ms from the launch call, after 9.868 and 1.382 ms gaps. The wider snapshots recorded no increase in guest queue time or context switches at either position. Their next 2N values were within 10% of the respective peer medians.

B3 exceeded its position-matched reference by at least 10% at 13 of 16 nonempty positions on both inner clocks. [Twelve in sequence](od7-local-206/fixed-episodes.csv) from position 3 through 20 spanned 126.585 ms including gaps. Their inner thread intervals summed to 111.607 ms. Positions 21 and 22 returned near the peer medians before another rise at 23. At 20%, B3 still had 11 elevated positions, versus just position 2 in A7 and B8. [Threshold sensitivity](od7-local-206/fixed-coverage.csv) · [Peer exclusions](od7-local-206/peer-omissions.csv).

Dropping the entire A7/B8 pair leaves three positive A−B contrasts at N. Dropping each of the other pairs leaves mixed signs. All four omissions at 2N leave mixed signs. [Run-pair exclusions](od7-local-206/pair-omissions.csv) answer a different question from the [within-series omissions](od7-local-205/omit_pairs.csv). Keep the original result. Order and preceding length are coupled.

#### 206.2 C1 after the beginning of each scored interval

We reconstructed 198,757 scored GETs from eight §201 ledgers. The normal two-second warmup was excluded first. Windows use completion times and p99 uses scheduled start to primary reply, ranked over individual requests. The slower side was fixed by full-block p99. The deficit is one minus slower completions divided by faster completions. Signed p99 changes retain original pair order.

| Pair | Slower block | Rate deficit in first scored second | Rate deficit in remaining 29 s | p99 change in remaining 29 s | p99 change in last 20 s |
|---|---:|---:|---:|---:|---:|
| 1→2 | 2 | 40.53% | 20.51% | +52.60% | +37.10% |
| 3→4 | 3 | 29.41% | 12.71% | −31.03% | −20.57% |
| 5→6 | 6 | 2.57% | 14.56% | +57.09% | +86.98% |
| 7→8 | 7 | 0.78% | 10.97% | −26.78% | −21.75% |

[Per-slot cuts](od7-local-206/c1-cuts.csv) · [Counts](od7-local-206/c1-summary.csv) · [Episodes](od7-local-206/c1-runs.csv) · [Chart](od7-local-206/comparison.svg). After removing 0.3, 1, 3, 5 or 10 s the slower side retained the lower rate and higher p99 in all 12 slot comparisons. Requiring at least three consecutive complete seconds with a deficit of at least 10% gave 63/116 paired seconds after the first second and 40/80 after ten seconds. Pair 5→6 includes episodes at seconds 15–19 and 22–30 despite little difference at the start.

These cuts are descriptive. A §205 series lasted at most 271.372 ms. Block-level CPU counters in §201 cover warmup, drain and observation overhead. They cannot assign CPU to a given second or GET. Neither a shared mechanism nor a correction factor for C1, CPU frequency or WSL attribution follows.

#### 206.3 Decision and release dependencies

The [closure review](od7-local-206/CLOSURE.md) identifies two gaps independent of local timing noise.

1. The [real I5 join](../../../../scripts/imap/od7-h4-prime/local189/join.py#L184) withholds the budget and verdict. The [older arithmetic](../../../../scripts/imap/od7-h4-prime/local188/i5_cells.py#L208) is synthetic. Resolve how per-cell paired D1 observations map to the [single local p99 per report run](../../../../crates/xtask/src/imap_latency_budget_075.rs#L577).
2. The [runner](../../../../crates/xtask/src/imap_od7_run_075.rs#L148) registers diagnostic evidence, the [fixture](../../../../crates/hydracache-server/tests/support/imap_od7.rs#L340) lacks qualified member RTT and the [replayer](../../../../scripts/imap/od7_verify_fixture.py#L430) blocks publication. Preserve those safeguards. A release profile needs a separately reviewed path with actual member RTT evidence and a defined [R9 build configuration](../../../../crates/hydracache-server/src/lib.rs#L55).

[§207](od7-h3-fixture-and-h2-process-plan.md#od7-206-next) proposes offline admission and rejection models before live testing. Under separate approval, establish the paired local baseline, reproducible controls and observer cost. Progress from six diagnostic owner cells to 36 reads, decide on the residual, then qualify the frozen candidate separately across 144 single-host and 48 multi-host cells. Both receipts are required by the [release gate](../../../../crates/xtask/src/imap_latency_budget_075.rs#L535). The [budget](latency-budget.json#L9) remains open.

Independent review confirmed 176 cuts, 60 episode summaries, 144 nonempty positions and 216 reference checks. [Replay from the NAS copies](od7-local-206/isolated-replay.txt) reproduced all ten files byte for byte and passed eight tests. [Evidence](od7-local-206/README.md) · [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-206) · [Status](od7-pipeline-status.md#od7-status-206). No new workload, external stand, product change, qualification, commit or push.

<a id="od7-207"></a>
### 207. I5 admission, paired D1 and R9 evidence, and receipt publication

**22 December 2026. Offline model accepted. OD-7 remains open.** The [six owner GET models](od7-local-207/admission.json) exercise the boundary of the existing read budget at 200 µs. No real L, R, observer cost or measurement was accepted. Both [official entries](latency-budget.json#L120) remain `not_run`.

#### 207.1. Why the distinction matters

The [replay](../../../../scripts/imap/od7-h4-prime/local207/replay207.py) checks the build, registration, S2, R11, ladders, operation IDs, release and reply boundaries, drain, paired local inputs, journal, idle, canonical write and six loaded read windows. A [second implementation](../../../../scripts/imap/od7-h4-prime/local207/independent207.py) recomputed 60,000 synthetic GETs, the six D1 ranks and pooled R9 ranks from direction buckets. Both implementations agree before rounding. Read limits use L + 2 × idle R + 300,000 ns. The zero fsync coefficient still requires storage evidence.

| Owner payload | L, ns | Idle R, ns | Limit, ns | GET p99 in inflight_1, util_50, util_80 order, ns | Signed margins, ns |
|---|---:|---:|---:|---|---|
| 128 B | 80,000 | 200,000 | 780,000 | 779,999 / 780,000 / 780,001 | +1 / 0 / −1 |
| 4 KiB | 120,000 | 200,000 | 820,000 | 820,001 / 820,000 / 819,999 | −1 / 0 / +1 |

Equality passes. A 1 ns miss fails. The ±5% repeatability band has no place in that comparison. [Substituting](od7-local-207/independent-arithmetic.json) one minimum, maximum or mean L changes two, one or three decisions respectively. The mean hides the 128 B util_80 miss and invents two misses at 4 KiB. Loaded R in place of idle hides both misses. These constructed examples establish non-equivalence only.

[All 53 faults](od7-local-207/rejections.csv) withheld the joint result with null limits, margins and verdicts. The model tests 28 individual content failures independently of the hash check and 25 faults at the receipt boundary. [Positive paired-method and cost decisions](od7-local-207/assumptions.json) are assumed external inputs. Bucket counts and ranks cannot establish per-RPC timing, TLS identity, the .74 bootstrap or real observer overhead.

#### 207.2. Historical stops and registration capacity

[Replay of 19 pinned inputs](od7-local-207/history-summary.json) checked archived summaries, including the reported intervals and ranks. In §189 both util_80 windows stopped on `direction_busy` at 8,197 and 6,896 confirmed RTTs. Outstanding work grew from 3 to 394 and 2 to 65 respectively. The 128 B OFF control also had boundary and drain failures. [Nine rows](od7-local-207/history-withheld.csv) still have no budget. The two 10,002-sample windows in §190 did not admit R9 overhead. [D1](od7-local-207/history-d1.csv) remained 0/6 in each of §§190–191. [OFF/OFF](od7-local-207/history-pairs.csv) remained 2/4 in §190 and 0/4 in §201. No historical raw latency distribution was regenerated.

The [endpoint](../../../../crates/hydracache-server/src/od7_rtt.rs#L129) retains 32 distinct run and load-state pairs per direction. The [window protocol](../../../../crates/hydracache-server/src/od7_r9_window.rs#L304) uses three runs. With a shared idle and a canonical owner write at 128 B util_50, six read windows need 24 slots. Separate idle windows would need 39. Twelve reads across both routes with one idle and one write need 42. Predeclare independent groups with their own reference windows and fresh identities before extending coverage. Count failed windows and cost controls too. Never assemble a passing series from successful fragments.

#### 207.3. Owner decisions and publication

Prefer a versioned cell-to-D1 mapping. The [runner](../../../../crates/xtask/src/imap_od7_run_075.rs#L240) passes the same input to every scenario and [v1](../../../../crates/xtask/src/imap_latency_budget_075.rs#L577) has one local p99 per scenario. The loaded report field covers the canonical write. Keep read-specific background evidence separately. Agree on a minimal, default-off R9 capability in the shipping candidate before comparing binaries. The existing [trace feature](../../../../crates/hydracache-server/Cargo.toml#L15) does not establish that equivalence. Require a suitable isolated environment, accepted paired D1, four consecutive adjacent OFF/OFF pairs within ±5%, independent review and separate authorization before OFF/ON. Measure R9 cost separately from H6.

The [publication model](od7-local-207/publication-results.csv) checked exact key coverage, arithmetic, origin, canonical model hashes, source and build identity and owner decisions. One hypothetical complete 144 + 48 example and 17 failures all remain non-publishable. The [diagnostic replay block](../../../../crates/xtask/src/imap_od7_run_075.rs#L403) stays in place. A future release path needs actual file digests, independently checked provenance, full B4 and D4 on the frozen candidate and owner acceptance. Prepare multi-host D1–D3 separately, including client RTT accounting, three journal probes and a dedicated launcher.

Testing caught double numbering of background windows. Review caught a read background scheduled before saturation and an impossible B4 idle floor. The original cases were preserved, all three corrected and the model re-reviewed. [Isolated replay from NAS](od7-local-207/isolated-replay.txt) regenerated all 81 inputs by decompressed hash, matched 14 outputs byte for byte and passed 15 tests. No workload, external stand, product change, qualification, commit or push.

[Evidence](od7-local-207/README.md) · [Decision options](od7-local-207/DECISIONS.md) · [Next step](od7-h3-fixture-and-h2-process-plan.md#od7-207-next) · [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-207) · [Pipeline](od7-pipeline-status.md#od7-status-207).

<a id="od7-208"></a>
### 208. Cell-specific D1 and preregistered R9 groups

**22 December 2026. Model accepted.** The owner approved the three §207 directions. Bind a versioned D1 reference per cell, isolate a default-off R9 capability in the candidate and preregister independent groups without raising the replay limit. The candidate itself was not changed. [Evidence](od7-local-208/README.md) · [Readiness](od7-local-208/READINESS.md).

#### 208.1. One scenario per RTT

| Synthetic campaign | Scenarios | Registrations | R9 windows | Independently matched cells |
|---|---|---:|---:|---:|
| Pilot | 200 µs, owner | 1 | 8 | [6/6](od7-local-208/pilot-second.json) |
| Extended reads | 200, 500, 1,000 µs, owner and non-owner groups within each RTT | 6 | 48 | [36/36](od7-local-208/reads-second.json) |

The pilot supplies no cells to the second campaign. The [model](../../../../scripts/imap/od7-h4-prime/local208/campaign208.py) checks the expected passport, evidence seal, build, host, boot identity, modeled placement, process generation, storage and cell receipts. The cyclic placement is synthetic. It cannot certify live S2 or R11. [All 22 join faults](od7-local-208/join-controls.json) withheld the aggregate. A complete case one ns above the limit produced a miss.

Each group has two sets of three B74 calibrations, one per payload size. Each cell has six A/A and six A/B pairs. Seed 75007 starts with b then a. The [second calculation](../../../../scripts/imap/od7-h4-prime/local208/independent208.py) recovered L at rank 148,500 of 150,000 compact candidate samples per cell and idle R at rank 9,902 of 10,002 per window. It matched [all rows](od7-local-208/cells.csv) including the two-hop and three-hop limits. The models deliberately use equality and one ns of headroom. Twelve cells at 1,000 µs exceed the separate 2 ms read reference ceiling. No throughput or latency claim follows. GET p99, paired intervals, allocation and storage evidence are synthetic inputs.

#### 208.2. Registration lifetime and corrective review

One idle, one canonical owner write at 128 B util_50 and six read backgrounds use [24 of 32 slots](od7-local-208/r9-capacity.json) per direction. The controller reserves three successive phases per complete window and retains the issued prefix on failure. Two extra cost windows would use 30 slots. The primary passport excludes them. A stopped prefix at 32 stays incomplete. [33 slots](od7-local-208/r9-model-results.json), 39 with per-cell idle and 42 for both routes under one registration exceed capacity. Never continue a stopped group or import a successful fragment from a retry.

Review found incorrect pair order, inconsistent calibration within a size, ladder overlap with idle and impossible directional tails. The loaded warmup boundary was also tightened. [Both readers rejected all five mutations](od7-local-208/verification.json) with refreshed hashes. Sixteen 20 ms samples on a single direction may leave pooled p99 unchanged but violate the 15 ms schedule. Histograms cannot establish which ID was last. Actual exchange timestamps and per-window completion evidence remain necessary.

The [historical v1 subset](od7-local-208/historical.json) mirrored the [144-cell Rust control](../../../../crates/xtask/tests/imap_latency_budget_075.rs#L118) in Python and detected the single injected miss. Native xtask was not run. Neither grouped reads nor the historical model can publish a receipt. The [budget](latency-budget.json#L9) remains open.

#### 208.3. Next decision

[Registration selects a different TLS listener](../../../../crates/hydracache-server/src/grid_host.rs#L783). Separate the unregistered path U, registered idle path A and active probes P on the same binary. Establish assembly and runtime equivalence before requesting workload approval. Retain four adjacent OFF/OFF pairs within ±5% and separate authorization before OFF/ON. Client RTT treatment for multi-host remains open.

[Isolated replay from NAS](od7-local-208/isolated-replay.txt) regenerated the six input files by content, matched all 12 results byte for byte and passed 31 tests. No workload, external stand, product change, qualification, commit or push. [Plan](od7-h3-fixture-and-h2-process-plan.md#od7-208-next) · [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-208) · [Status](od7-pipeline-status.md#od7-status-208).

<a id="od7-rv3"></a>
### RV3. Independent review of §188–208: what was measured and what still blocks the release

Written on 2026-12-22 by a separate reviewing session, at the release owner's request. It runs no tests, builds or load. The only new calculation is a read-only recount of the §189 archives in RV3.4. §209 and later stay with the experiment agent. Labels: **[measured]**, **[model]**, **[hypothesis]**. Percentiles from different samples are compared only as reference points, never subtracted or pooled into a verdict.

#### RV3.1 Conclusions

1. §188–208 supply no admissible L, R or budget verdict. All live runs were local WSL. There were no AX42 GETs.
2. The local OFF/OFF control passed 3 of 12 pairs in §190, §195 and §201. This repeats the §162–172 dead end. The same type of control passed 24 of 24 on AX42 in §175c and §176g.
3. The useful results are the R9 code, the stop analysis, the leader-role crossover and the publication gaps found in §206–207.
4. Measurement is not the only obstacle. Archived AX42 paced p99 under policy E is about 49–51% above the §83 reference limit (RV3.5). Better instrumentation cannot close that gap.

#### RV3.2 Evidence by section

| Sections | Where | Data | Outcome |
|---|---|---|---|
| 188 | WSL | R9 transport measured, IMap operations scripted | Accepted locally |
| 189 | WSL | Measured, 90,000 GETs in nine cell observations plus background windows | Both util_80 windows and both write windows stopped |
| 190–191 | WSL | Measured | OFF/OFF 2/4 in §190. D1 0/6 in each section |
| 192–194, 196–198, 202, 206 | offline | Archive replay, models and fixture checks | Cause of the shared slowdown not found |
| 195, 201 | WSL | Measured, 231,176 and 211,691 GETs | OFF/OFF 1/4 and 0/4 |
| 199–200 | WSL | Idle snapshots, then one block of 29,928 GETs | Observer feasible |
| 203–205 | WSL | Fixed-work loop, no IMap | Hardware events unavailable. The §204 shift did not repeat |
| 207–208 | offline | Synthetic | Admission models accepted |

The C1 series with R9 probes off in §190, §191, §195, §200 and §201 issued 1,158,274 GETs. §187 has no section here. Its number is reserved in the plan.

#### RV3.3 Why D1 and OFF/OFF fail

**D1: environment and method.** The 0.74 GET control already passed on AX42 with a p99 interval of −2.15% to +0.50% ([D1 record](d1-local-backend.md)). That receipt covers an older build and needs a refresh. In the local paced cells the delay is mostly inherited queueing. In §191, 12,027 of 12,048 upper rows spent more time before dispatch than inside it **[measured]**.

**The paced L can admit a false pass.** §83 used the verified D1 floor of 0.600 µs. The per-cell paced variant came later, in the §178 and §188 preparation. On WSL it ranges from 43 to 976 µs in §190–191 and reaches 5.952 ms in [§189](od7-local-189/tables/cells.csv). L is added to the allowance, so queueing inside the D1 generator would enlarge the budget for the product.

**OFF/OFF: environment.** In §201 pair 1→2 moved from 1.713 to 2.711 ms (+58.28%). CPU per GET moved with p99 in all four pairs **[measured, association only]**. The physical cause on WSL is unknown. The data neither show nor exclude a product defect.

#### RV3.4 util_80 stops: a burst, not steady saturation

This recount uses the `phase.json` ledgers in the §189 archives, attempts 04 and 05. Open requests are those scheduled but not yet replied to at the end of each second **[measured, reviewer's calculation]**.

| Window | Most second ends | Bursts at second ends |
|---|---|---|
| 128 B, R9 off | 1–8 | 31, 14 and 26, each recovered |
| 128 B, R9 on | 2–8 | 131 and 46 recovered. Then 47 at 24 s and 396 at the last scheduled GET, 24.98 s |
| 4 KiB, R9 off | 1–4 | 11–14 three times, then 74 and 80, all recovered |
| 4 KiB, R9 on | 2–6 | 10–18 four times, then 82 and 99 at 19 and 20 s. It fell to 7 at 21.5 s and was 66 at the last scheduled GET, 21.74 s |

- The reported growth of 3 → 394 is correct for the window boundaries (396 here is counted at a slightly different instant). It does not describe a gradual accumulation. Most of it arrived in the final second.
- Bursts also occur with R9 off, so probes are not necessary for them. Whether probes make them worse is unmeasured.
- At the 128 B stop, 380 of the 396 requests still open at the last scheduled GET targeted the two followers.
- A direction stops when one exchange plus its issue lag passes the 15 ms slot ([controller](../../../../crates/hydracache-server/src/od7_r9_window.rs#L213)). The target statistic is a p99 over 10,002 exchanges. Completed windows are therefore selected for having no long pause.

The cause of the bursts is open. Follower scheduling, the journal and transport remain confounded.

#### RV3.5 Reference position against the budget on AX42

The §83 inputs give 0.600 + 2 × 288.555 + 300 = 877.710 µs at the 200 µs setting. R there came from the old capabilities exchange, so every row below is a **reference, not a verdict**.

| Profile, policy E, 128 B | p99, µs | Against 877.710 µs | R needed at L = 0.6 µs |
|---|---:|---|---:|
| C1, §175d | 866.8–883.8 | On both sides of the limit | 283–292 µs |
| Linux paced, §175c | 1,311–1,329 | +49% to +51% | 505–514 µs |

- An earlier review expected C1 to pass. That was too optimistic. C1 is a borderline cell.
- The expected paced miss is better supported than before. Serial HC/2 processing as its cause is still a **hypothesis**.
- The paced rate was fixed at 1,745 GET/s. It is not a fresh util_50 ladder.
- Local idle R9 p99 was 1.020–1.116 ms at the same nominal setting. It must not be carried over to AX42.

#### RV3.6 Health sampler

Zeroing latency inside the ±2 ms windows saves 39–44 µs of p99 in §188 **[model on archived data]**. That direct share cannot close the paced gap. Its effect on neighbouring queues is unknown. RV2.11 Q4, moving the sampler off the Raft reactor, has not been run. The sampler still starts on the single-worker grid runtime ([sampler](../../../../crates/hydracache-server/src/grid_host.rs#L3097), [runtime](../../../../crates/hydracache-server/src/grid_host.rs#L164)). Only the parse cache was tested, in §118.

#### RV3.7 Method and effort

- §190 already gave enough reason to change the environment. §195 and §201 repeated its control, and most of §196–206 analysed stand noise.
- A sub-second fixed-work series could not explain 30 s C1 blocks. The agent closed that branch itself in §206.
- R9 cost is treated as a precondition for I5. GET cells are measured outside R9 windows, and loaded RTT is reported but is [not a budget input](../../../../crates/xtask/src/imap_latency_budget_075.rs#L589). For a diagnostic I5 this looks like an extra gate.
- Strengths: failures were retained, no pair was replaced, and the main results were recomputed independently.

#### RV3.8 Release conditions

| Condition | State |
|---|---|
| R9 | Code exists, off by default behind `od7-read-trace` and a registration file. COMPAT entry present. No admissible R |
| D1 | 0/6 twice on WSL. Accepted on AX42 for an older build |
| I5 | All six budgets empty |
| H4′ | Limited acceptance. C1 at 4 KiB and ACK attribution in E are open |
| R10, R12 | R10 waits for the I5 residual. R12 is undecided, and only PUT waits before the final proposal |
| Qualification | Both entries `not_run`: 144 single-host and 48 multi-host cells |
| Publication and commits | No release receipt path. The runner requires a clean commit, and the recorded tree is dirty |

#### RV3.9 Limits of this review

Git was unavailable to the reviewer. HEAD and the dirty state come from the agent's records. Raw GETs of §190–201 were not ranked again. The published tables of §189, §201 and §205 were checked, along with the folder checksums of §189, §190, §195, §201 and §205–207. §208 was read, and its replay was not repeated.

<a id="od7-rv4"></a>
### RV4. Open questions and ideas for the next steps (draft)

#### RV4.0 Status

Every item is **proposed**. The experiment agent should answer each one as "agreed", "changed" or "rejected", with a reason, in its next numbered section. Nothing here authorizes load, AX42, product edits or commits. The budget, `MAX_READ_WAIT = 500 ms`, ADR-0024, the ±5% rule over four pairs and the 750 ms readiness period stay unchanged.

#### RV4.1 Open questions for the owner

| ID | Question | Options and consequences | Reviewer's recommendation |
|---|---|---|---|
| O1 | Where does diagnostic I5 run? | WSL will probably fail its control again. AX42 needs separate permission, and its controls have passed | One bounded AX42 session |
| O2 | Keep per-cell D1? | §208 records owner approval of a per-cell L. It needs a new report version and may inflate the allowance (RV3.3). One preregistered closed-loop L fits report v1 | Reconsider. The approval stands until the owner changes it |
| O3 | Which loaded R9 windows are mandatory? | Six read windows let one util_80 burst stop the group. The canonical write at util_50 is what the budget report asks for | Require the write window. Keep read windows as diagnostics |
| O4 | Keep "one late exchange stops the window"? | Keeping it selects quiet windows. Recording the late exchange and continuing preserves the tail but needs a new registration | Revise. This is the approved §180.4 method, not the budget contract |
| O5 | Is R9 cost a gate for diagnostic I5? | As a gate it adds a full OFF/ON series. Without it, the loaded window stays diagnostic | Not a gate for the six cells. Decide separately for qualification |
| O6 | What follows a paced miss (R10)? | Core isolation, ReadIndex work, parallel GETs, or a release with OD-7 open | Prepare options now, decide after I5 |
| O7 | R12 and commits? | Without a clean commit qualification cannot start | Allow small reviewed commits. Settle R12 before the freeze |
| O8 | How is client RTT treated in multi-host? | A separate formula term changes the contract. An approved correction needs its own evidence | Decide before registration. Never subtract percentiles |

#### RV4.2 Open technical questions

- **T1.** What is the real R on AX42? It decides C1 and sets the size of the paced gap.
- **T2.** Does E stay above the limit at a fresh util_50 and util_80, and at 4 KiB?
- **T3.** What forms the paced residual: serial HC/2 handling, ReadIndex on followers or reactor scheduling?
- **T4.** Do the follower bursts of RV3.4 exist on AX42, or only on WSL?
- **T5.** Does the registered TLS listener change GET latency compared with the ordinary one? §208.3 raises this as U versus A.
- **T6.** Are the 750 ms windows caused by the sampler?

#### RV4.3 Ideas

| ID | Idea | Why | Stop or decision rule |
|---|---|---|---|
| N1 | Measure idle R first on AX42, before any GET series | One window of about 30 s settles most of T1 | With L near 0.6 µs, R below about 283 µs predicts a C1 miss and R below about 505 µs predicts a paced miss. Predictions only |
| N2 | In the same session: fresh D1, four OFF/OFF pairs, then six owner cells with their own ladders | Gives the first admissible read verdict | A failed OFF/OFF or D1 closes the session. No replacement pairs |
| N3 | Build the minimal R9 feature of §209 before N1 | R must come from the candidate, not from the trace build | One binary for the ordinary, registered and probing states |
| N4 | Report D1 in both forms and test the verdict against each | Shows whether O2 changes any decision | If verdicts agree, use the simpler form. If not, the owner decides |
| N5 | Log late R9 exchanges with sender lag, RTT and receiver entry time | Separates sender delay from receiver delay in T4 | Diagnostic windows only until O4 is decided |
| N6 | Shift the sampler start phase by a fixed offset, keeping the 750 ms period | Cheapest causal test of T6, designed in [§188](od7-local-188/HEALTH.md) | If peaks do not move with the phase, lower the priority of RV2.11 Q4 |
| N7 | Prepare one offline design each for core isolation, ReadIndex coalescing (RV2.12) and independent GETs | Shortens the path after a paced miss | Test one factor at a time. Coalescing needs an ADR-0024 review first |
| N8 | Start multi-host preparation in parallel | There is no launcher, and the current R9 worker accepts loopback only | O8 must be settled before registration |

#### RV4.4 Suggested order

1. O1–O5, then N3.
2. N1 and N2 in one authorized AX42 session, with N6 only if time remains.
3. R10 from the measured residual, then one N7 candidate.
4. The remaining read cells, 36 in total.
5. R12, clean commit and the release publication path.
6. 144 single-host cells, then 48 multi-host cells on the same build.

#### RV4.5 What to stop or defer

- **Stop:** OFF/OFF repeats on WSL, further attribution of WSL noise, CPU microbenchmarks and OFF/ON with H6 markers.
- **Hold:** extending the §207–208 models until O2–O4 are answered.
- **Defer:** §187 and ACK attribution. Full H4′ acceptance still needs them, but diagnostic I5 does not.

<a id="od7-209"></a>
### 209. Response to independent review RV3 and draft RV4

**Read-only review of evidence. OD-7 stays open.** This section answers the draft. It does not execute the candidate work previously called “§209” in the plan or authorize a change of method. The next implementation record should take the next free number. **[measured]** refers to preserved observations, including new counts on those observations. **[model]** means a sensitivity, synthetic result or conditional prediction. **[hypothesis]** identifies an unresolved cause. Code and decisions are identified separately.

#### 209.1. RV3.1–2 and RV3.7–9. Scope and quality of evidence

**[measured] Agreed on admission.** No new external GET series or admissible L, R or I5 comparison in §§188–208. §187 is reserved. I checked the ten local checksum inventories for §§188–191, 195, 201 and 205–208, the [§189 archive identities](od7-local-189/verification.json) and the two extracted inventories (211 and 161 files). I read the raw timings separately from the reported decisions. No binaries, test suites or model replays were run for this response.

- §188 measured transport with scripted operations. [§189](od7-local-189/tables/cells.csv) has nine scored observations of 10,000 GETs each at rank 9,900. Six distinct keys, with three 4 KiB keys repeated under a different ladder. Both write attempts stopped there. §190.2 subsequently completed a write window. No splicing across attempts.
- Raw C1 issues in §§190, 191, 195, 200 and 201 were respectively 221,113, 464,366, 231,176, 29,928 and 211,691. **1,158,274 is correct for issuance**, including warmup, drain and 27,352 in the rejected §191 attempt. It is not a p99 denominator. Re-ranking within each scored block from scheduled time to primary reply confirms 2/4, 1/4 and 0/4 in §§190, 195 and 201. No series passed. [§201 pair 1→2](od7-local-201/effects.csv) went from 1,712,673 to 2,710,814 ns (+58.28%). CPU per completion moved with p99 in all four pairs.
- [§175c](od7-local-175c/tables/aa.csv) and [§176g](od7-local-176g/tables/checks.csv) did pass 16/16 and 8/8. **Changed** on equivalence. Blocked H4′ controls across policies, generators or orders do not qualify adjacent U/U or A/A on the candidate. §191.2 tracks a role advantage across slots. Neither this crossover nor the CPU association identifies the physical cause of the shared slowdown.
- **Changed** on effort. Stopping local repetition is justified. §§195–201 added distinct observation and timing checks. §197 included live scheduler-counter inspection. §203 stopped at the instruction event before useful work, so it does not exclude every hardware counter. In §205 the joint slowdown recurred in only one of four A series and no B series. [§206](od7-local-206/c1-cuts.csv) retained the ordering in all 12 slot comparisons even after removing 10 s. Sub-second work cannot identify that cause.
- **Code and status.** [Trace feature](../../../../crates/hydracache-server/Cargo.toml#L15), [registration](../../../../crates/hydracache-server/src/grid_host.rs#L783) and [COMPAT](../../../COMPAT.md#L21) exist. A registered listener can affect GETs even with no probes. [The local join](../../../../scripts/imap/od7-h4-prime/local189/join.py#L184) always withholds for locality and unadmitted cost. A feature split alone cannot yield I5. §§207–208 validate models with assumed inputs. §§178–179 limited H4′ acceptance leaves E attribution and C1 4 KiB open. [Final proposal waiting](../../../../crates/hydracache-server/src/imap_value_plane.rs#L1400) is PUT-specific. This says nothing against the existing GET wait. R10 and R12 remain open. I confirmed HEAD `885302834` and a dirty tree. [Clean source](../../../../crates/xtask/src/imap_ci_075.rs#L748) is necessary but does not lift the [diagnostic publication block](../../../../crates/xtask/src/imap_od7_run_075.rs#L403). [Both qualifications](latency-budget.json#L120) remain `not_run`.

#### 209.2. RV3.3 and O2. What enters L

**[measured]** The §83 floor receipt records 0.600 µs under its historical ten-arm median rule. The [older paired GET interval](d1-local-backend.md#L93) of −2.15% to +0.50% neither certifies this candidate nor establishes one universal closed-loop floor. The [current reader](../../../../scripts/imap/od7-h4-prime/local189/d1_verify.py#L55) uses reply minus deadline. C1 sets deadline to issue. Paced deadlines follow the absolute schedule. Thus the same row contains both issue lag and issue-to-reply time.

I ordered the six static B arms of each A/B cell by that duration, taking rank 148,500 of 150,000 in the retained primary rows. Values below are **ns**, all withheld. See [§189](od7-local-189/tables/cells.csv), [§§190–191](od7-local-207/history-d1.csv) and [candidate selection](../../../../scripts/imap/od7-h4-prime/local189/d1_verify.py#L154).

| Section | 128 C1 | 128 util_50 | 128 util_80 | 4096 C1 | 4096 util_50 | 4096 util_80 |
|---|---:|---:|---:|---:|---:|---:|
| 189 | 342 | 243,507 | 291,274 | 524 | 317,755 | 5,951,710 |
| 190 | 333 | 47,734 | 390,687 | 481 | 42,908 | 976,321 |
| 191 | 356 | 138,156 | 527,558 | 575 | 437,652 | 595,565 |

**[measured]** §191 A/A has four paced cells × twelve arms × 251 rows from rank 24,750 inclusive. Pre-issue time exceeded in-call time in **12,027/12,048**. In 11,994 the preceding completion alone accounts for over half the duration (§192.3). These controls are not the L sample. Independently, the four paced **candidate** suffixes from rank 148,500 inclusive have **5,998/6,004** dominated by pre-issue time. One 4 KiB util_80 rank row contains 595,103 ns before issue and 462 ns in the call. In §189 the corresponding row contains 5,951,245 and 465 ns. These are row components, never differences between percentiles.

**[model]** With k = 1, every additional ns in admitted L increases the allowance by one ns at fixed R. Repeatable backlog can mask a regression. No false acceptance was observed. Even C1 failed its paired controls, so paced lag alone does not explain all failures.

**Contract and decision.** [Budget](latency-budget.json#L36) and [floor definition](od7-latency-budget.md#L50) require a same-host static D1 p99 under the 0.74 paired method. Neither specifies a universal scalar nor mandates a different value per key. [Report v1](../../../../crates/xtask/src/imap_latency_budget_075.rs#L577) stores one per scenario and the [runner](../../../../crates/xtask/src/imap_od7_run_075.rs#L240) propagates one input. A preregistered closed-loop scalar reduces pacing contamination and fits v1, but hides payload and load variation and needs a defensible workload definition. Per-cell L preserves the operation, size and regime and prevents arbitrary reuse across keys. Local and network saturation rates differ, so it also requires lag disclosure, independent paired admission and versioned provenance. **§208 remains authoritative.** Keep per-cell L. A secondary closed-loop sensitivity must specify its own source rows before measurement. Never select by outcome, subtract queue percentiles or silently change v1.

#### 209.3. RV3.4. The four util_80 histories

**[measured] Changed.** I swept the §189 attempts 04 and 05 background `phase.json` ledgers. Q(t) counts scheduled ≤ t < primary reply from phase origin, including demand not yet issued. It differs from SDK occupancy and released-but-unfinished work. Here are all integer seconds above the review's stated usual upper value through the last scheduled ID. Q > 10 is a descriptive common cut, not an admission rule. Durations stop at the last schedule.

| Window | Second → Q | Peak Q | Longest uninterrupted Q > 10 |
|---|---|---:|---:|
| 04 · 128 OFF | 2→31, 24→14, 25→13, 29→26 | 43 | 0.433 s |
| 04 · 128 ON | 7→131, 8→27, 12→46, 13→17, 24→47 | 396 | 1.931 s |
| 05 · 4096 OFF | 12→12, 14→14, 22→11, 23→74, 24→57, 28→80, 29→11 | 129 | 2.095 s |
| 05 · 4096 ON | 3→14, 6→10, 9→17, 12→18, 19→82, 20→99, 21→35 | 145 | 2.637 s |

At exactly 21.500 s the last row has **10**, not 7. At 21.740908 s it has 66. The 128 ON suffix has 203 at 24.5 s and 396 at 24.984077 s, of which 380 target followers and 388 are in the SDK. [Boundary counts](od7-local-189/tables/windows.csv) of 394 and 65 and §190.1 SDK counts of 394 and 64 at first misses refer to other cuts. The last replies follow last schedules by 309.656 and 64.113 ms. Draining after issue stops does not prove recovery under continued load.

**[hypothesis]** Intermittent overload with seconds-long episodes fits better than uniform accumulation. Neither permanent saturation nor harmless short spikes follow. OFF episodes show probes are unnecessary for buildup. The invalid 04 OFF boundaries, competing work (§189.1), interrupted ON prefixes and changed rates prevent a probe-cost or follower-cause claim.

**Code and [measured] stops.** [The controller](../../../../crates/hydracache-server/src/od7_r9_window.rs#L213) checks reuse after six 2.5 ms slots. One busy direction or a previous receive later than the next planned issue suffices for `direction_busy`. A full round of sender lateness also has a separate `missed_round` check. There is no universal RTT > 15 ms test, including on the last use. The 100 ms response deadline is separate. [ID 8190](od7-local-189/tables/late.csv) took 2.801641 + 12.363008 = 15.164649 ms and 6890 took 1.275368 + 13.882589 = 15.157957 ms including lag. ID 6892 was disabled. Completeness selects for schedule feasibility even when pooled rank 9,902/10,002 would hide a miss. It does not guarantee a pause-free window.

#### 209.4. RV3.5–6. Reference and sampler

**[measured]** The §83 preflight receipt contains 10,000 observations and 288.555 µs at p99. The historical fixture at `885302834`, `crates/hydracache-server/tests/support/imap_od7.rs` lines 29 and 441, identifies the capabilities route. The scalar receipt alone cannot establish the route. It predates the 64 + 64 B R9 exchange. I recovered these E ranks from the [§175c](od7-local-175c/tables/comparison.csv) and [§175d](od7-local-175d/tables/comparison.csv) archives.

| Profile, 128 B | Individual p99 values, µs | [model] Break-even R at fixed L = 0.600 µs |
|---|---|---|
| C1 | 869.418, 866.828, 878.257, 883.758 | 283.114–291.579 µs |
| Linux at 1,745/s | 1,317.609, 1,311.309, 1,323.019, 1,328.749 | 505.3545–514.0745 µs |

**[model]** 0.600 + 2 × 288.555 + 300 = 877.710 µs. Two C1 observations lie on each side. Paced ratios are 1.494–1.514 times that historical reference. Solving the allowance for R holds L fixed and does not forecast a fresh ladder. Changing instrumentation does not improve service, but a new baseline, registration or offered rate can change the comparison. Neither §189 local idle 1.020–1.116 ms nor the old route supplies a candidate R.

**[model]** I checked both original §176h archives against the preserved centers, with 36,864 IDs per arm and rank 36,496. Setting the scheduled ±2 ms cohort to zero affected 594, 574, 565 and 585 rows. The [same-ID sensitivity](od7-local-188/tables/window_sensitivity.csv) is 41.524, 40.840, 44.247 and 39.026 µs. **39–44 applies only to these held-out original arms.** The same table gives 34.058–48.206 for §176g original and 24.638–32.843 for §176h cap4. It does not measure sampler savings or bound downstream queue effects.

**[hypothesis]** The [one-worker runtime](../../../../crates/hydracache-server/src/grid_host.rs#L165) and [750 ms skipped-tick schedule](../../../../crates/hydracache-server/src/grid_host.rs#L3111) make interference plausible. “Only the parse cache” is incorrect. §§73–74 staggered the three starts by 0/250/500 ms, including delayed and healthy leader controls. Healthy C1 showed no 5% benefit. §118 reduced leader CPU per pass by 38.54–39.94% with read p99 changes under 0.5% and mixed A/A 0/4. I found a proposal for RV2.11 Q4 but no completed offload comparison in the report. Relative staggering, moving all phases and moving execution to another runtime answer different questions.

#### 209.5. RV4.1–3. Disposition of every proposal

“Changed” retains the question with a narrower conclusion or a different decision rule. No proposed choice below constitutes owner approval.

| ID | Response | Reason and evidence |
|---|---|---|
| O1 | Changed | Prefer one bounded isolated external pilot over more WSL repetition. Require candidate readiness, placement, storage and independent stop points first. No automatic transition to active probes (§208.3, [readiness](od7-local-208/READINESS.md)). |
| O2 | Rejected | Reject reopening or replacing the approved per-cell default on these data. Retain the scalar only as a preregistered sensitivity. §209.2 and [§207 model](od7-local-207/independent-arithmetic.json) show why mapping matters. |
| O3 | Changed | The [report field](../../../../crates/xtask/src/imap_latency_budget_075.rs#L589) requires owner write util_50. The [background method](od7-local-180/R9.md#L38) and §208 pilot also bind six read backgrounds. An owner-approved shorter profile can inform triage only. A stopped group remains incomplete. |
| O4 | Rejected | Keep the fail-stop for registered evidence. Continuing with a busy direction changes concurrency or the ID schedule. A separate censored-tail study could preserve all missed opportunities and late completions under another protocol (§180.4, §209.3). |
| O5 | Changed | Raw cell timing can be informative before cost acceptance. Removing cost from an admitted I5 is unsupported. Registration changes the listener even without probes. Keep U/A and A/P distinct, specify tolerances and repeats separately from ±5%, and retain §§207.3–208.3 gates. |
| O6 | Agreed | Prepare alternatives now. Choose R10 only on a reproducible residual at actual rates. A release exception would leave OD-7 open (§176h, §179, §209.4). |
| O7 | Changed | Decide whether to retain PUT-only final waiting or separately design DELETE and conditional safety before freezing. Small reviewed commits need explicit permission. Clean provenance and a release importer are separate requirements (§207.3, §209.1). |
| O8 | Agreed | Keep raw client-to-reply latency, document client placement and measure the client leg separately. Any correction or added term needs an approved contract and evidence before multi-host registration. No percentile subtraction ([§208 readiness](od7-local-208/READINESS.md)). |
| T1 | Changed | Candidate idle R is unknown. It sets only one input. Each cell still needs its own L and observed p99, with valid group provenance (§§209.2–4). |
| T2 | Agreed | Open for both sizes at both fresh loads. The historical 128 B fixed rate and local §189 ladder cannot answer it (§209.4). |
| T3 | Changed | [hypothesis] Include generator lateness and run length alongside serial handling, follower ReadIndex and scheduling. §176h intervened on order. §§191–194 do not isolate a unique service bottleneck. Use per-ID boundaries before a product change. |
| T4 | Agreed | Open. Compare planned, issued and SDK depth by role at equal rates with valid controls. The 380 follower destinations are exposure counts, not a follower-specific causal rate (§190.1, §209.3). |
| T5 | Agreed | [code] A branch is proven, a latency effect is unknown. Compare U and A across matched starts on one binary before attributing A versus P to probes (§208.3). |
| T6 | Changed | [hypothesis] A 750 ms association remains. Ask whether peaks follow observed phase shifts and whether queues propagate. Earlier staggering did not establish the present E effect (§§73–74, §209.4). |
| N1 | Changed | Measure idle early within the actual group, after its fresh ladders under [the model](../../../../scripts/imap/od7-h4-prime/local208/r9_208.py#L276). A detached reconnaissance window cannot populate a later registration. §209.4 thresholds are conditional only. |
| N2 | Changed | Gate D1 and each chosen control before the active phase. Preflight capacity and journal evidence. A failed D1 or repeatability gate stops progression, without replacement pairs. Do not promise an admissible result in one booking (§208.1–3). |
| N3 | Agreed | Isolate default-off R9 from H6 in the candidate. Verify ordinary and registered paths, protocol, transport, identity, generation, expiry and rejection of mixed builds. Bind U/A/P to one binary and add independent real receipt import (§208.3). |
| N4 | Changed | Show both only when the scalar sensitivity has a frozen source. Agreement does not change policy. Disagreement requires review, never selection of the passing variant (§208, §209.2). |
| N5 | Changed | Extend the [§190 trace](../../../../crates/hydracache-server/src/od7_rtt/local190.rs) on a separate diagnostic path. Retain absolute schedule, local send, receiver entry/exit, receive, clock uncertainty, cancellation and drain. Pre-handler time includes transport and scheduling. §190.2 already found pre-handler majorities in 71/101 and 96/101 upper rows. |
| N6 | Changed | Use a separate approved [phase experiment](od7-local-188/HEALTH.md) with observed phase, fixed +137 ms shift, held-out IDs and freshness controls. Keep 750 ms. No movement weakens phase locking only. Do not append this opportunistically to I5 (§209.4). |
| N7 | Agreed | Offline alternatives only. Revisit placement (§§101–104), proof-preserving coalescing (RV2.12 and ADR-0024 review) and independent GETs (§176h). One intervention at a time with safety and cost checks. |
| N8 | Agreed | Prepare multi-host D1–D3 separately. The [local worker](../../../../crates/hydracache-server/src/od7_worker189.rs#L86) is loopback-only. The [runner](../../../../crates/xtask/src/imap_od7_run_075.rs#L246) is single-host. Resolve O8, three journal probes, distributed barriers and prefix collection before registration. |

#### 209.6. RV4.4–5. Shortest defensible route and omissions

1. **Keep the §208 decisions.** Obtain separate authority for candidate changes. In parallel specify the versioned per-key reader, raw evidence and refusal paths, the cost design and multi-host accounting. Historical and synthetic inputs can expose missing fields before stand time. Do not repurpose the diagnostic replay as a release receipt.
2. **Before load**, establish build equivalence and plan the isolated 200 µs owner pilot. Bind build, boot, process generation, S2, pinned R11, placement, clocks, journal and ≥64 MiB free reserve. Retain 10,000 synced 4,096-byte writes even with f = 0. Check the [100,000-slot background cap](od7-local-180/R9.md#L41) against fresh ladders before each applicable window. **[model]** Over 32 s this is 3,125/s, hence saturation at most 3,906.25/s for util_80 or 6,250/s for util_50. If exceeded, stop and resolve capacity. Never lower the requested rate.
3. **After separate stand authorization**, paired D1 without competing work, then four adjacent pairs within ±5% for every required OFF state, independent recount, separate authorization before OFF/ON. Measure activation and probe cost with dedicated registrations and preset limits. Preserve every failed prefix. Use the actual group's ladders, idle, canonical 128 B write util_50 and six matched read windows, with scored GETs outside probe windows. No reuse after a change of trio or expiry.
4. **Shorter information path.** Under an explicitly preregistered exploratory scope the owner could request raw six-cell distributions and canonical RTT evidence separately from the extended cost and matched-background work. Keep budget, margin and verdict null. Do not downgrade a failed full run into this profile. For an admitted pilot the saving is to omit unrelated H6, ACK, sampler and new WSL investigations, with no relaxation of the existing gates.
5. [§208 capacity](od7-local-208/r9-capacity.json) is 24/32 per direction for eight windows. Per-cell idle would need 39 and combining routes 42. The **36** extended reads form six fresh groups, **not 30 plus the pilot**. Decide R10 from the residual before intervening. Resolve R12 and publication before freeze. A candidate change invalidates affected evidence. B4 144 and D4 48 need independent acceptance on the same frozen build.
6. **RV4.5.** Agree to stop repeated WSL controls, open-ended attribution, CPU loops and H6-marked OFF/ON on this path. Hold speculative model branches, not corrections to provenance, admission or the real reader. Defer §187 and E attribution for diagnostic I5 only. Full H4′ still has both recorded gaps.

**Review errors and omissions.** The controls differ, the A/A suffix is not the candidate sample, the queue table drops multi-second episodes, and the 15 ms rule is about reuse. The sampler history and sensitivity scope were incomplete. The draft also misses the existing receiver trace, ladder-before-idle order, release-import barrier, capacity checks and the independent 36-cell campaign. No accepted external R, candidate L, fresh util verdict, U/A/P cost, physical cause or sampler counterfactual can be recovered here. The budget, ADR-0024, 500 ms MAX_READ_WAIT, four-pair ±5% gate and 750 ms readiness period remain unchanged. No operational step is authorized by this answer.

<a id="od7-210"></a>
### 210. Isolated R9 and binding native GETs to actual D1 receipts

**22 December 2026. Accepted for local diagnostics only.** The owner approved [§209](#od7-209). This implements the work previously reserved under that number in the fixture plan. [Results](od7-local-210/verification.json) · [Nine bindings](od7-local-210/bindings.csv) · [Replay and limitations](od7-local-210/README.md) · [Plan](od7-h3-fixture-and-h2-process-plan.md#od7-210-next) · [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-210) · [Status](od7-pipeline-status.md#od7-status-210).

#### 210.1. Candidate boundary and local evidence

**[code]** The [default-off feature](../../../../crates/hydracache-server/Cargo.toml#L15) separates the [listener and probe scheduler](../../../../crates/hydracache-server/src/lib.rs#L55) from H6 and SDK stream tracing. U keeps the ordinary listener. A requires an explicit registration. Both use TCP_NODELAY. The [registered TLS path](../../../../crates/hydracache-server/src/od7_rtt/tls.rs) can request peer certificates while retaining the existing access policy on ordinary routes. R9 requires a verified registered peer. Registration, local leaf, server pin, generation, binary, expiry, revocation and no-fallback controls remain in force. Functional coverage cannot establish equivalent cost.

**[code]** The [Linux daemon](../../../../crates/hydracache-server/src/main.rs) can now drive P without the local_189 startup barrier. A [standalone worker](../../../../crates/hydracache-server/src/od7_worker189.rs) requires paired directory and slot options, a loopback member and roster, its own registered endpoint and commands bound to the registration digest. It rejects mixed legacy options and stale command input. Registration alone does not start it. The legacy barrier and §190 trace require both features. Detection publishes the stop marker before drain. Receipt writing preserves the admitted prefix. The 15 ms direction interval, 100 ms response deadline, existing wire method and registration limit are unchanged.

**[measured]** Linux WSL, Rust 1.94.0, locked offline, debug information and incremental builds disabled. The [source inventory](od7-local-210/verification.json) distinguishes the dirty tree from HEAD. All four final all-target checks finished without warnings.

| Server features | Library passed | Explicit long test excluded | Worker tests passed |
|---|---:|---:|---:|
| Ordinary | 166 | 0 | — |
| R9 | 179 | 1 | 4 |
| Trace | 167 | 0 | — |
| Both | 183 | 1 | 4 |

An early trace-only check hit a rustc diagnostic renderer panic. Short diagnostics exposed four unused H6 bridge items. Matching their compilation guards to their consumers removed the warnings. The first standalone test build also exposed an unsupported digest formatting trait. The test now encodes each byte. Both failure logs are retained.

**[measured]** The [library test](../../../../crates/hydracache-server/src/od7_rtt/tests.rs) used ordinary and registered starts of the same test executable, checked the ordinary route, absence or refusal of invalid diagnostic calls and all six authenticated directions. Review identified a missing active sender in the minimal daemon. The [three-process test](../../../../crates/hydracache-server/tests/od7_r9_standalone.rs) now checks the actual daemon, three distinct PIDs and leaf identities, ready receipts, the registration-bound command, six preflight IDs, 64 + 64 B bodies, completion and clean shutdown. No IMap workload, warmup or measurement phase was requested.

The daemon produced under cargo test (02, `ef567cd1940f…`) and the separate cargo build (03, `0be4cd2fc069…`) had different SHA-256 values. Running the harness directly after rebuilding the standalone executable verified the latter without another test build. The second digest matched the earlier standalone build, its registration and the saved executable. **Each attempt passed 6/6.** The [receipt reader](../../../../scripts/imap/od7-h4-prime/local210/preflight210.py) rejected six mutations per attempt. These excluded rounds do not supply R, a cost estimate or evidence of process-level U/A equivalence under load.

#### 210.2. Real D1 evidence and refused joins

**[measured from archives]** The [D1 importer](../../../../scripts/imap/od7-h4-prime/local210/d1_210.py) traces the completion seal, plan, builds, calibration, pair order, role, clock rows, bootstrap intervals and per-cell static sample. It uses rank 148,500 of 150,000 and keeps the observed value separate from the admitted L. All 18 cells of §§189–191 reproduce §209.2. All fail paired A/A and lack allocation evidence. Eleven also fail observed A/B bounds. The legacy local-control format cannot issue a qualified L.

The [group reader](../../../../scripts/imap/od7-h4-prime/local210/join210.py) checks the [pinned archive selection](od7-local-210/passport.json) and full inventories before and after import. It reuses the §189 native phase, R9, placement, journal and drain checks. Each versioned row binds its own D1 key and build to the observed machine, boot, registration, GET plan and phase. The group schema is diagnostic only. Historical v1 and its publication block are untouched.

| §189 attempt | GET observations | Fresh ladders | Confirmed IDs in stopped R9 window | Post-run journal p99, ns | Admitted comparisons |
|---|---:|---:|---:|---:|---:|
| 04 | 6 | 2 | 8,197 | 16,521,931 | 0 |
| 05 | 3 | 1 | 6,896 | 2,845,502 | 0 |

Both historical join outputs matched their pinned bytes. [Independent recomputation](../../../../scripts/imap/od7-h4-prime/local210/independent210.py) checked six calibration runs, 144 D1 arms, three ladders, nine native GET ranks and both journals. Review caught an incomplete check of the nested D1 reference. The second reader now checks the exact typed object. All 15 altered exports and [22 primary binding controls](../../../../scripts/imap/od7-h4-prime/local210/verify_join210.py) were refused. D1 unit tests passed 12/12 and the archive-backed grid and load readers passed 14/14. Attempt 05 cannot repair 04. No archived GETs were attached to the unrelated D1 campaigns of §§190–191.

#### 210.3. Decision

Local implementation and review passed. **No admissible L, R, I5 margin or verdict.** The next step is allocation-aware paired evidence and a single pinned launcher with S2/R11 and separate U/A/P controls. Agree on cost thresholds and repeats before measurements. The client leg remains a separate multi-host decision. No new external run, qualification, budget or architectural change, commit or push. The four-pair ±5% gate, ADR-0024, 500 ms read cap, 750 ms readiness period and 64 MiB reserve remain in force.

<a id="od7-211"></a>
### 211. D1 allocation accounting and a single S2/R11 controller for U, A and P

**Local preparation accepted. I5 measurement remains closed.** [Reproduction and failed attempts](od7-local-211/README.md) · [Verification record](od7-local-211/verification.json) · [Next step](od7-h3-fixture-and-h2-process-plan.md#od7-211-next).

#### 211.1. D1 evidence

**[Measured, focused controls]** Both release-profile executables passed four allocator tests each. B74 is pinned to `bcba511f0c1f4b3e965c9e17f81b248deb0ea331`. The [same harness](../../../../crates/hydracache-client-transport-axum/tests/od7_d1_211.rs) preserves static dispatch. It counts successful allocations on the calling thread during the measured phase, including zeroed allocations and the entire destination of each successful reallocation. It excludes warm-up, row reservation and export. The denominator is completed operations. This scope cannot establish process-wide memory traffic. CPU is process-inclusive. The background observation is a pre-launch sample.

**[Model]** The [v2 controller](../../../../scripts/imap/od7-h4-prime/local211/d1_211.py) checks build and role, process, command, phase boundaries, raw counts, denominator and per-key pair order. It recalculates intervals by whole pairs and the candidate rank 148,500 of 150,000 for each key. Missing, empty or overflowed counters fail closed. The 1.05 allocation upper bound comes from the [0.74 A/B policy](../../performance/0.74/statistics.toml). Applying the same ceiling to D1 A/A is an additional local diagnostic guard. It does not change the four-pair ±5% gate. C1 of the same size is a secondary sensitivity estimate only. A real plan was sealed, including both binaries. No D1 measurement pair was run. Synthetic results cannot supply L or repair the historical campaigns.

#### 211.2. One daemon, three fresh groups

**[Measured, local preflight only]** The [launcher](../../../../scripts/imap/od7-h4-prime/local211/uap211.py) pinned one Linux dev-profile executable built with `od7-r9` and without H6. Its repeat build matched SHA-256 `b7d964c45deef1249799f875a0d521a651c2bd37c8cc94453316e75665599c55`. The [S2 gate](../../../../crates/hydracache-server/src/od7_s2.rs) waits for listener readiness before releasing ticks. The controller checks the image before launch and again on live members. Each group uses a fresh roster in order 2, 0, 1. The [reader](../../../../scripts/imap/od7-h4-prime/local211/evidence211.py) checks registration, command order, expiry, process identities, placement, R11, evidence completeness and drain before teardown.

| Final attempt 04 | Registration | R9 preflight exchanges | IMap workload GETs | Leader / term / epoch |
|---|---|---:|---:|---|
| U | absent | 0 | 0 | 2 / 1 / 3 |
| A | armed, no command | 0 | 0 | 2 / 1 / 3 |
| P | distinct, one command | 6 | 0 | 2 / 1 / 3 |

Independent review verified 18 live image observations, 33 S2 records, 36 authority observations and 4,878 partition records across six snapshots. All maps matched R11, with 91/90/90 primary and 91/90/90 backup assignments. All partitions were empty. The six directed exchanges accounted for 768 payload bytes. The last worker finished 17.421 ms before the second snapshot. This interval is control slack, not an RTT sample. The replay matched the final summary byte for byte.

Attempt 01 stopped in U. Simultaneous graceful departure failed during ownership transfer on all three members. Attempts 02–04 dispose of the empty fixture only after checking the snapshots and outstanding work. Nine final statuses of −9 record intentional termination and reaping. **Graceful departure with data remains unproved.** Do not reuse this cleanup as a successful loaded drain. All attempts were retained.

#### 211.3. Checks and admission

The ordinary, R9, trace and combined all-target checks passed. Server library tests passed 166 ordinary, 190 R9 and 194 combined. Both R9 suites left the explicit 60 s transport diagnostic ignored. Focused Clippy checks passed after grouping transport startup arguments. Linux and Windows each passed 22 Python tests including replay, tampering, disk reserve and refusal paths. Initial B74 invocation, Clippy and Windows publication failures remain in the evidence. The minimum observed results reserve in 04 was 371,847,168 bytes. Reassess storage before any longer run.

**[Decision]** Neither cost nor absolute L, R or a margin was measured. Zero of six I5 keys are admitted. Next, connect the v2 references to the full acquisition and check the phase transitions and loaded drain on models. Obtain an explicit cost protocol and measurement approval before issuing work. Retain the [§210 proposal](od7-local-210/README.md#pilot), separate client placement decision, ADR-0024, 500 ms read cap, 750 ms readiness period, 64 MiB reserve, existing budget and publication block. No external run, qualification, commit or push.

<a id="od7-212"></a>
### 212. D1 v2, native GET receipts and a full I5 cycle on virtual clocks

**Accepted for offline diagnostics only.** [Reproduction and attempts](od7-local-212/README.md) · [Verification](od7-local-212/verification.json) · [Six keys](od7-local-212/cells.csv) · [Stop prefixes](od7-local-212/stops.json) · [Next step](od7-h3-fixture-and-h2-process-plan.md#od7-212-next).

#### 212.1. Historical evidence

**[Measured from archives]** The [repeat import](../../../../scripts/imap/od7-h4-prime/local212/history212.py) used the original §§189–191 sources. All 18 D1 observations still fail paired A/A and lack allocation evidence. Eleven also fail A/B bounds. The two §189 joins matched §210 byte for byte. Only line endings differed in the separate D1 summaries. The independent reader reproduced nine GET observations and both journal ranks. The original 22 binding and 15 independent negative controls all refused altered evidence.

| Attempt | GET keys | Confirmed IDs at interruption | Direction busy at slot | Journal p99, ns | Admitted |
|---|---:|---:|---:|---:|---:|
| 04 | 6 | 8,197 | 0 | 16,521,931 | 0 |
| 05 | 3 | 6,896 | 1 | 2,845,502 | 0 |

Neither stopped registration can complete the other. The new reader requires allocation-aware v2 evidence. No historical GET was relabelled with another campaign's L.

#### 212.2. Same primary data through two representations

**[Model]** The [full-size export](../../../../scripts/imap/od7-h4-prime/local212/native212.py) generated one synthetic D1 campaign and one synthetic pilot. The [binding reader](../../../../scripts/imap/od7-h4-prime/local212/binding212.py) imported the allocation receipts and the §§188–189 native formats. Six B74 calibrations and 144 primary arms contributed 4,140,000 rows. Each key references three calibrations and 24 arms. An independent calculation reproduced rank 148,500 of 150,000 static observations per key and checked the byte denominator. Same-size C1 remains a sensitivity control only.

The [virtual controller](../../../../scripts/imap/od7-h4-prime/local212/clock212.py) and [independent reader](../../../../scripts/imap/od7-h4-prime/local212/independent212.py) agreed on 43 events. The export reconciled common primary fields for all scored GETs and all R9 phases, including packet bodies. Matching only counts and p99 had allowed a one-nanosecond change to an individual observation. Registration, member identities, certificate fingerprints, R11, timer placement and ladder intervals are checked separately.

| Owner GET at synthetic 200 µs, SDK E | C1 ranked | util_50 ranked | util_80 ranked |
|---|---:|---:|---:|
| 128 B | 15,000 | 18,000 | 28,800 |
| 4 KiB | 15,000 | 15,000 | 24,000 |

Of 123,520 standalone attempts including warm-up, 115,800 entered the ranks. The simulated journal included 10,000 sequential 4,096-byte writes with a sync acknowledgement each. Three fresh 40 s ladders preceded idle. Canonical 128 B write at util_50 and six matched read windows followed. Scored GETs were separate from probes, with an additional unprobed control for each C1. Eight windows used 24 of 32 records per direction, 80,016 measurement exchanges and 80,160 across all stages. Elapsed virtual time was 633,000,000,016 ns. This schedule rejects the 120 s preflight lifetime before issuing a command. Its configured expiry is an example, not a measured duration for a stand.

#### 212.3. Review, stops and decision

**[Model]** Review caught dropped GET replies at and beyond the measurement boundary, a temporary queue increase hidden by a later recovery, incomplete cross-checks of ladder and timer timestamps and inconsistent CPU placement. The final readers count every scheduled in-window GET after a verified drain. Background throughput still counts completions in each interval. Backlog growth of four passes, five fails even within a single fifth of the overlap. Both slot roundings enforce the 100,000 cap. Direction reuse at 15 ms, a missed round and the 100 ms RPC deadline have separate controls.

All 17 injected stops withheld the group. The final-window failure retained five prior cells. Missing drain and exit −9 with data both stop the cycle. No complete result can be assembled from those prefixes. The [passport checks](../../../../scripts/imap/od7-h4-prime/local212/passport212.py) refused 28 mutations. The final full-size export and stop matrix both replayed. All 51 current tests and 22 §211 regression tests passed.

**[Measured, inventory only]** The local Linux boot changed after §211. The available CPU set was 0–7 while the synthetic R8 role used CPU 8. This inventory establishes neither isolation nor a physical journal. The old D1 plan cannot be reused for a new run.

**[Decision]** No live load, remote stand run, qualification, commit or push. No accepted L, R, observer cost, budget margin or I5 verdict. Keep the four adjacent ±5% pairs, ADR-0024, 500 ms read cap, 750 ms readiness period, 64 MiB reserve, latency budget and publication block. Proceed to the [real acquisition boundary](od7-h3-fixture-and-h2-process-plan.md#od7-212-next) before requesting measurements. The [cost proposal](od7-local-210/README.md#pilot) and client leg still require separate decisions.

<a id="od7-213"></a>
### 213. Replaying collector receipts through the I5 checks before issuance

**Accepted for offline replay only. I5 remains stopped.** [Reproduction and attempts](od7-local-213/README.md) · [Input pins](od7-local-213/passport.json) · [Verification](od7-local-213/verification.json) · [Next step](od7-h3-fixture-and-h2-process-plan.md#od7-213-next).

#### 213.1. Acquisition boundary

**[Measured from saved receipts]** The [exporter](../../../../scripts/imap/od7-h4-prime/local213/export213.py) checks a pinned retrospective input list. It reads the [actual §211 prefixes, D1 plan and journal receipts](../../../../scripts/imap/od7-h4-prime/local213/receipts213.py) separately from the [§189 process files](../../../../scripts/imap/od7-h4-prime/local213/observations213.py). Two final exports produced identical bytes in all eight receipts and the index. A clean import excludes the model generators. The stop decision is intentional. The exporter cannot launch a workload or promote historical sources to a fresh registration.

An independent recount of §211 run 04 found 33 S2 markers, six matching maps of 271 partitions and no GETs. U and A sent no probes. The five-field P command bound the registration. Three finishes cover IDs 0–5. Clock bridge widths were 185, 155 and 336 ns. The last finish preceded the second map by 17,421,279 ns. Nine exits with −9 after the empty check do not prove shutdown with data.

| §189 attempt | GET cells × 10,000 | Read rungs | Complete R9 windows | Interrupted util_80 measurement at sequence 11 | Post-run sync p99, ns |
| --- | ---: | ---: | ---: | --- | ---: |
| 04 | 6 | 10 | 3 × 10,002 | slot 0 busy, 8,197 confirmed through ID 8,199, missing 8,195–8,197 | 16,521,931 |
| 05 | 3 | 5 | 3 × 10,002 | slot 1 busy, 6,896 confirmed through ID 6,895 | 2,845,502 |

The complete windows were idle, loaded C1 and loaded util_50 for the respective payload. No partial rank was admitted. Each sync rank is 9,900 of 10,000 writes of 4,096 bytes. Both probes followed the corresponding runs and lack individual offset and sync flag witnesses. Neither satisfies a fresh pre-issue journal gate.

All nine native GET release windows were shorter than 30 s. The historical commands have four fields. The order differs from §212, and some 04 snapshots lack progress. The P map matches, but the builds, PIDs, TLS leaves and registrations differ. A single observed socket does not establish its SDK generation. There is no complete paired v2 campaign, common clock anchor, admission link to L or loaded terminal proof. Zero of nine GET samples can be bound. No pooling across attempts.

#### 213.2. Review and environment

**[Review]** The first export compared ladder-relative [level boundaries](../../../../crates/hydracache-server/tests/support/imap_od7_i5.rs#L518) with absolute phase clocks. This caused false drain and reserve refusals. The corrected reader intersects possible ladder origins and uses absolute phase times for the reserve check. Both corrected exports retain the observed stops. Review also removed a transitive model import and tightened ordering, CPU placement, journal filesystem, expiry and all three finish checks. The first Windows suite hit a temporary directory permission error. The repeat used a workspace directory. All 28 tests passed on both Windows and Linux. Regression suites passed 15/15 (§189), 22/22 (§211) and 51/51 (§212).

**[Model]** Six controlled field matches used the saved §212 inputs. Twelve substitutions failed. These checks cover separate D1 and E roles, the 27 references per key, the admitted phase digest, placement, registration and time. No model identity entered the historical join. The [environment gate](../../../../scripts/imap/od7-h4-prime/local213/environment213.py) checks both slot counts at 100,000 and rejects equality at expiry. Sixteen 32 s intervals alone require 512 s. A fresh registration must also cover preparation, D1, journal, three ladders and drain. The §211 lifetime of 120 s fails even the fixed part.

**[Inventory]** The project volume is 9p. A second read-only candidate snapshot reported 733,793,808,384 bytes available on guest ext4. The 650 model members total 299,682,324 bytes. Including the probe and one 64 MiB reserve gives 407,751,188 bytes, or 410,412,938 with conservative block rounding. Extra logs, retained archives and host backing capacity require their own checks. No exclusive CPU group or unbounded quota was verified. The boot differs from §211. No approved role map or fresh timing and space plan exists.

**[Decision]** Keep measurement and publication closed. Preserve the four adjacent ±5% pairs, ADR-0024, 500 ms read cap, 750 ms readiness, reserve and latency budget. The [observer cost proposal](od7-local-210/README.md#pilot), environment and client leg still require separate decisions. No workload, remote stand run, qualification, commit or push. The three transfer sets remain local pending NAS availability.

<a id="od7-214"></a>
### 214. A common primary receipt format for the diagnostic fixture

**Accepted for offline use. Measurement and publication remain stopped.** [Protocol and reproduction](od7-local-214/README.md) · [Verification](od7-local-214/verification.json) · [Next step](od7-h3-fixture-and-h2-process-plan.md#od7-214-next).

#### 214.1. Acquisition and stop boundaries

The [U/A/P fixture](../../../../scripts/imap/od7-h4-prime/local211/uap211.py) now accepts optional preparation and completion callbacks. [The passport](../../../../scripts/imap/od7-h4-prime/local214/group214.py) is sealed after S2 and R11 and before command publication. A failed gate leaves the command absent. The [primary record chain](../../../../scripts/imap/od7-h4-prime/local214/primary214.py) binds each entry to that passport and the preceding digest. A failure latches the stop even if the caller catches the exception. Only terminal evidence may follow. Replaying a prefix requires its pinned index. A missing or malformed worker does not discard the other confirmed slots.

The [Linux test helper](../../../../crates/hydracache-server/tests/support/od7_connect214.rs) obtains a generation from a successful SDK handshake and captures process-owned sockets. Its clean path uses a pre-existing S2 group. The [file adapter](../../../../scripts/imap/od7-h4-prime/local214/sdk_adapter214.py) checks identities, the final snapshot and descriptor closure. A caller still needs to coordinate the helper lifetime before member teardown. No helper or cluster was started.

The [GET writer](../../../../scripts/imap/od7-h4-prime/local214/get214.py) records observed boundaries, an explicit ladder origin, clock brackets, attempts, generation and terminal records. The phase digest is checked separately from the prior D1 reference set and binding. The [journal recorder](../../../../scripts/imap/od7-h4-prime/local214/journal214.rs) retains the offset, byte count, sync result and timing, including a failed last write. The original fixed-count GET issuer has no native 2 s / 30 s boundary witness. Connecting its timed replacement and proving a real loaded drain remain open.

#### 214.2. Evidence and limits

**[Measured from archives]** Two [offline replays](../../../../scripts/imap/od7-h4-prime/local214/replay214.py) agreed byte for byte. U and A contained no probes. P retained IDs 0–5 and three finishes. All nine exits with −9 were from empty processes. The nine §189 samples contain 90,000 GET rows and zero accepted L bindings. The interrupted R9 windows retain 8,197 and 6,896 confirmed IDs. Four archived H6 handshake attempts in §199 establish three accepted connections. No clean E generation was inferred from H6, a port or the slot number.

**[Controlled]** C1 and R8 each used 12,800 synthetic events, 12,000 scored starts and one counted reply in drain. Reversing the R8 completion feed preserved scheduled IDs. The Rust probe exercised 10,000 in-memory records and controlled failure paths. A separate recount checked both chains, ranks, offsets and stop flags. These controls supply no physical journal rank, throughput, L, R or latency verdict.

Review found a missing process birth field, a pre-publication timing mismatch, incomplete closure checks and a way to retry after an invalid record. The final tests also reject a common clock shift, simultaneous substitution of the D1 reference and admission, a wrong journal origin, expired registration and a changed prefix. All 40 Python tests passed on Windows and Linux. The four Rust tests used only a fake writer. Linux regressions passed 22/22 (§211) and 28/28 (§213). Both test profiles passed Cargo check on Rust 1.94.0. Only H6 included the SDK stream trace feature. The initial nightly failure in the testkit was retained.

**[Inventory]** At the snapshot the workspace volume had 332,775,424 bytes available. It cannot cover even the conservative single-volume estimate of 410,412,938 bytes. The guest ext4 figure does not verify physical backing. CPU isolation and a registered role, time and space plan remain unconfirmed.

**[Decision]** No new workload, external stand run, qualification, product change, commit or push. Preserve the budget, four adjacent ±5% pairs, ADR-0024, 500 ms read cap, 750 ms readiness and 64 MiB reserve. Keep the three transfer archives local. Owner approval of the [cost protocol](od7-local-210/README.md#pilot), environment and later measurements remains separate.

<a id="od7-215"></a>
### 215. Empty S2 group and clean E connection lifecycle

**Accepted for local connection and closure only. I5 and OD-7 remain open.** [Protocol and offline replay](od7-local-215/README.md) · [Verification](od7-local-215/verification.json) · [Next step](od7-h3-fixture-and-h2-process-plan.md#od7-215-next).

#### 215.1. Scope and evidence

**[Observed, 22 December 2026]** One local Linux run in WSL started three empty S2 members. The [controller](../../../../scripts/imap/od7-h4-prime/local211/uap211.py) retained a P registration with a connection-only scope. It disabled the R9 worker and suppressed preflight and command publication. The administrative reads checked group state. There were zero IMap GETs, zero R9 commands and no workload.

The [runner](../../../../scripts/imap/od7-h4-prime/local215/runner215.py) checked the pinned Cargo receipts, binaries and feature selection before launch. The server and the [SDK helper](../../../../crates/hydracache-server/tests/support/od7_connect214.rs) used the diagnostic R9 build without read or stream tracing. The test filter selected exactly one clean E helper. The runner tied the SDK observations to the first S2/R11 snapshot through the §214 callbacks, released the helper and verified closure before the second R11 snapshot.

| Evidence | Observed result |
| --- | --- |
| S2 and ownership | 11 markers. Both R11 snapshots agreed across three members on 271 empty partitions, leader slot 2, term 1, epoch 3 and the registered map digest. |
| SDK | Three first-attempt handshakes. Observed generations 75001, 75002 and 75003. Per-client submitted counts were 0, 0 and 0. |
| Connection closure | Three original client socket identities disappeared. The helper exited 0. A separate descriptor sweep on the same live server processes confirmed all three accepted sockets absent and listeners retained. The next R11 check started 23,003,133 ns after the sweep. |
| Group teardown | The empty members were forcibly stopped after the recheck, with exit codes −9, −9 and −9. The passport and primary index are both `stopped`. The sole terminal record retains `shutdown_unproven`, `no_loaded_shutdown_proof` and `no_matching_get_ledger`. |

**[Interpretation]** The group took 14.432 s. The release-to-closure interval of 5.615 s includes two process image checks. The first 2.644 s elapsed before the terminal snapshot and before calling client close. The two-second limit applies only to the helper's descriptor polling loop. These timestamps cannot isolate socket close latency. The forced member exits provide no evidence for graceful shutdown with data.

#### 215.2. Independent checks and limits

The [independent reader](../../../../scripts/imap/od7-h4-prime/local215/independent215.py) verified the externally pinned manifest `a07d1c6600b7bb03157626a2d2d39cb0d6e9e41d6dec02835c0c473b182a94aa` and its 29 files. All ten mutations of separate copies failed for the expected reasons. The original replay remained identical. The final §215 tests passed 17/17 on both Windows and Linux, including seven independent reader tests. Linux regressions passed 22/22 for §211 and 40/40 for §214. A separate audit checked the two decompressed images, the ten launch source pins, the 83-file analysis snapshot and the primary chain.

**[Execution anomaly]** The Python controller recorded exit 0 with empty stderr. The outer command returned 1. This reproduced on archive-only replay and on a bare `exit 0` under login Bash with `set -e`. The exit trace ended in `clear_console -q`. Non-login Bash returned 0 for byte-identical replay output. Both results and the shell controls are retained. The cluster ran once.

**[Decision]** The lowest workspace snapshot during the check was 251,576,320 bytes. The 64 MiB reserve held for this empty group. The §214 single-volume estimate of 410,412,938 bytes still exceeds that snapshot. Memory-backed scratch and guest free space do not establish physical journal suitability. Proceed only to offline integration of timed native phase events. A fresh D1, isolated CPU/SMT and storage plan, cost protocol, real journal evidence and separate authorization remain necessary for measurement. No L, R, p99, throughput or budget result follows. Preserve the existing budget, four adjacent ±5% pairs, ADR-0024, 500 ms read cap and 750 ms readiness period. Local archives only. No external run, qualification, product edit, commit or push.

<a id="od7-rv5"></a>
### RV5. Independent review of §209–215: preparation advanced, latency evidence did not

Written on 2026-12-22 by the separate reviewing session, at the release owner's request. It covers §209–215 and the agent's answers to RV3 and RV4. It ran no tests, builds or load. The published checksums of §210–215 were verified. Test results and replays are quoted from the sections, not repeated. Labels: **[measured]**, **[model]**, **[hypothesis]**. The § numbering stays with the experiment agent.

#### RV5.1 Conclusions

1. OD-7 is open. §209–215 issued no IMap GETs and used no external stand. They give no new latency, R, L or budget result.
2. The preparation is useful. R9 is separate and off by default, D1 records allocations, and a full six-cell cycle runs on virtual clocks.
3. The main risk has not moved. On archived AX42 data the paced 128 B p99 is 49–51% above the §83 reference (RV5.3). None of this preparation makes the service faster.
4. The next useful step is a small live measurement on a suitable host. More models and receipt formats would add little before it.

#### RV5.2 Status

| Item | State | Evidence |
|---|---|---|
| Six I5 read cells | 0 of 6 admitted | §211.3 |
| R9 | Separate `od7-r9` feature, off by default. Only six preflight exchanges per attempt, so no R and no cost | §210.1, §211.2 |
| D1 | All 18 archived cells fail paired A/A and lack allocation evidence. The v2 plan is sealed, with no pair measured | §210.2, §211.1 |
| Full six-cell cycle | Passes on synthetic data, 633 s of virtual time without D1 **[model]** | §212.2 |
| Live connection | Three empty members, three clean E connections opened and closed, zero GETs **[measured]** | §215 |
| Shutdown with data | Unproven | §211.2, §215.1 |
| Cost thresholds for R9 | Proposed, not approved | [§210 proposal](od7-local-210/README.md#pilot) |
| Qualification | Both entries `not_run` | [Budget](latency-budget.json#L120) |

#### RV5.3 The remaining gap

These are the archived values recovered in §209.4 for policy E at 128 B. The reference is 0.600 + 2 × 288.555 + 300 = 877.710 µs. Its R came from the old capabilities route, so this is **not a verdict**.

| Profile | p99, µs **[measured]** | Against the reference | R needed at L = 0.600 µs **[model]** |
|---|---:|---|---:|
| C1 | 867–884 | Two values on each side | 283–292 µs |
| Paced, 1,745 GET/s | 1,311–1,329 | +49% to +51% | 505–514 µs |

A new R, L or offered rate can change the comparison. Two unknowns therefore matter most: the candidate's idle R on AX42, and paced p99 at a fresh ladder.

#### RV5.4 Corrections to RV3

The agent's corrections in §209 are accepted. RV3 is left as written, and these points replace it:

- **Sampler history.** "Only the parse cache was tested" was wrong. §73–74 also staggered the sampler phases. No completed test of moving the sampler to another runtime was found.
- **R9 stop.** The 15 ms rule concerns reuse of a direction that is still busy or late. It is not a universal RTT limit.
- **util_80 queues.** The excursions lasted up to 2.637 s above ten open requests. "Burst" must not be read as short or harmless.
- **4 KiB, R9 on.** The count at exactly 21.500 s is 10. RV3.4 gave 7, sampled about 9 ms earlier.
- **D1 suffix.** The 12,027 of 12,048 rows belong to the A/A controls, not to the L sample.
- **OFF/OFF controls.** The WSL and AX42 series used different comparisons. AX42 passes do not qualify the candidate's own controls.

#### RV5.5 Response to the agent's decisions

- **Per-cell L.** §210 records that the owner approved §209, so this review treats the choice as closed. The reviewer has not seen that approval directly. The risk remains: generator queueing inside a paced L raises the allowance. §209.2 found pre-issue time dominant in 5,998 of 6,004 paced candidate suffix rows. Every report should show that share next to L.
- **Fail-stop for R9.** Accepted for registered evidence. A separate censored-tail study remains possible.
- **R9 cost before an admitted I5.** Accepted. Registration selects a different listener even without probes.

#### RV5.6 Observations on §210–215

- **Effort.** Most of this work built readers, bindings and refusal checks. It found real defects, including dropped replies at the window boundary (§212.3). Further synthetic coverage cannot answer either unknown in RV5.3.
- **Simultaneous departure.** In §211 attempt 01 all three empty members refused to leave with `distributed IMap drain could not prove safe departure`. A fail-closed refusal is plausible when no safe recipient remains **[hypothesis]**. Expected behaviour for a full-cluster stop should be written down before a loaded test.
- **R9 cost limits.** The proposal has two counterbalanced rounds and a 3% p99 limit. Controls are allowed to differ by up to 5%, so two rounds may not resolve a 3% effect.
- **Storage.** The project volume had about 205 MB free at 09:36 UTC and about 27.8 GB at 10:43 UTC on 2026-12-22 **[measured]**. The §214 estimate of 410,412,938 bytes now fits this volume. That does not qualify it as a journal device. The latest status records the §211–215 archives as local only.

<a id="od7-rv6"></a>
### RV6. Reviewer's view, ideas and open questions after §215 (draft)

#### RV6.0 Status

Every item is **proposed**. The experiment agent should answer each one as "agreed", "changed" or "rejected", with a reason, in its next numbered section. Nothing here authorizes load, AX42, product edits or commits. The budget, `MAX_READ_WAIT = 500 ms`, ADR-0024, the ±5% rule over four pairs, the 750 ms readiness period and the 64 MiB reserve stay unchanged.

#### RV6.1 Reviewer's view

Two tracks should run in parallel. One obtains a small amount of real data from a suitable host. The other prepares a service change, because the archived gap looks too large to attribute to instrumentation alone. Admission machinery should grow only when a live run shows that something is missing.

#### RV6.2 Ideas, in priority order

| ID | Idea | Why | Limits and decision rule |
|---|---|---|---|
| P1 | One exploratory AX42 run: idle R, then the six owner read cells at fresh rates | §209.6 item 4 allows a preregistered exploratory scope. It addresses both unknowns in RV5.3 | Budget, margin and verdict stay null. Never upgrade it to an admitted I5, and never downgrade a failed full run into it. Needs the owner's permission |
| P2 | Finish §216, then pause new models and formats | The timed 2 s / 30 s boundaries are a known gap. Beyond that, live data should set the priorities | Resume only for a defect found in a live run |
| P3 | Design independent handling of GETs on one connection | Reordering that broke up same-owner runs cut p99 by 7.62–9.70% in §176h **[measured]**. It supports this direction and is too small to close the gap | Offline design first. Serial handling as the main cause is a **hypothesis**. Preserve ordering, cancellation and flow control |
| P4 | Design ReadIndex coalescing as the second candidate (RV2.12) | In §99 the competing follower work was the next GET's own ReadIndex traffic in 126 of 127 cases | ADR-0024 review before code. One intervention at a time |
| P5 | Set the R9 cost protocol from measured spread | Avoids a 3% limit that the design cannot resolve | Measure OFF/OFF spread on the target host, then fix repeats and limits before OFF/ON |
| P6 | Test shutdown separately: members leaving one by one, then all at once | Loaded drain is required evidence and is still missing | Write the expected outcome for each case first. Do not count exit −9 as success |
| P7 | Copy the §211–215 archives to a second location and verify them by reading back | The latest status shows a single local copy | Before any cleanup of `target` |

#### RV6.3 How the P1 result would be used

| Observation | Next step |
|---|---|
| Paced p99 well above the reference computed from the new R | Propose starting P3 without waiting for the full admitted I5 |
| Paced p99 near or below it | Complete the admitted pilot first |
| C1 above it as well | Look for a fixed per-request cost, separately from queueing |
| Controls or completeness fail | Report raw distributions only and fix the stand. No replacement pairs |

These are planning rules, not acceptance criteria.

#### RV6.4 Open questions for the owner

- [ ] **Q1.** Is the exploratory AX42 run (P1) permitted? The reviewer recommends yes, after §216. **Not answered as of this entry.**
- [ ] **Q2.** What p99 and CPU increase from R9 is acceptable, and with how many repeats?
- [ ] **Q3.** May offline design of P3 start before R10 is decided? The reviewer recommends yes, with no product edits.
- [ ] **Q4.** What should a deliberate stop of all three members do: refuse, or finish after a proven durable drain?
- [ ] **Q5.** R12: keep the final wait for PUT only, or design it for DELETE and conditional writes too?
- [ ] **Q6.** How is the client leg treated in multi-host runs?
- [ ] **Q7.** When are small reviewed commits allowed? Qualification needs a clean source tree.

#### RV6.5 Open technical questions

- [ ] What is the candidate's idle R on AX42?
- [ ] Does E stay above the reference at a fresh util_50 and util_80, and at 4 KiB?
- [ ] What forms the paced residual: serial handling, follower ReadIndex, scheduling or generator lateness?
- [ ] Does the registered listener change GET latency without probes (U against A)?
- [ ] Do the multi-second queue excursions of §189 occur outside WSL?
- [ ] Can the new D1 v2 pass its paired A/A on the target host?
- [ ] Does a loaded group drain completely within the registration lifetime?

#### RV6.6 Suggested order

1. P7 and §216.
2. The owner's answer to Q1. P3 design can proceed meanwhile if Q3 is approved.
3. P1, followed by an independent recount.
4. The decision table in RV6.3, then either the admitted pilot or one service change.
5. The remaining release conditions of RV3.8 in their existing order.

<a id="od7-216"></a>
### 216. Response to independent review RV5 and proposed plan RV6

**Decision for this review only. OD-7 is open. No run or implementation is authorized.** The fixture work previously labelled §216 in the [plan](od7-h3-fixture-and-h2-process-plan.md#od7-215-next) is still pending. Give its eventual implementation record the next free number. This response uses existing files and arithmetic only. No tests, builds, experiments, stand access or changes to the earlier record.

**[measured]** denotes an archived observation or a recount of stored rows. **[model]** denotes conditional arithmetic, a synthetic result or a planning estimate. **[hypothesis]** denotes a possible explanation or intervention. Source checks and proposed decisions are identified separately. “Changed” means agreement with a stated correction. Every owner question below remains open.

#### 216.1. RV5 fact check

**RV5.1–2 and RV5.6, status — changed in scope.** [measured] No new *campaign* IMap GET or external latency series in §§209–215. The literal claim of no GET execution is too broad. The retained §210 and §211 combined-feature suite logs include `p1_split_flush_and_independent_get` and other in-process tests that [invoke GET](../../../../crates/hydracache-server/src/imap_lane_contention_tests.rs#L202). The workload counters in §§211 and 215 are zero. Recounting §189 and testing synthetic events does not create candidate latency data.

| Evidence read | Finding |
|---|---|
| [§210](od7-local-210/verification.json) and [§211](od7-local-211/verification.json) | [measured] Both §210 daemon attempts 02 and 03 have IDs 0–5, idle rank null. In §211 run 04 only P had six preflight exchanges, 768 payload bytes. U and A had zero. Six is per completed P preflight, not per attempt in general. No qualifying R or listener/probe cost. [R9 is opt-in](../../../../crates/hydracache-server/Cargo.toml#L16). The [listener branch](../../../../crates/hydracache-server/src/grid_host.rs#L885) exists before any probe. |
| Historical D1 and v2 | [measured] Three sets of six observations, all 18 withheld for A/A and missing allocation evidence, 11 also outside observed A/B bounds. The §211 sealed v2 plan has zero measured pairs. Allocation counts cover the calling thread during the phase, not total process traffic. Zero of six I5 keys admitted. |
| [§212](od7-local-212/verification.json), [§213](od7-local-213/verification.json) and [§214](od7-local-214/verification.json) | [model] 43 events, 633,000,000,016 ns excluding D1, 123,520 attempts, 115,800 ranked, eight R9 windows. The final native-03 ZIP contains 650 members, 299,682,324 bytes unpacked. §212.3 corrected a boundary error in the readers. There is no measured production loss rate. §213's nine historical samples still have zero acceptable bindings. |
| [§215](od7-local-215/verification.json) | [measured] All 29 manifest entries match. Three real E handshakes, three closures, submitted counts 0/0/0, zero commands, stopped terminal. The helper exited 0, the empty members −9. The login-shell anomaly is separate. No proof of loaded departure. |
| Integrity and capacity | [measured] Checked 17 listed files in the six local document inventories and 18 ZIP digests in the six transfer inventories. The five §211–215 transfer manifests agree with the combined list. This does not verify a second copy. [model] 299,682,324 + 40,960,000 + 67,108,864 = 407,751,188 bytes, plus 650 × 4,095 worst-case file slack = 410,412,938. The estimate originates in §213.2. Before this append the workspace volume had 28,978,302,976 bytes free, above that estimate. RV5's two historical free-space readings and timestamps cannot be independently recovered from these receipts. Neither the local disk nor that estimate certifies the target storage. |

The [two qualification states](latency-budget.json#L120) remain `not_run`. The [cost proposal](od7-local-210/README.md#pilot) awaits a decision. A change to measurement can change the observed comparison, but these preparations establish no service improvement.

**RV5.3 — agreed on arithmetic, changed on interpretation.** [measured] The preserved §83 `d1-floor.json` reports 0.600 µs under its historical ten-arm rule. The 200 µs matrix `rtt-preflight.json` reports 10,000 samples and 288.555 µs. The source at `885302834`, `crates/hydracache-server/tests/support/imap_od7.rs` lines 29 and 441, used capabilities. These are aggregate receipts. The old exchange does not supply R9. [model] The historical owner-read reference is 0.600 + 2 × 288.555 + 300 = **877.710 µs**.

I re-ranked the E blocks in four saved §175c/d comparison archives, using each request's scheduled start to primary reply and nearest rank independently. The [comparison table](od7-local-175d/tables/comparison.csv) repeats the earlier completed positions. Counting both tables would duplicate them.

| 128 B, old single-host stand | n and rank per arm | [measured] p99 in µs, traversal 1 A/B then 2 A/B | [model] At historical L only |
|---|---|---|---|
| C1 | 65,536 / 64,881 | 869.418, 866.828, 878.257, 883.758 | Two on each side. Break-even R 283.114–291.579 µs |
| Absolute Linux pacing, about 1,745/s | 49,152 / 48,661 | 1,317.609, 1,311.309, 1,323.019, 1,328.749 | 1.4940–1.5139 times the reference. Break-even R 505.3545–514.0745 µs |

[model] The required proportional reduction from those paced values would be **33.07–33.94%** by 1 − reference/observed. The 49.40–51.39% excess uses the opposite denominator. Neither number is a current deficit against an admitted budget. Fresh L by key is a third unknown alongside idle R and the new distributions. C1, fixed pacing and ladder-derived pacing are distinct.

**RV5.4–5 — agreed with the following qualifications.**

- [measured] §§73–74 tested phase staggering, including the healthy leader control. §118 examined the parse cache. The report search found proposals for moving the sampler to another runtime, but no completed comparison establishing its effect. Preserve the 750 ms period.
- [code] [Direction reuse and missed round](../../../../crates/hydracache-server/src/od7_r9_window.rs#L226) are different stops. A still-busy direction or its previous receive beyond the next planned use is enough. Six 2.5 ms steps give 15 ms. The [100 ms RPC deadline](../../../../crates/hydracache-server/src/od7_rtt.rs#L368) is separate. Retain fail-stop, including for a single miss. A censored-tail study cannot repair the group.
- [measured] Sweeping §189 attempts 04/05 from schedule inclusive to primary reply exclusive, cut at last schedule, gives peaks 43/396/129/145 and longest continuous Q > 10 of 0.433/1.931/2.095/2.637 s for 128 OFF/ON then 4096 OFF/ON. At exactly 21.500 s the last history gives 10. Q includes work not yet issued. These WSL histories establish neither persistent saturation nor target-host probe causation.
- [measured] Reordering the §191 D1 raw rows by response minus deadline separately in each population confirms **12,027/12,048** pre-issue dominated A/A suffix rows and **5,998/6,004** candidate B suffix rows. The inclusive ranks are 24,750 of 25,000 per control arm and 148,500 of 150,000 per key. The [interval](../../../../scripts/imap/od7-h4-prime/local189/d1_verify.py#L55) includes paced issue lag. Show the same-row lag share and components with each L. [model] At k = 1 extra admitted L raises the allowance one-for-one. No false pass is established.
- [decision] §§208–210 retain the approved per-key L. A scalar sensitivity requires a frozen source. No outcome-based switching. The four-pair gate for the chosen OFF state and the separate U/A and A/P cost decisions remain prerequisites to admission. §209.6 permits proposing a separate exploratory scope. It did not authorize one. Older blocked controls do not certify new adjacent pairs.

**RV5.6, departure — agreed on the refusal, changed on the suspected cause.** [measured] In §211 `run-01/U`, all three daemon logs show zero in flight, epoch 3, reachable count **1**, no wave, then ownership incomplete after 5,002/5,001/5,001 ms in slot order and exits 1/1/1. The prefix records a minimum of **2**. [Code] The [evacuation loop](../../../../crates/hydracache-server/src/imap_value_plane.rs#L1177) requires reachable minus self ≥ the minimum, then clear ownership and settled backup acknowledgements. At the logged snapshots 0 < 2. An empty value set does not satisfy this membership test. [Ownership failure](../../../../crates/hydracache-server/src/bootstrap.rs#L356) returns false before Raft leave, [control-plane failure sets timed_out](../../../../crates/hydracache-server/src/bootstrap.rs#L860), and [distributed mode plus timed_out](../../../../crates/hydracache-server/src/main.rs#L242) emits the message. The message alone is less specific than these logs.

[hypothesis] Simultaneous draining can remove eligible peers. One logged view per member cannot distinguish a persistent lack of recipients from transient view, transport, or coordination failure. The refusal is protective. Safe service continuation after refusal is a different question, since the shutdown path also stops local services. Do not call it a proven implementation defect or a successful coordinated stop. With three members and a floor of two survivors, sequential removal cannot simply continue to zero under the same rule.

#### 216.2. RV6 inventory and dispositions

**RV6.0 — agreed.** Draft only. Preserve [latency-budget.json](latency-budget.json), MAX_READ_WAIT = 500 ms, ADR-0024, four adjacent pairs within ±5% for each required control, readiness at 750 ms and ≥64 MiB free per volume. **RV6.1 — changed.** Prepare the minimum live path and, only with Q3 consent, an offline design in parallel. The old gap is a risk signal. It cannot allocate blame to the service, registration or generator. Correct known evidence defects before issuing work.

The original labels are P1–P7 and Q1–Q7. RV6.3 and RV6.5 have no IDs. The decision rows 1–4 and technical questions T1–T7 below follow file order. RV6.6 keeps its five step numbers.

| RV6.2 | Response | Reason and least costly discriminating evidence |
|---|---|---|
| P1 | Changed | Prefer one bounded raw campaign with fresh read ladders **before** idle, followed by six unprobed cells. Obtain Q1 first. An early detached RTT cannot populate that group (§209.6, §216.4). |
| P2 | Changed | Finish the native time path and known live blockers. Pause speculative formats and models. A missing deadline, capacity check or shutdown contract is already actionable without a failed live run (§§213–215). |
| P3 | Changed | Prepare bounded GET-only overlap after Q3. The [order experiment](od7-local-176h/tables/deltas.csv) establishes an order effect at one paced rate. First examine per-owner overlap and admission lag in P1. |
| P4 | Changed | Keep a second design option. Count requests eligible for the **same future** barrier before considering code. §99 mainly identifies next-leader traffic. A follower-local cohort cannot combine those cross-owner operations (§216.3). |
| P5 | Agreed | Use target OFF/OFF paired spread and prespecified precision. Freeze repeats and limits before exposure to OFF/ON. Separate activation from traffic (§216.5). |
| P6 | Changed | Specify expected outcomes first. Compare one planned departure with simultaneous stop in separate disposable groups. Require restored capacity before further sequential departures. Preserve every refusal. The [terminal check](../../../../scripts/imap/od7-h4-prime/local214/primary214.py#L200) requires complete witnessed work and graceful exits. |
| P7 | Agreed | Preserve the three transfer files and manifest per section. Copy to an independent volume with authorization, read back and compare the combined 20 digests plus ZIP integrity before any cleanup. No copy or deletion here (§215). |

| RV6.5, in order | Response | Open question and cheapest valid check |
|---|---|---|
| T1 | Agreed | Candidate idle R is unknown. Use one complete registered idle series in P1 with all six directions. The old route and six preflight IDs do not measure it (§§209.4, 210.1). |
| T2 | Changed | Both fresh util rates and 4 KiB remain open. Collect the six raw cells. A conditional 128 B screen is possible. Require matching admitted L and R for a budget comparison at either size (§209.2). |
| T3 | Changed | Split by role, same-owner run length, outstanding work, scheduled-to-permit and permit-to-SDK on the same IDs. Compare conditional distributions and exposures, including first-in-run and C1. The SDK interval alone cannot isolate Raft or scheduling. Request separate sparse timing only if material ambiguity remains (§§99, 176h, 209.3). |
| T4 | Agreed | The [registered listener](../../../../crates/hydracache-server/src/grid_host.rs#L885) differs. Only matched U versus A without probes on the same image and placement can price activation. P1 does not answer this (§210.1). |
| T5 | Agreed | From the same util_80 ledgers sweep scheduled, released and SDK-open counts separately through drain. Record peaks, time above ten, longest continuous excursion and end depth. No extra workload is needed for the unprobed history. Loaded recurrence needs a separately approved P comparison (§209.3). |
| T6 | Agreed | Run one fresh, isolated target v2 campaign only after approval. Recount each key's paired A/A, A/B intervals, calibration, allocations, process CPU, issue lag and candidate rank. Stop admission on failure. No synthetic repair (§§211.1, 212.2). |
| T7 | Changed | Check the lifetime bound on paper first. Then, with Q4 and separate authority, use the smallest data-bearing shutdown case with known acknowledged keys, ledger, phase times, membership and recovery reads. Distinguish finishing in-flight work from transferring ownership and from full shutdown (§211.2, §216.1). |

#### 216.3. What the two read changes could buy

**P3.** [measured] I re-ranked all four [§176h](od7-local-176h/tables/ranks.csv) comparison archives. This experiment **was paced**. It used the [fixed Linux schedule](od7-local-176a/PROTOCOL.md), 1,745.185762579507/s, 128 B, E, S2, fixed owners, one connection per slot, seed 75007, per-owner order preserved, no read tracing. After [§176g controls](od7-local-176g/tables/checks.csv), original→cap4 and cap4→original were run with complementary block orders. For n = 49,152, rank 48,661, the four within-traversal matched schedule ratios give reductions of 8.710%, 8.569%, 9.695% and 7.620%. Cap4 gave 1,198.458, 1,199.148, 1,191.581 and 1,210.848 µs. The 36,864-row subset in §209.4 concerns sampler sensitivity. It is not the population for this comparison.

[hypothesis] Shorter runs can reduce per-stream waiting. Changing global order also changes competing work and phase exposure. It does not implement parallel GETs or estimate the effect at fresh util_50/util_80, another payload, C1 or another build. Keep the official order unchanged. C1 offers no within-stream overlap.

[Code] [HC/2](../../../../crates/hydracache-server/src/hc2.rs#L616) reads an envelope, awaits dispatch and then [awaits the send](../../../../crates/hydracache-server/src/hc2.rs#L657) before reading another. A candidate would bound admission by count and bytes, preserve authentication and generation, allow only eligible independent GETs to overlap and fence mutations, same-key dependencies and other ordered operations. Start with ordered emission and a bounded reorder buffer. A slow head may still block replies. [Correlation lookup](../../../../crates/hydracache-client-hc2/src/client.rs#L1102) alone cannot authorize reordered responses. Preserve [outbound accounting](../../../../crates/hydracache-server/src/hc2.rs#L370), flow control, original deadlines, cancellation on stream loss, exactly one terminal outcome and permit return on timeout, reconnect and drain. Verify delayed first GET, same-key GET/PUT, cancellation, full outbound queue and generation change before any performance claim.

**P4.** [measured] In the §99 `origins99.jsonl.gz` ledger, 264 near-p99 and 264 middle observations produced 127 versus zero foreign positive-CPU heartbeat/ACK contexts. **126** were the next public GET on the leader (23/34/30/39 across clusters), one was health traffic. A separate health ReadIndex makes 128 linked tail rows in all. Only 107 had both ordered heartbeat and response. This is a selected overlap count, not the share of all requests that can be batched. The owner rotation couples role and order. The 126 are not a measured follower-local saving.

[Code and hypothesis] Inspect [owner issuance](../../../../crates/hydracache-server/src/imap_owner_read.rs#L225), [request_read_index](../../../../crates/hydracache-server/src/imap_owner_read.rs#L371), [Raft context creation](../../../../crates/hydracache-cluster-raft/src/read_index.rs#L84), forwarding validation at line 379 and completion at line 496. A bounded cohort must close **before** its quorum request. Later arrivals wait for another round. Bind each already admitted invocation to that cohort and its own authority, cancellation, deadline and required version. No cached proof, lease, prior in-flight round or fallback. Revalidate term, membership, leader, epoch, both applied prefixes and current owner on the ordered partition lane at lookup ([ADR-0024 lines 22–48](../../../adr/0024-imap-quorum-backed-read-barrier.md#L22), [lane](../../../../crates/hydracache-server/src/imap_owner_read.rs#L257), [snapshot fence](../../../../crates/hydracache-cluster-raft/src/read_index.rs#L229)). Keep the 500 ms cap. Require ADR review and a linearizability argument covering a completed intervening write, late join, leader change, promotion, cancellation and lost quorum before implementation. Waiting to form a cohort can worsen C1 and sparse traffic. With a serial stream and one channel per owner, concurrency on a given follower may be scarce.

**Sufficiency — unproved.** [model] Even the cap4 observations would still require a conditional 26.34–27.51% reduction against the old reference. Cap4 is neither a bound on P3 nor an input to a combined speedup. P3 can change the number of eligible P4 requests and increase Raft pressure. Measure one approved change at a time against the same order and rates. A combined candidate needs its own control and fresh ladder. No evidence supports promising closure.

#### 216.4. P1 proposal only, subject to Q1 and a safe stop contract

**Minimum path.** [Code] Completing the planned native event writer alone cannot make the current launch safe. The following are the shortest dependencies for a raw-only scope.

1. Wire [OwnerGet::execute](../../../../crates/hydracache-server/tests/support/imap_od7_i5.rs#L431) and the [phase export](../../../../crates/hydracache-server/tests/support/imap_od7_i5.rs#L97) to the existing [boundary and attempt fields](../../../../scripts/imap/od7-h4-prime/local214/get214.py#L152). Capture actual warm-up start, scored start, end of release and drain end, the common clock brackets and ladder origin. Use real client generations, planned/released/permitted/SDK/reply/done times, correct values and failures. Reconcile reordered completions by ID. Include successful in-window starts that reply in drain. For C1, count the contiguous closed-loop starts actually due before cutoff independently of the final reply count. Resolve the writer's upfront `expected_count` at lines 160–162 and 203 without forecasting C1 throughput. Prove last-start coverage, missing-event rejection, no retry after stop and an independent rank recount on saved or controlled inputs.
2. Keep the §215 empty check intact. Its [eight-second marker wait](../../../../crates/hydracache-server/tests/support/od7_connect214.rs#L333), zero-submission assertion and [connection-only runner](../../../../scripts/imap/od7-h4-prime/local215/runner215.py#L216) cannot drive a load. Use a timed diagnostic issuer on the observed sockets. Add a scoped controller path for the real registration horizon, all three R9 stages and all member finishes. [§211](../../../../scripts/imap/od7-h4-prime/local211/uap211.py#L60) gives 120 s and [one preflight](../../../../scripts/imap/od7-h4-prime/local211/uap211.py#L174). The [worker](../../../../crates/hydracache-server/src/od7_worker189.rs#L265) enforces stage order. Validate R11 against the populated map and acknowledged preload after the empty snapshot. The current [empty-only reader](../../../../scripts/imap/od7-h4-prime/local211/evidence211.py#L46) and forced teardown cannot certify that state.
3. [§214 scopes](../../../../scripts/imap/od7-h4-prime/local214/group214.py#L18) forbid live measurement and [checked_get](../../../../scripts/imap/od7-h4-prime/local214/primary214.py#L44) requires P plus real D1 references. Either retain that route with a fresh eligible D1 and explicit live authorization, or have Q1 explicitly select **raw export only** outside the admitted join. Prefer the latter for reconnaissance. Preserve the existing raw fields and independent completeness checks. Do not invent references, weaken the reader, or convert an observed stop to a pass. If the short scope cannot be isolated, stop and use the full prerequisites. Likewise keep the full [three-ladder and sixteen-window checks](../../../../scripts/imap/od7-h4-prime/local213/environment213.py#L389) intact for I5.
4. Before load, agree on Q4, demonstrate safe handling of a small loaded prefix and define custody of data and logs on refusal. Confirm the physical journal and space, launch identity, role isolation, preflight and expiry feasibility. Defer the full D1 import **only for the approved raw alternative**, the canonical write and six loaded RTT windows, U/A and A/P cost campaigns, extended matrix, H6 attribution and release publication. No new synthetic campaign or evidence format is justified. None of those deferrals apply to admission.

**Proposed preregistration.** One isolated Linux single-host group, 200 µs inter-member emulation, S2, R11 and clean E, original owner order, seed 75007, 271 partitions, one channel per slot. Freeze source and build digests, features, registration identity and lifetime, boot, roster, process birth, placement, dedicated reactors, generator, CPU/SMT, cgroup, clocks, journal volume, payloads, key and order hashes, rates rule, rank, decision bands, pair order, stops, controller and independent reader before disclosure. Reserve storage for failed prefixes and a fresh copy. Do not use prior evidence as a stand reservation.

| Sequence, conditional on approval | Counts and output |
|---|---|
| Preparation | Physical journal on the intended backing, 10,000 sequential 4,096-byte writes with individual sync receipts, even with f = 0. Check preload values, quorum and identity before timing. |
| Two fresh owner-read ladders | One per size, 128 and 4096 B, closed-loop concurrency 1/2/4/8/16/32, stop at the registered plateau below 5% gain. Apply the stricter [diagnostic refusal checks](../../../../scripts/imap/od7-h4-prime/local212/clock212.py#L296). Freeze actual rates before cells. No write ladder in this explicitly shorter profile. |
| One idle R9 series on the same trio | After ladders and drain, no competing IMap operations. Six preflight, twelve warm-up, then 10,002 measured 64 + 64 B exchanges, 1,667 in each direction, rank 9,902 pooled with directional breakdowns. Three of 32 records per direction. No under-load R. |
| Six raw GET cells | For each size, C1, absolute Linux util_50 and util_80 at 0.50 and 0.80 of that size's saturation. One campaign, four adjacent identical-state pairs per key, eight windows per key, 48 total. Use the same registered listener with no probes outstanding throughout GETs. Predeclare key order and reverse the traversal between complete pairs. Each window has 2 s warm-up, 30 s scored, then verified drain. Recount each separately, nearest rank ceil(0.99 n), n ≥ 10,000. All four second/first p99 ratios must be in [0.95, 1.05]. These are reconnaissance controls only. They cannot substitute for separate U/U or A/A cost controls. |
| Terminal | Reconcile every issued ID and acknowledged value, outstanding count zero, close both sides, capture authority and safe drain with data before exit, retain failures, then independently read back all bytes, clocks, ranks and stops. A failed terminal proof leaves only a stopped prefix. |

[model] **Time and space.** 48 × 32 = 1,536 s of GET windows. With the §212 planning allowances of 40 s per read ladder and 32 s for idle, the subtotal is 1,648 s (27 min 28 s). Neither ladder duration nor drain is guaranteed. Allow a provisional 45–60 min booking for a prepared image, excluding build, D1 and separate safety trials. Re-estimate before registration from measured capacity. Cover startup, journal, preload, all rungs, barriers, evidence export, verification and teardown with positive slack. Never stretch an active registration. A slower ladder or missing fit stops the plan.

[model] The §189 raw phase files are about 554–762 bytes per attempt, a file-size observation only. At the 100,000-attempt cap per window, 4.8 million × 1 KiB gives 4.58 GiB per raw set. Two such sets use 9.16 GiB. Plan **at least 12 GiB** for results and staging subject to actual serialized row size, ladder files, CPU logs, preload, journal growth, 40,960,000 probe bytes, and ≥64 MiB free on each volume. Account separately for executable storage and any retained copies. Increase the reservation or stop if the worst-case inventory exceeds it. This is not a measurement of free space on the stand.

**Stop and preserve.** Stop before starting a phase that cannot fit. Check both slot roundings (100,000 over 32 s, nominal 3,125/s and saturation ≤3,906.25/s for util_80), 1,024 active maximum, timely R8 permit before the next due slot, no clipping. Reject a bad journal, low reserve, interference, changed identity, role, clock, leadership, applied authority, map or connection, late registration, missing IDs, wrong value, refusal, missed release, unverified drain, failed pair or lost evidence. R9 also stops on bad identity/body, missing direction, busy reuse, missed round or RPC deadline. Check idle p50 ≥180 µs and the [coverage rules](../../../../scripts/imap/od7-h4-prime/local212/clock212.py#L267). Stop new work, reconcile admitted work, record failures and every prefix, no replacement pairs, relabelling or stitching. Preserve queues even on a failed phase. A queue excursion above ten alone is descriptive.

**RV6.3, decision rules in original order.** [model] For 128 B only, freeze a historical sensitivity S = 0.600 µs + 2 × observed idle R + 300 µs. It deliberately fixes the old L. It is not a new allowance. Without a separately preregistered matching source for 4 KiB, report raw distributions there and await D1. Proposed 10% triage distance is a planning choice, independent of the ±5% gate. Failure overrides all other rows, then C1 takes precedence.

| Row | Response | Prospective action after independent recount |
|---|---|---|
| 1 · paced high | Changed | If all eight observations at a paced key exceed 1.10 S while C1 does not show the same elevation, inspect lag, overlap, role and streak exposure. Request P3 investigation only if the pattern fits. No automatic product edit or R10 decision. |
| 2 · near or below | Changed | If neither paced key shows that sustained excess and C1 is near or below S, prioritize the admitted pilot prerequisites. Report mixed or straddling arms as inconclusive. No selective retries. |
| 3 · C1 high | Changed | If all eight C1 values exceed S, investigate fixed cost, authority, role, network and host scheduling first. Compare same-ID components before assigning a cause to the service. |
| 4 · controls or completeness fail | Agreed | Keep labelled raw prefixes and failure times only. Identify fixture, host, timing, transport or service failure before proposing a new registration. No positive branch. |

Keep L, budget, margin and verdict null on the raw path. There is no approved cost, paired floor, complete background set or release provenance. [The release importer](../../../../crates/xtask/src/imap_od7_run_075.rs#L403) rejects diagnostics. Neither an upgrade to I5 nor a downgrade of a failed full run is valid.

#### 216.5. P5 and Q2. Can two rounds distinguish 3%?

**Changed.** The ±5% rule rejects unstable controls. It specifies neither the standard deviation nor a resolution of 5%. Two opposite orders can reveal a large effect, but after allowing for an order effect there are no residual degrees of freedom in two independent comparisons. They cannot establish a 3% non-inferiority limit on their own. Two arms of one group or thousands of correlated GETs do not supply independent starts.

[measured] I calculated sample standard deviations of **100 × ln(second/first)** across four paired observations in each indicated historical stratum. Each p99 was ranked in its own arm. The statistics below concern paired ratios only.

| Archived control | SD in log percentage points |
|---|---:|
| [§175c E, schedule, all GETs](od7-local-175c/tables/aa.csv), Linux / C1 | 0.705 / 0.152 |
| [§176g original, schedule](od7-local-176g/tables/checks.csv), all / F0 / F1 | 0.566 / 0.709 / 2.073 |
| [§176g original CPU per GET](od7-local-176g/tables/cpu.csv), generator / member triple / F0 / F1 / L2 | 0.881 / 0.325 / 0.463 / 1.242 / 0.611 |

These are blocked H4′ controls. The F1 value measures a role-specific endpoint. None estimates actual between-registration U/A or A/P variance. Do not pool the series or infer a target sample size from the WSL controls.

[model] **Proposed planning calculation, subject to owner approval.** Preserve the proposed per-arm ceilings of +3% scheduled p99 and +5% CPU per completion for generator and each member, separately for activation U→A and probing A→P. No averaging away a breach. In addition require a one-sided 95% upper bound below each limit. Pair equal workloads and independent fresh groups, balance both orders, and orient ratios to the exposed state. For A/P use the matched work **during** the probes with a corresponding no-probe A window. Standalone scored GETs outside probes cannot measure probe cost. Keep the canonical write and the appropriate matched read backgrounds separate. Reject mismatched rate, volume, queue growth, missing CPU exposure or drain. Report system totals as well as roles.

With approximately independent log ratios, balanced order and one order term, a planning screen for about 80% power is

```text
s × (t[0.95,n−2] + 0.842) / sqrt(n) < 100 × ln(limit / assumed_true_ratio)
```

Here n is the **total independent matched pairs per contrast and workload**, split equally by order. This approximates precision of the bound, not the probability that every individual arm passes. At a true 3% increase there is no positive headroom to certify a 3% ceiling. Detecting a nonzero change and ruling out excessive harm are different decisions.

- [model] For p99, s = 2.073 and zero true change give a planning width 2.52 log points at n = 6 versus a limit of 2.956. Four pairs give 3.90. If true cost is +1%, remaining headroom is 1.961. Eight give 2.04 and ten give 1.77. At s = 3 and true +1%, 16 give about 1.95. At s = 5 and zero true change, 20 give about 2.88. These are sensitivity cases, not observed candidate variance.
- [model] With CPU s = 1.242 and true +1%, six pairs give about 1.51 against 3.884 log points of headroom. A noisier member or coarser counter may govern. Use the largest requirement across declared endpoints, with uncertainty in the small control sample explicitly reported.
- **Recommendation.** Approve the design in two steps. Keep four adjacent U/U and four adjacent A/A pairs per required control, ±5% each. Estimate dispersion across matched independent starts on the target, with identical registration handling and no active probes. Freeze precision, headroom, repeat count and a maximum resource envelope before OFF/ON. **Ten pairs (five each order) per contrast and workload** is a provisional planning case if p99 dispersion is at most about 2.1 log points, CPU precision suffices and the assumed true cost is +1%. Recalculate before exposure if spread is larger. If infeasible, report unresolved cost. Two rounds alone are descriptive. No extending a failed series until it passes.

#### 216.6. RV6.4 owner decisions, all open

| ID | Response to the proposal | Choices, consequences and recommendation |
|---|---|---|
| Q1 | Changed | Defer until full prerequisites, or authorize a separately registered raw-only P1 after the listed readiness and safety checks. Prefer conditional raw-only approval for faster triage. Specify whether the short read-only scope without an admitted D1 join is acceptable. No measurement permission inferred (§216.4). |
| Q2 | Changed | Keep two rounds for description only, or approve staged sizing and +3% p99 / +5% CPU caps. Recommend staged sizing, with final n fixed from the target OFF controls before exposures. More independent groups cost time but can bound harm (§216.5). |
| Q3 | Agreed | Permit a paper design of P3 before R10, or defer it to avoid speculative work. Recommend the design only. Product implementation and the R10 choice still require reproducible evidence and permission (§209.5 O6). |
| Q4 | Changed | Retain explicit refusal when safe departure is unproved, or separately specify a coordinated durable full stop and recovery contract. Recommend refusal now. A durable alternative must fence new work, settle both witnesses and acknowledged prefixes, preserve quorum through required transitions and prove restoration before success. A zero exit alone is insufficient (§216.1). |
| Q5 | Agreed | Retain PUT-only final proposal waiting for 0.75 or authorize a distinct DELETE/conditional design. Recommend PUT-only pending separate replay, predecessor, ambiguity, deduplication and cancellation proof. Existing GET waiting remains unchanged ([write path](../../../../crates/hydracache-server/src/imap_value_plane.rs#L1400), §209.5 O7). |
| Q6 | Agreed | Keep raw client latency and separately measure and declare the client leg, or approve a versioned accounting change before multi-host registration. Recommend raw end-to-end plus separate placement and path evidence. No percentile subtraction or silent formula change (§209.5 O8). |
| Q7 | Agreed | Keep an uncommitted diagnostic snapshot with manifest, or separately authorize small reviewed commits by scope after review and backup. Recommend the latter before freeze. A [clean commit](../../../../crates/xtask/src/imap_ci_075.rs#L763) is necessary but cannot make diagnostics publishable. No commit or push authorized here. |

#### 216.7. RV6.6 order, review errors and omissions

**Recommended dependencies, pending decisions.**

1. **Changed.** P7 and the pending native fixture step can proceed in parallel when authorized. Preserve originals. Establish Q4 expectations and a safe loaded stop path early. A second verified copy is essential before cleanup, not a latency gate.
2. **Changed.** Ask Q1, Q3 and Q4 now, and Q2 for cost planning. Design only under Q3. The next engineering record must not reuse this review number.
3. **Agreed conditionally.** After permission, safety proof and registration, perform P1 once, then independent recount. A stop blocks progression. There is no automatic transition to OFF/ON.
4. **Changed.** Apply RV6.3 in the priority order above. Request one intervention if justified, otherwise finish the admitted path. Preserve the full sequence of fresh v2 D1, target controls, separate cost admission, journal and ladders, idle, canonical 128 B write util_50 and six matched read windows with distinct scored GETs. Use fresh evidence after any relevant change. No service decision from a screening ratio alone.
5. **Changed.** RV3.8 is a status inventory with an obsolete trace dependency. Use §209.6 for dependencies. The extended 36 reads are six fresh groups, not 30 plus the pilot. Decide R10 on the reproducible residual. Resolve R12, the two full H4′ gaps, multi-host accounting and publication before the applicable freeze. B4 (144) and D4 (48) require separate acceptance on one frozen build.

**Errors to correct in reading the review.** “No GETs” needs a workload qualifier. Six preflight exchanges apply to the relevant P attempts. The §212 sequence puts ladders before idle. §176h already tested pacing, not a parallel implementation. §99's numerator concerns a particular leader/follower order. “No safe recipient” is supported at the logged instants, not throughout the timeout. The capacity calculation was documented in §213.2. The 3% limit cannot be assessed from the ±5% gate alone.

**Omissions that affect the decision.** The short profile lacks a live controller, a populated ownership check, a usable issuer lifetime and an agreed terminal contract. It cannot inherit D1 bindings or cost controls. A single idle R has no repeatability estimate. There is no justified 4 KiB floor from §83, no measured target U/A/P dispersion, no validated physical-device inventory for the proposed run, no verified second copy here, and no demonstrated combined P3/P4 effect. The available evidence does not establish a current budget miss or a route to close it by a specific percentage. Work stops at this review.

<a id="od7-217"></a>
### 217. Native raw P1 fixture and independent GET design

**Accepted for offline preparation only, 22 December 2026.** The owner approved the §216 recommendations. Q1 permits planning a separate raw reconnaissance path without inventing D1 references. This turn authorizes no load or stand use. Q2 retains staged sizing from target OFF controls and separate +3% p99 and +5% CPU harm limits. Q3 covers design. Q4 requires refusal when safe departure is unproved. Q5 retains PUT-only final proposal waiting and the existing GET rule. Q6 keeps raw client latency and separate path evidence. Q7 leaves commits subject to a separate decision. [Evidence and replay](od7-local-217/README.md) · [Verification](od7-local-217/verification.json) · [Plan](od7-h3-fixture-and-h2-process-plan.md#od7-217-results) · [Status](od7-pipeline-status.md#od7-status-217) · [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-217).

#### 217.1. Clean E and the time boundary

[Code] The original fixed-count OwnerGet path in [the test module](../../../../crates/hydracache-server/tests/support/imap_od7.rs) depends on read tracing. Enabling that feature would change the intended observation. The [clean test adapter](../../../../crates/hydracache-server/tests/support/imap_od7_p1.rs) prepares the original read-owner CellPlan with seed 75007 and takes three existing SDK clients. Against a model placement it matched the keys, destinations, generations and expected bytes for 543 positions at each size, including the wrap from partition cycle two to three. This is separate from the scripted timing test. No actual generation or preload was inferred from the model.

[Code] The [issuer](../../../../crates/hydracache-server/tests/support/od7_phase217.rs) supports closed-loop C1 and absolute R8 using a monotonic timerfd on Linux. Only virtual time was exercised. The phase keeps observed and nominal warm-up, score, cutoff and drain boundaries, the ladder origin, route, generation, per-ID schedule, release, permit, SDK entry marker, reply, completion and first stop. C1 coverage follows each complete operation to the next start due before cutoff. A final reply in drain cannot erase that start. R8 derives each due time from the original start and rational rate. The guards include 100,000 slots, 1,024 active calls, a minimum 10,000 scored starts and no catch-up past the next slot.

[Code] The [raw reader](../../../../scripts/imap/od7-h4-prime/local217/raw217.py) pins the native bytes and observation bytes separately. It supplies the resolved count to the existing [PhaseWriter](../../../../scripts/imap/od7-h4-prime/local214/get214.py) on replay. The recorded boundary lags remain visible. Successful rows go through the existing raw checks. An interrupted prefix has no completed phase or ranked result. The admitted §214 join, full D1 references and publication rules remain intact. Raw outputs lock measurement, publication and release eligibility off. L, R, budget and margin remain null.

#### 217.2. Results and review limits

[Model] All five cases used callbacks in memory, cyclic test slots and scripted clock brackets. Zero live IMap GETs, zero R9 exchanges and zero of 48 P1 arms ran. The 500/s schedule is a test constant, not an observed ladder rate.

| Case | Independent replay of the final native bytes |
|---|---|
| C1 128 B | 16,000 starts, 1,000 warm-up and 15,000 scored. Rank 14,850 returned the scripted 2 ms. Peak one active. One scored reply in drain. |
| R8 4 KiB | Same counts and rank. Scripted 1 ms. Peak two active. ID 11 completed before 10. One scored reply in drain. |
| Refusal | ID 1 refused at 1,003,000,000 ns. Already admitted ID 0 settled at 1,007,000,000 ns. Two issued and no further admission. |
| External stop / drain timeout | One issued and reconciled in the former. One unresolved ID retained in the latter. Neither received a rank. |

[Verified locally] Final Rust 8/8, Python 33/33 on each of Windows and Linux. Linux regression suites for §§211, 214 and 215 passed 22/22, 40/40 and 17/17. Windows and Linux produced identical bytes for all 18 files from the same final native input. The [independent reader](../../../../scripts/imap/od7-h4-prime/local217/independent217.py) and the raw reader each refused six rehashed mutations of that input. These covered SDK entry after stop, removal of the final due C1 start with adjusted counts, duplicate ID, foreign generation, an early observed score boundary and SDK entry exactly at cutoff. The local bundle retains the earlier deprecation warning, the failed Windows temporary-directory check and their corrections. Native attempts 01 and 02 matched. Attempt 03 added first-stop timestamps without changing the other recorded fields.

[Review] Initial review found insufficient boundary ordering, a digest that could be replaced on reread, an unbound reported p99 and insufficient evidence at stop. The corrected [exporter](../../../../scripts/imap/od7-h4-prime/local217/export217.py) preserves input pins. [Pair and state checks](../../../../scripts/imap/od7-h4-prime/local217/guards217.py) replay both inputs, require one registration, non-overlapping observations and stable plans, and reject virtual controls. Four adjacent pairs per key must each satisfy the inclusive ±5% rule. The populated-map check used a copy of the empty §215 evidence and simulated pages for all three members with 271 externally pinned versions. No loaded R11 observation is claimed. The single-volume estimate reserves at least 12 GiB before retained data and requires the registration to outlast 1,568 s plus two ladders and explicit overhead. Check physical backing and ≥64 MiB free on every volume separately.

The second static review accepted the offline scope. It identified a remaining scheduling gap between the protected SDK entry timestamp and invoking the callback. These tests establish admission ordering. They cannot exclude a later socket send by an already admitted task. The final replay and mutation counts above were checked separately after that review.

#### 217.3. P3 and the next decision

[Hypothesis] The [P3 design](od7-local-217/P3.md) bounds overlap to two independent owner GETs on distinct local partitions within one authenticated HC/2 stream. It keeps per-call ReadIndex, application and ownership checks, admission fences and ordered emission. Ordered emission can still delay a completed second reply. A test with two streams does not establish safety in one stream. No product implementation or speedup is claimed. Apply §216 screening priorities only to a complete, stable P1. Persistent C1 excess takes priority. Check eligible per-owner overlap and pre-SDK lag before requesting a P3 intervention. Neither the old cap4 effect nor an idle RTT establishes a budget verdict.

[Next] [§218](od7-h3-fixture-and-h2-process-plan.md#od7-217-next) should connect controller lifecycle and evidence to the native adapter offline, including an explicit barrier at the SDK handoff. Preserve the §215 empty check. Its short marker wait, 120 s registration path, single preflight and forced teardown cannot authorize a loaded run. Actual journal, clock, CPU placement, ladder, idle R9, loaded stop and custody evidence and separate permission remain outstanding. Preserve ADR-0024, MAX_READ_WAIT = 500 ms, 750 ms readiness and the existing latency budget. No stand, qualification, product change, commit or push.

<a id="od7-218"></a>
### 218. Controller replay and the SDK handoff boundary

**Accepted for offline preparation only, 22 December 2026.** [Replay](od7-local-218/README.md) · [Verification](od7-local-218/verification.json) · [Plan](od7-h3-fixture-and-h2-process-plan.md#od7-218-results) · [Status](od7-pipeline-status.md#od7-status-218) · [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-218). No cluster was started. There were zero live GETs, zero live R9 exchanges and zero live P1 windows. Q4 stopped the controlled prefix. P1, I5, R10 and OD-7 remain open.

#### 218.1. What the stop actually prevents

[Code] The [native issuer](../../../../crates/hydracache-server/tests/support/od7_phase217.rs) checks the first stop and deadline again at the synchronous callback. The handoff and stop are serialized. The callback must return its future promptly without re-entering the stop path. The guard does not span the await. A separate entry record distinguishes an SDK marker from a callback that was actually invoked. The tests put a controlled pause in that gap and also hold an already entered callback pending.

| Virtual stop position | Admitted | Callback entries | Settled | Unresolved |
|---|---:|---:|---:|---:|
| Before permit | 0 | 0 | 0 | 0 |
| After SDK marker, resumed in time | 1 | 0 | 1 cancelled | 0 |
| After SDK marker, drain expired | 1 | 0 | 0 | 1 |
| Callback entered, resumed in time | 1 | 1 | 1 replied | 0 |
| Callback entered, drain expired | 1 | 1 | 0 | 1 |

[Model] Each case retained the first stop. No second ID was admitted. Cancellation before callback is a settled local outcome without a GET reply. The [independent check](../../../../scripts/imap/od7-h4-prime/local218/independent218.py) requires the accompanying callback evidence to identify that case. No stopped case earns a rank. The unchanged §217 default export matched the archived bytes. This establishes ordering at the synchronous callback in memory. It does not establish when the SDK future was polled or when bytes were sent, or whether cancellation retracted an already submitted request.

#### 218.2. Historical control and managed inputs

[Archive] The separate [§215 verifier](../../../../scripts/imap/od7-h4-prime/local215/independent215.py) checked all 29 pinned files, 11 S2 markers, two R11 snapshots and three clean E generations. That empty group remains a connection-only control. Its 120 s registration failed the initial capacity check with zero work issued. No archival timestamp or registration was extended in place.

[Model] The [controller](../../../../scripts/imap/od7-h4-prime/local218/controller218.py) and [fixture](../../../../scripts/imap/od7-h4-prime/local218/fixture218.py) used controlled copies with an explicit virtual clock, registration, connection transcript, populated snapshots and version vector. The clock and registration bound the remaining work, including both read ladders. The fixed allowance is 49 × 32 = 1,568 s. A model reservation of 80 s for ladders and 100 s overhead made the initial bound strictly greater than 1,748 s. The modeled 12 GiB minimum and the 64 MiB free reserve per volume are checks on inputs. They do not establish physical capacity. The 750 ms proximity check on boundary snapshots is a fixture choice, separate from the unchanged readiness period.

[Code and model] The [clean adapter](../../../../crates/hydracache-server/tests/support/imap_od7_p1.rs) used the archived primary slots (91/90/90), test member identities and generations 75001–75003. Two native CellPlans, one per size, used seed 75007. Each managed preload receipt covered all 271 partitions. The versions were pinned separately. A preload receipt alone cannot establish those versions. Independent reconstruction of the keys and partition order put IDs 270 and 541 on partition 51, slot 1, and IDs 271 and 542 on partition 113, slot 2. The callback also checked the exact key for each ID, including later cycles where a different key might have had the same owner.

| Step | Evidence on controlled inputs |
|---|---|
| Two read ladders | 128 B then 4 KiB. Each selected the scripted plateau of 1,000/s. The additional util_50 check used 500/s. |
| One idle R9 series | Six preflight, twelve warm-up and 10,002 scored exchanges. All three member finishes were present at each stage. The scripted idle median was 200 µs. A missing finish or median below 180 µs stopped the controller. |
| Registration and prefix | Six keys, four adjacent pairs per key, reversed traversal between pairs, inclusive ±5% control. Only the first virtual 128 B C1 pair advanced the controller. It accounted for 32,000 IDs with zero outstanding. The other 46 positions remain unobserved. |
| Separate R8 check | 16,000 IDs at 4 KiB passed the same plan and timing checks without advancing the order. The three native windows each had 15,000 scored starts and one scored reply in drain. No four-pair result follows. |
| Q4 | All three simulated exit codes were zero. There was no independent loaded departure witness. The controller retained the prefix and returned `q4_departure_unproved`. Neither completing callbacks nor asserting a graceful exit can prove transfer and recovery. |

#### 218.3. Review, custody and next step

[Verified locally] Review identified a serialization-order mismatch between a Rust struct and its embedded JSON object, an unchecked callback entry list, admission of a callback exactly at cutoff, and insufficient key checking for same-owner substitutions. The final check uses the two original serialized plans and their digests, verifies entry coverage and cutoff, and checks the key against the original cycle. Negative controls also covered substituted registration, missing preload confirmation, changed owner, late clocks, insufficient time and space, lost R9 finish and retry after refusal. Static re-review accepted this limited scope.

The initial Rust build failed on hexadecimal formatting. The corrected build reused the existing digest helper. The filtered Rust run passed 10/10 with all three exports present. The final Python run passed 33/33 without skips on each of Windows and Linux under WSL. An initial WSL access failure was retained separately.. The §217 regression suite passed 33/33 on Windows. The early runs without the required native input were retained and excluded from acceptance. Two controller recounts matched byte for byte. The local bundle preserves the original and managed inputs, interrupted outcomes, earlier errors, test records and source hashes. No measurements, budget margins or publication permissions were inferred.

[Next] [§219](od7-h3-fixture-and-h2-process-plan.md#od7-218-next) should resolve what constitutes a safe loaded stop before requesting any data-bearing run. Distinguish departure of one member with a surviving quorum from stopping the entire group. The edited files are diagnostic tests, offline tools and documentation. ADR-0024, MAX_READ_WAIT = 500 ms, 750 ms readiness, four adjacent pairs within ±5% and the latency budget are unchanged. No external run, qualification, product edits, commit or push.

<a id="od7-219"></a>
### 219. Safe cluster shutdown and recovery of acknowledged data

**Decision: keep Q4 stopped.** [Analysis and evidence](od7-local-219/README.md) · [Verification](od7-local-219/verification.json) · [Plan](od7-h3-fixture-and-h2-process-plan.md#od7-219-results) · [Status](od7-pipeline-status.md#od7-status-219) · [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-219). On 22 December 2026 the team reviewed the current working tree and retained records only. No project build, test, cluster, live request or external run was started. No performance or admission decision follows.

#### 219.1. Three different obligations

| Obligation | Evidence | Limit |
|---|---|---|
| Finish client work | [§215 and §218](od7-local-219/ARCHIVES.md) show real closure of three empty connections and, separately, 32,000 settled virtual IDs with zero outstanding. | Neither demonstrates transfer of data. Even three modeled zero exit codes leave the [controller](../../../../scripts/imap/od7-h4-prime/local218/controller218.py#L406) stopped. |
| Remove one member | [Code and test inventory](od7-local-219/DEPARTURE.md) covers admission fences, evacuation, backup acknowledgements, HC/2 resources, membership leave and the voter check. | Three to two is conditional. Two to one fails the service floor before membership leave. Verify the resulting membership and both copies on the survivors independently. |
| Stop the group and recover | [§151 recount](od7-local-219/h2-recount.json) shows successful same-volume recovery of three ordinary processes after forced termination. | This was crash recovery. The reviewed S2 lifecycle has no demonstrated coordinated full stop or loaded reopen. No saved S2 database images were found in the selected result archives. |

[Archive] The [archive audit](od7-local-219/archives.json) checked nine ZIP digests and 122 selected entries from §§211, 215 and 218. In §211 run-01/U the two maps were empty. Each member logged zero in flight, one reachable member including itself, epoch 3 and no wave at the observed cut. Ownership failed after 5,002/5,001/5,001 ms. All exited with code 1. The logged reachability left zero remote candidates against a required two. The observation does not cover the entire timeout. The final launcher used forced disposal of empty fixtures. The §215 connection-only group used the registered listener without the active R9 worker. None of these runs proves a loaded shutdown.

[Code] [Operational probes](../../../../crates/hydracache-server/src/imap_value_rebalance.rs#L167) exclude a draining target even when compatibility probes can succeed. Simultaneous drain is therefore a plausible explanation for the observation. Transport failure, view changes and timing remain possible. The [evacuation check](../../../../crates/hydracache-server/src/imap_value_plane.rs#L1177) requires at least two other eligible members, clear ownership and [settled backup acknowledgements](../../../../crates/hydracache-server/src/imap_ops.rs#L342). More time cannot supply a missing third participant after a successful departure. A [separate voter condition](../../../../crates/hydracache-server/src/grid_host.rs#L4057) can accept a reachable remote majority after membership removal even before local voter removal is observed. It does not waive evacuation.

[Code] A failed [administrative drain](../../../../crates/hydracache-server/src/admin_http.rs#L452) can return 504 with the member still draining. Without another shutdown trigger, management and the grid remain available for inspection. Previous stages may already have changed ownership or membership. In contrast, the [signal path](../../../../crates/hydracache-server/src/main.rs#L218) requests listener shutdown first. If it reaches [runtime shutdown](../../../../crates/hydracache-server/src/bootstrap.rs#L849), a timeout can leave the runtime stopped and the process exiting with an error. Service counters and a flushed flag do not establish durable journal completion. [Hypothesis] If an earlier listener has joined before a later timeout, the abort loop may poll an already completed handle again. The impact on reaching runtime shutdown was not observed in the archived runs.

#### 219.2. What survived a restart

[Archive] Both §151 files contain 66 events. In each, three new processes returned with the same voter set. The two replica checkpoints per series retained the same version-2 prefix, image digest and outcome count through restart and replay. GET confirmations at lines 37, 39 and 42 preceded the first replay at line 43. The original source digest agrees with the [catch-up and forced stop](../../../../crates/hydracache-server/tests/support/imap_od7_lane_plain.rs#L604) and [same-volume reopen](../../../../crates/hydracache-server/tests/support/imap_od7_lane_plain.rs#L764). All 35 manifest entries for §§151–152 matched. §152 totals were read from the retained audits without rerunning the scenarios.

| Recorded field | [Developer](od7-local-151/developer/plain-events.jsonl) | [Independent](od7-local-151/independent/plain-events.jsonl) |
|---|---|---|
| Raft term, topology epoch, observed replica generations | 1 → 2, 3 → 6, 1 → 2 | 1 → 2, 3 → 6, 1 → 2 |
| Certified prefix epoch after restart | 3 | 3 |
| Commit and apply on all three voters at the two stopped cuts | 11 → 18 | 11 → 17 |
| Retained value commands across the cuts | Same four at indices 8–11 | Same four at indices 8–11 |

[Code] The [recovery analysis](od7-local-219/RECOVERY.md) identifies three distinct blockers. First, the [empty launcher](../../../../scripts/imap/od7-h4-prime/local211/uap211.py#L242) puts identity, Raft and value state under temporary storage and [reaps live children](../../../../scripts/imap/od7-h4-prime/local211/uap211.py#L211). Its recorded receipts do not provide reopenable volumes. Second, [reopening Raft](../../../../crates/hydracache-server/src/grid_host.rs#L505) advances retained member generations. Active A/P [registration](../../../../scripts/imap/od7-h4-prime/local211/uap211.py#L58) fixes generation 1 and the [R9 listener](../../../../crates/hydracache-server/src/od7_rtt.rs#L281) checks equality. Third, [empty-start checks](../../../../scripts/imap/od7-h4-prime/local211/evidence211.py#L46) require term 1, generation 1 and empty partitions at version zero. Preserve them for fresh launches. Recovery requires separate evidence of the actual new incarnation and retained values. Also, the [W10i returning member](../../../../crates/hydracache-server/tests/hc2_daemon_process.rs#L2546) uses join while the [S2 gate](../../../../crates/hydracache-server/src/grid_host.rs#L247) requires three bootstrap voters.

#### 219.3. Owner decision and minimum proof

[Proposal] For a disposable P1 group, prefer designing a coordinated 3 → 0 → 3 stop and reopen of a fixed membership. Keep quorum through the last required durable acknowledgement. An operator-managed running group or a separate 3 → 2 → 3 maintenance check would answer different questions and leave full shutdown open. The [minimum protocol and refusal cases](od7-local-219/PROTOCOL.md) specify two successive unconditional writes to one key, durable witnesses on distinct members, exact ACK, Raft command and application, per-ID reconciliation, data custody and independent verification before any replay. A [point GET](../../../../crates/hydracache-client-hc2/proto/hc2_contract.proto#L129) reports presence, bytes and expiry. Check the version and prefix separately on both images around a fresh ADR-0024 read. Equal bytes at a different version fail the check.

Independent review accepted the offline scope after clarifying the point GET, timeout and join limitations. [§220](od7-h3-fixture-and-h2-process-plan.md#od7-219-next) is proposed for a design decision only. No full-stop contract has been approved. Do not start a data-bearing group without an authorized terminal path and custody on failure. P1, I5, R10 and OD-7 remain open. No changes to product code, ADR-0024, MAX_READ_WAIT = 500 ms, readiness at 750 ms, the four adjacent ±5% pairs, the free-space reserve or latency budget. No commit or push.

<a id="od7-220"></a>
### 220. Coordinated shutdown and recovery of a fixed three-voter group

**Decision and scope.** The owner selected 3 → 0 → 3 for design. Zero counts running processes. All three voting identities must survive. The [design](od7-local-220/README.md) passed independent review after adding a barrier against elections during shutdown. The proposed commands, storage protections and process supervision are absent from this implementation. Q4 stays `stopped` with `q4_departure_unproved`. No permission to start a data-bearing group follows from this decision.

#### 220.1. Historical evidence

The [independent recount](od7-local-220/archive-review.json) pins 21 inputs. Both 66-event histories in §151 retained four value commands at indices 8–11. The committed and applied indices moved from 11 to 18 and from 11 to 17 respectively. We compared the two copies at rows 10/35/49 and 25/40/60 in each history. Logical images, certified epoch 3 and version 2 survived a forced stop. GET confirmations at 37, 39 and 42 preceded the first replay at 43. This covers crash recovery of the earlier fixture. It cannot certify orderly shutdown of S2.

The §218 handoff and recount matched their archived bytes and recorded hashes. Five handoff cases distinguish admission, callback entry and unresolved work. Two virtual windows accounted for 32,000 of 32,000 callbacks with zero outstanding and synthetic exits 0/0/0. The independent shutdown witness was still missing. The separate historical empty control had insufficient registration. The [six operating criteria](od7-local-220/ACCEPTANCE.md) remain unexecuted.

#### 220.2. Proposed stop boundary

A custodian independent of the load controller must own the processes and three protected roots before the first write. Keep an exclusive writer, persistent restart restrictions and a separate durable record of each transition. Refuse automatic reinitialization and cleanup. Loss of control closes admission and preserves custody. Timeout alone grants no permission to exit.

[Current drain](../../../../crates/hydracache-server/src/imap_ops.rs#L229) closes ingress and owner permits together. [Replica apply](../../../../crates/hydracache-server/src/imap_value_plane.rs#L502) needs an owner permit too. Close external admission on all three first. Finish already admitted continuations and reconcile every ID before closing internal lanes. Require both durable writes, the [exact backup ACK](../../../../crates/hydracache-server/src/imap_value_plane.rs#L1476), proposal, commit, apply, certificate and client outcome. A [certified matching pending image](../../../../crates/hydracache-server/src/imap_value_journal.rs#L215) can be valid. An unresolved mutation blocks acceptance.

| Proposed transition | Required proof |
|---|---|
| Common cut C and three preparations S_i | Fixed membership and assignments, identical applied predecessor K with no outstanding suffix, full partition and outcome manifest, both images and no remaining writers. Fence local, forwarded, automatic and configuration proposals. |
| Decision D | Conditional Raft `Seal` bound to this cycle, predecessor, cut and three preparations. Verify its actual term and index K + 1 and deterministic application. Forwarding or a duplicate result cannot establish D. |
| Three installations I_i | Each member confirms the same D after [durable application](../../../../crates/hydracache-cluster-raft/src/lib.rs#L2707) and [storage sync](../../../../crates/hydracache-cluster-raft/src/log_store.rs#L1450). A majority alone cannot authorize an exit. |
| Three frozen journals F_i | Only after all installations, park ticks, campaigns and state-changing traffic under the Raft lock. Require the same unchanged term, last entry D and equal durable applied, commit and last indices. Reject partial freeze or a later suffix. |
| Release X and three terminal records T_i | Persist the full proof before releasing any process. Local close has no remaining quorum dependency or membership removal. Bind each internal finalization to independently observed process exit and storage release. |

[Review finding](od7-local-220/STOP.md). If slot 2 exits first while two voters can still elect a leader, a new empty entry can leave the designated [restart candidate](../../../../crates/hydracache-server/src/grid_host.rs#L425) behind. F_i addresses that risk. A future check should delay delivery of X to the remaining pair beyond an election interval. After X, retransmit only the same verified release. Missing evidence, a crash or a failed task still prevents a clean result. A partially frozen group can remain unavailable under supervision.

#### 220.3. Reopen, verification and next decision

The [recovery design](od7-local-220/RECOVERY.md) requires all T_i, exclusive access to the three original roots and verification before any create-on-open path. Preserve the fresh S2/R11 checks. Bind a new startup roster and R9 registration to the observed identities and new generations. In isolation, allow election and recovery of the sealed state. Require a conditional `Reopen` applied by all three before the three expected member updates. Keep the voting identities, constrain the map and allow one independent [ADR-0024](../../../adr/0024-imap-quorum-backed-read-barrier.md#L20) GET before any replay. Verify both logical images and the certificate around the read. The [public response](../../../../crates/hydracache-client-hc2/proto/hc2_contract.proto#L129) does not report the version. Run the entire stop protocol again with a fresh cycle and transfer custody of the closed roots. A single-key control cannot authorize full P1 coverage.

The [metadata type](../../../../crates/hydracache/src/cluster/control_plane.rs#L71), [codec](../../../../crates/hydracache-cluster-raft/src/lib.rs#L2995), snapshots and replay need a compatibility decision before implementation. [Proposed §221](od7-h3-fixture-and-h2-process-plan.md#od7-220-next) isolates task finalization and a compatibility proposal. The [current timeout path](../../../../crates/hydracache-server/src/main.rs#L224) can poll a completed handle again. A panic remains hypothetical. Require explicit task results, one bounded finalizer invocation and a negative result on partial failure. Product edits and unit checks require a separate decision.

No builds, workloads, live requests, service launches, external runs or qualification. P1, I5, R10 and OD-7 remain open. No changes to the latency budget, ADR-0024, MAX_READ_WAIT = 500 ms, 750 ms readiness interval, four adjacent A/A pairs within ±5% or 64 MiB free-space reserve per volume. No commit or push.

<a id="od7-221"></a>
### 221. Daemon task shutdown, regression controls and Seal/Reopen compatibility proposal

**Accepted scope.** Fixed daemon task supervision and ran focused unit checks. No cluster, external host, live GET, R9 exchange, load, qualification or format change. The [compatibility proposal](od7-local-221/COMPAT.md) is pending owner review. Neither Seal nor Reopen exists in the running product. Q4 retains `q4_departure_unproved`.

#### 221.1. Reproduction and change

The [historical control](od7-local-221/README.md) extracted lines 225–240 of main.rs from the saved working tree. With Tokio 1.53.3 and a paused 10 ms clock, both orders with a completed handle first panicked on a second poll before the finalizer counter advanced. Both orders with the pending task first recorded a timeout and one call. The fixed control used the same roles, deadline and runtime on Windows with a byte-identical copy of the new supervisor. All four combinations recorded one finalizer call and an unsuccessful shutdown. The observed 9 ms follows from the task allowance. These tests do not attribute any historical process exit to this bug.

[DaemonTasks](../../../../crates/hydracache-server/src/daemon_shutdown.rs#L51) consumes each JoinSet result once, preserving failures before and after the [stop selection](../../../../crates/hydracache-server/src/main.rs#L202). The initial wait ends at 90% of the configured shutdown budget. On timeout, abort outstanding tasks and collect remaining outcomes until 95%. Unconfirmed tasks, cancellation, panic, missing results or any timeout preclude a positive result. The finalizer runs once with the original deadline. Unsafe inputs stop it before ordinary membership departure. A returned task error still fails the overall result. The [budgeted runtime path](../../../../crates/hydracache-server/src/bootstrap.rs#L879) checks remaining time between steps. A synchronous overrun is detected on return. This does not impose a hard deadline on process exit or runtime destruction.

Independent review found three additional cases. A cancelled administrative request can leave [blocking drain work](../../../../crates/hydracache-server/src/admin_http.rs#L476) active. The new path refuses a second drain. An R9 worker can observe its own marker while draining pending probes. [The classifier](../../../../crates/hydracache-server/src/od7_worker189.rs#L390) preserves the local failure. A modeled Redis drain can zero its active count before actual connection guards drop. The new path checks outstanding guards separately. The reviewer accepted the revised code and proposal.

#### 221.2. Final evidence

[Final commands, hashes and counts](od7-local-221/verification.json) bind five changed or added Rust files to the working tree. The original source includes changes from earlier sections. The two Windows controls used synthetic tasks. The Linux tests used offline locked Rust 1.94.0 in WSL. The [budget tests](../../../../crates/hydracache-server/src/bootstrap.rs#L1571) constructed a local runtime without starting services. The [supervisor tests](../../../../crates/hydracache-server/src/daemon_shutdown_tests.rs#L13) include an intentional child panic to check error collection.

| Configuration | Binary unit tests | Selected library budget tests |
|---|---:|---:|
| Default | 6/6 | 7/7 |
| od7-r9 | 12/12 and 12/12 on repeat | 7/7 |
| All features | 12/12 | 7/7 |

The configurations overlap. No selected test was ignored. The remaining library and integration suites were excluded. Binary Clippy passed with warnings denied in default and all-feature builds. Formatting and reverse patch applicability checks passed. Early tooling failures and intermediate results are retained separately. This establishes unit behavior only. Neither socket teardown of a real group nor storage release was observed.

#### 221.3. Compatibility and next decision

The [proposal](od7-local-221/COMPAT.md) separates a proposed v2 command envelope and metadata snapshot payload from the existing Sled envelope, R9 and public client contracts. Use dedicated roots under independent supervision, reject mixed writers and unauthorized rollback before writable open, and preserve the original term, index and decision through compaction. The proposed 16 KiB command ceiling needs a worst-case size check. Keep old vectors and require separate versioned examples before accepting new bytes. The [current register](../../../COMPAT.md#L23) is unchanged.

[Proposed §222](od7-h3-fixture-and-h2-process-plan.md#od7-221-next) requires a decision on compatibility and implementation scope. No authority for a data-bearing launch follows. P1, I5, R10 and OD-7 remain open. No changes to ADR-0024, MAX_READ_WAIT = 500 ms, 750 ms readiness, the latency budget, four adjacent A/A pairs within ±5% or the 64 MiB free-space reserve per volume. No commit or push.

<a id="od7-222"></a>
### 222. Isolated Seal and Reopen codecs, checked replay and rollback refusal

**Decision.** The owner approved the [§221 compatibility proposal](od7-local-221/COMPAT.md). Accept the [offline module results](od7-local-222/README.md) and [register the formats](../../../COMPAT.md). No live writer, managed group activation or data-bearing start is enabled. Q4 remains stopped with `q4_departure_unproved`.

#### 222.1. Encoding and replay

The private [command codec](../../../../crates/hydracache-cluster-raft/src/managed_codec.rs) separates HCCMD002 from legacy and v1 envelopes. The public Rust command enum stays unchanged. Seven existing binary vectors match both the pre-edit archive and HEAD. The new [reference set](od7-local-222/FORMAT.md) covers two commands, an unsupported version, a partial HCMETA02 snapshot and three protobuf tail entries. Independent reconstruction matched all seven files. The Raft crate now directly uses the already locked workspace SHA-256 dependency.

[Staged replay](../../../../crates/hydracache-cluster-raft/src/managed_codec/snapshot.rs) checks real entry positions and the contiguous applied prefix. In the fixture, Seal at term/index 4/10 follows 3/9. An election no-op at 5/11 precedes Reopen at 5/12. The snapshot at 5/13 records the first replacement. Entries 14 and 15 finish the restricted roster. A second Seal at 5/16 yields identical bytes after staged recovery and uninterrupted replay. A Reopen beyond durable applied confers no rights even if committed. Identical retries retain the original result position. Conflicting IDs stop staging.

#### 222.2. Review findings and controls

1. A self-consistent alternative history at the same term and index could replace Seal with a no-op. Restore now requires an independent pin for the complete image and another for the state after the applied suffix. Both substitutions fail with the original pins.
2. Missing cut evidence could consume a permission and advance applied. The corrected decoder stops before mutation and a complete retry succeeds. A proven mismatch still produces a deterministic denial.
3. The separate [read attachment](../../../../crates/hydracache-server/src/grid_host.rs) bypassed the initial marker check. The common networked entry point now checks before runtime or identity creation. The in-process path and [offline B74 checker](../../../../crates/hydracache-server/src/b74_rollback.rs) also refuse the reserved marker.
4. A changed entry type could hide managed bytes. [Ordinary admission and rollback](../../../../crates/hydracache-cluster-raft/src/lib.rs) check the prefix before filtering configuration entries. Tests cover both ConfChange variants, uncommitted entries, a compacted snapshot and opaque ReadIndex contexts.

The reviewer accepted the corrected candidate. The independent tester checked the 17 candidate hashes, the registry, vector bytes and final logs. The early missing module, ambiguous slice type and two incompatible Rust edition builds remain in the local record.

#### 222.3. Measurements without traffic

| Fixture | Data bytes | Raft Message bytes | HTTP JSON body bytes |
|---|---:|---:|---:|
| Seal | 564 | 642 | 935 |
| Reopen | 644 | 722 | 1,043 |
| Snapshot after one replacement | 1,972 | 2,009 | 2,759 |

The 16,384-byte command ceiling includes the header. Padding to the ceiling fails canonical length. One byte over fails the size guard. The example snapshot alone encodes to 1,989 protobuf bytes or 2,027 bytes in a message with maximal routing integers. Inner payloads grow to 2,132 bytes after all replacements and 2,733 after the second Seal. A separate padded framing control measured 57 bytes of overhead near 1 MiB and distinguished the exact limit from one byte over. This does not establish a safe production capacity or actual delivery.

[Final receipts](od7-local-222/verification.json) record 21/21 with Sled, 20/20 without default features and 21/21 with all features. These suites overlap. The original vector tests passed 3/3, historical B74 tests 2/2 and root refusal tests 2/2. Module formatting and two Raft library Clippy checks with warnings denied passed. All builds used offline locked Rust 1.94.0. No cluster, workload, external run or qualification.

#### 222.4. Remaining boundary

Fixture evidence is synthetic. A marker cannot protect a volume against an older executable or its own removal. [Next §223](od7-h3-fixture-and-h2-process-plan.md#od7-222-next) must define custody, trustworthy pins and receipt provenance, refuse incompatible launches before writing, and require three durable Reopen installations before the roster can change. Preserve the [§220 acceptance criteria](od7-local-220/ACCEPTANCE.md). No claim of process recovery, old-binary exclusion or OS isolation. P1, I5, R10 and OD-7 remain open. No change to ADR-0024, MAX_READ_WAIT = 500 ms, 750 ms readiness, the latency budget, four adjacent A/A pairs within ±5% or the 64 MiB free-space reserve per volume. No commit or push.

<a id="od7-223"></a>
### 223. Offline custody, signed observations and three-root admission

**Decision.** Accept the Linux module checks for [supervision profile 1](od7-local-223/FORMAT.md). The [compatibility register](../../../COMPAT.md) now describes the external journal and manifest commitment. No managed group, data-bearing root or live issuer was started. Q4 stays stopped with `q4_departure_unproved`.

#### 223.1. Independent inputs and journal

The [verifier](../../../../crates/hydracache-cluster-raft/src/managed_codec/supervision.rs) checks the externally approved manifest digest, custodian key, session, current journal head and current per-source recovery commitments. Three distinct member keys and the custodian key authorize different statements. Each signed receipt binds the previous head and manifest. The verifier checks the approved command bytes against the signed inventory before supplying claims to replay. Test keys were generated for the fixture. The retained export contains public inputs and signed receipts only.

The [journal](../../../../crates/hydracache-cluster-raft/src/managed_codec/supervision/journal.rs) requires an existing private file. A successful append includes a file sync and a byte-for-byte reread. Uncertain sync poisons the handle. Reopening with a mismatched external head refuses even an otherwise valid suffix. The verifier never repairs a torn tail or advances the external checkpoint itself. The test custodian acknowledges the returned head before opening the next session.

#### 223.2. Admission and state transitions

The [root lease](../../../../crates/hydracache-cluster-raft/src/managed_codec/supervision/roots.rs) holds three distinct directory locks and checks identity, ownership, permissions, marker bytes, the absence of other entries and available space on each descriptor. A missing marker, replacement inode, nested root, alias, competing lock or insufficient space stops admission. A boundary control supplied one byte less than the 64 MiB reserve plus 1 MiB staging allowance on the third root. Candidate image checks read fixture files without executing them. The ordinary startup contract remains unchanged.

The [end-to-end controls](../../../../crates/hydracache-cluster-raft/src/managed_codec/supervision/tests.rs) covered 18 signed events through S × 3, D, I × 3, F × 3, X, T × 3, Reopen and three durable applications. Each three-slot stage refused an early transition and a repeated slot. A second X conferred no new right. Twenty-two deliberately rejected append attempts left journal bytes unchanged. The local Reopen decision can be recovered before the third application. At 2/3 both a snapshot containing the first replacement and a tail adding it fail. At 3/3 both yield the same canonical bytes.

#### 223.3. Review and independent evidence

Review required persistent marker and journal identities across sessions, distinct marker commitments, a current pin per source even at an unchanged head, and a lower bound from the source's own installation. The [replay check](../../../../crates/hydracache-cluster-raft/src/managed_codec/snapshot.rs) also rejects a suffix extending the frozen Seal term. Given Reopen at term/index 5/12, a lagging applied prefix at 5/11 with commit 12 passed while 6/11 failed. Both carried valid signatures and external pins. The corrected offline scope passed re-review.

| Final check | Result |
|---|---|
| Rust 1.94.0, locked and offline | 47/47 with Sled, 46/46 without default features, 47/47 with all features. Suites overlap. |
| New coverage | 11 journal, 10 root and 5 integrated controls. |
| Compatibility and lint | 3/3 existing golden checks, 2/2 B74, 14 unchanged binary vectors. Focused formatting and two library Clippy configurations passed with warnings denied. |
| Independent Node.js reader | All 18 signatures and eight stages matched. Modified signature with rebuilt chain, torn record, missing record and incorrect external head were rejected. |

[Receipts](od7-local-223/verification.json) · [Independent results](od7-local-223/independent.json) · [Local archives and reproduction](od7-local-223/README.md). An initial Cargo command with two positional filters stopped before testing. Its log is retained. The corrected common filter ran all module cases.

#### 223.4. Limits and next step

The signed observations were scripted. They establish verifier behaviour without proving actual sync on a member, process exit or power-loss recovery. Three temporary marker-only directories shared one filesystem. Advisory locks require cooperation. Mandatory exclusion of an older writer, durable external custody, nonempty volume recovery and the live proposal and compaction boundaries remain open. [Next §224](od7-h3-fixture-and-h2-process-plan.md#od7-223-next) prepares that admission boundary under the [§220 criteria](od7-local-220/ACCEPTANCE.md). No cluster, workload, external run or qualification. P1, I5, R10 and OD-7 remain open. ADR-0024, MAX_READ_WAIT = 500 ms, 750 ms readiness, the latency budget, four adjacent A/A pairs within ±5% and the 64 MiB reserve per volume remain unchanged. No commit or push.

<a id="od7-224"></a>
### 224. Closed inspection of three populated roots and Raft mutation barriers

**22 December 2026. Accepted for offline module scope only.** [Plan](od7-h3-fixture-and-h2-process-plan.md#od7-223-next) · [Results and reproduction](od7-local-224/README.md) · [Mutation paths](od7-local-224/PATHS.md) · [Custody profile](od7-local-224/FORMAT.md). The Q4 outcome remains `q4_departure_unproved`.

#### 224.1. Entry boundary and volume evidence

Ordinary startup can create identity, open storage and start admission before readiness. A gate at readiness or S2 would miss those effects. The internal Linux [inspection entry](../../../../crates/hydracache-cluster-raft/src/managed_codec/supervision/closed.rs#L219) constructs no daemon, listener, RawNode, Sled store or value journal. It requires the state after all three terminal receipts T and before Reopen. It consumes three source exports and returns only the sealed position D after a final recheck. No launch, read, exit or write capability is returned.

The separate [recovery lease](../../../../crates/hydracache-cluster-raft/src/managed_codec/supervision/roots.rs#L59) retains the three root locks. The §223 preparation path still requires only the marker. Populated inspection checks exact top-level membership, a pinned marker, node identity including the derived Raft ID, nonempty stores and externally committed hashes over names, file contents, modes and filesystem identities. The [supervision journal](../../../../crates/hydracache-cluster-raft/src/managed_codec/supervision/journal.rs#L38) is opened read-only. Missing, empty, changed, linked or replaced inputs fail closed. Checks used temporary Linux directories on one filesystem, with synthetic store contents. They demonstrate file access and integrity checks. Database validity and the provenance of the separately supplied exports remain open.

#### 224.2. Authority and delayed delivery

The [COMPAT entry](../../../COMPAT.md#L31) records the external HCCHK001 checkpoint. It binds a revision, manifest, acknowledged journal head, cycle, generations, inventories, source pins and space estimates. An independently supplied current tuple pins the signer and the signed file. The first review identified that reopening an intact older file alone misses an authority replacement. The revised implementation consults the external register again before publishing D. Both retaining the old file through rotation and losing access to the register now stop publication. The register is a test double. External anti-rollback custody and exclusion of non-cooperating writers are operational prerequisites. Ambiguous sync requires quarantine and reconciliation against independently retained evidence.

In a signed event schedule, slot 2 was designated leader and terminated first. Delayed observation of X by another slot recognized the exact prior receipt without advancing the journal. Duplicate append and early Reopen failed. The next registration used the preceding Reopen commitment and new generations. The old X failed at the matching stage of the new cycle, a freshly signed X succeeded. The schedule exercises receipt semantics without observing an election or a process exit.

#### 224.3. Mutation paths and capacity

The [Raft barrier](../../../../crates/hydracache-cluster-raft/src/closed_gate.rs) was exercised independently on inert in-memory state with automatic campaigning disabled. The tests cover local and forwarded proposals, joins and leave, voter changes including both ConfChange encodings, inbound steps before transport reservation, tick, campaign, leadership transfer, pending Ready, snapshot installation and feedback, compaction, metadata persistence and existing ReadIndex authority. The pending work and retained state stayed unchanged. Ordinary constructors still select ordinary access. No running group was switched into closed mode. Automatic admission, HC/2, replication, repair, background moves and expiry are excluded by construction in the inspection path. Their server-side boundaries were traced in source only. Raft refusal alone cannot fence value writes before proposal.

Each distinct device must retain 64 MiB free after the sum of simultaneous staging allowances. Three 1 MiB allowances on one device require 67 MiB. The checks use the smallest available reading on a shared device and reject arithmetic overflow. Actual deployment allowances must be estimated separately.

The [size checks](../../../../crates/hydracache-cluster-raft/src/managed_codec/supervision/capacity_tests.rs) encoded actual Raft protobuf and HTTP JSON bodies. Seal and Reopen append examples were 588/844 and 668/952 bytes. Forwarded Reopen was 656/936, a three-entry catch-up batch 1,248/1,724 and the two snapshot examples 2,160/2,940 and 3,479/4,700. Each of eight examples passed at equality and failed with either limit reduced by one byte. These sizes depend on the fixture routing and fields. The inspection separately sized a reconstructed sealed snapshot for each of six directed routes. A failure at the final route blocked the entire result. No messages were sent.

#### 224.4. Verification and remaining gap

| Local check | Result |
|---|---|
| Managed codec and supervision, Sled / no default features / all features | 68/68, 67/67, 68/68. The Sled suite retained the original 47 tests and added 10 inventory, 6 inspection and 5 capacity tests. |
| Raft gate in each of the same configurations | 5/5 in each. These repeat the same cases across configurations. |
| Rollback and ordinary vectors | 2/2 and 3/3. All 14 reference binary files and Cargo.lock were byte-identical to the local baseline. |
| Library Clippy and formatting | Warnings denied with Sled and all features. Formatting checked for the managed codec and closed gate module trees. |
| [Independent reader](od7-local-224/independent.json) | 16/16, including 11 negative controls. Verified 18 signatures over the checkpoint, 14 journal records and three pins. Repeated decoding produced identical results. |

The [verification record](od7-local-224/verification.json) retains the commands and hashes. The local bundle includes the pre-change snapshot, stage patch, 550 source and reference files, intermediate and final logs, public receipts, reader and documents. The follow-up review accepted the offline scope. One export used the sealed image, two replayed a tail to D. A damaged third tail, suffix after D or torn journal prevented a result. The next [§225](od7-h3-fixture-and-h2-process-plan.md#od7-224-next) must bind exports to actual storage evidence on isolated copies, including the two value witnesses. The [process criteria](od7-local-220/ACCEPTANCE.md) still require separate authorization. No cluster, workload, external run or qualification. P1 with data, I5, R10 and OD-7 remain open. ADR-0024, MAX_READ_WAIT = 500 ms, 750 ms readiness, the latency budget, four adjacent A/A pairs within ±5%, fresh D1 and the 64 MiB reserve per volume remain unchanged. No commit or push.

<a id="od7-225"></a>
### 225. Comparing Raft and IMap exports with isolated copies of three volumes

**22 December 2026. Accepted for offline fixture evidence in sets 02 and 03.** [Original plan](od7-h3-fixture-and-h2-process-plan.md#od7-224-next) · [Results and archives](od7-local-225/README.md) · [Method](od7-local-225/METHOD.md) · [Commands and hashes](od7-local-225/verification.json). Q4 remains `q4_departure_unproved`.

#### 225.1. Source boundary

The [combined module test](../../../../crates/hydracache-cluster-raft/src/managed_codec/supervision/volume_tests.rs#L375) used three new Linux directories on one filesystem. Each contained a real Sled Raft log and an IMap journal. The data were synthetic. Both test executables ran offline. The server unit-test executable ran one exact journal test without starting a daemon. The signed supervision sequence was scripted. No live commit, process exit, replica ACK or public operation was observed.

The fixture committed the exact bytes of the roster, all 271 assignments, two ordered prefix certificates and the external IMap expectation in the four corresponding fields of Seal. Management epoch 8 and membership epoch 3 are distinct under [§222](od7-local-222/FORMAT.md#L19). The last commitment includes fixture-specific paths and pre-open inventory. It is local test evidence. A live logical cut still needs a stable representation independent of the extraction directory.

The [§224 lease](od7-local-224/FORMAT.md) held the originals through inspection. Independent files were created for each copy. Relative paths, types, modes, lengths and SHA-256 matched before engine access, with disjoint device/inode pairs between originals and copies. All 33 original manifest entries including 18 files were identical after the two passes. The inspector rechecked the roots and authority before returning D. The test created no Reopen right.

#### 225.2. Observed Raft and value state

[Raft extraction](../../../../crates/hydracache-cluster-raft/src/managed_codec/supervision/storage_tests.rs) checked the exact persisted Sled keys and values before [normal Raft replay](../../../../crates/hydracache-cluster-raft/src/log_store.rs#L1205) could normalize the state. Opening Sled itself can recover files. The initial raw evidence consists of the unopened trees and independently pinned expectations. The subsequent records describe what was visible through the engine.

| Slot and generation | Snapshot index | Retained entries through D | Partition 49 |
|---|---:|---|---|
| 0, generation 4 | 10 | None | Owner, one row and two retained outcomes |
| 1, generation 5 | 9 | Seal at 10 | Backup, same row and outcomes |
| 2, generation 6 | 9 | Seal at 10 | Scope only, no assigned value replica |

Every source reported term 4, commit 10, applied 10 and last index 10 with the registered ConfState. Replay checked the accepted Seal, both CommitValuePrefix commands, the one effective prefix and assignments reconstructed from membership. A different signed image for the same source, term and index verified cryptographically but failed both the storage comparison and the independent checkpoint binding.

The [IMap reader](../../../../crates/hydracache-server/src/od7_225_imap.rs#L95) verified existing scope, materialized version 1 and the exact pending mutation certified at version 2 before constructing the logical image. Both holders retained the values `before` and `at closed cut`, the certified events and the two request identities and responses. Both logical image digests were `4a65ccaca27f163e5d9f268cf8b7606ab784c74baf18d64af803db735263df6d` across both sets. No retry was issued. Only one partition contained values.

#### 225.3. Physical changes and refusal controls

| Set | Initial and final originals, bytes | Working copy after first pass, bytes | After second pass, bytes |
|---|---:|---:|---:|
| 02 | 14,447 | 3,147,254 | 3,147,254 |
| 03 | 14,447 | 3,147,258 | 3,147,258 |

The table sums file lengths. Allocated blocks were not measured. The first pass changed six db files and added six snapshot files. The second pass produced no further file changes. Both logical exports matched across reads. Only the expected physical inventory for the second opening followed the observed first close. The original signed expectation was preserved.

Pilot 01 underestimated copy growth at 1 MiB per slot. The two full sets used 4 MiB per slot for simultaneous trees in addition to the 64 MiB free reserve. The shared-device check accepted 76 MiB at equality and refused one byte less and the previous 67 MiB threshold on supplied readings. Available space was also observed before the additional copy and after the control. Final inspection rechecks the full threshold while copies exist. The calculation does not establish a universal starting capacity or measure physical exhaustion.

A separate copy first passed with applied 10. The control persisted applied 9, flushed successfully, closed and reopened. Extraction refused the mismatch and another read still returned 9. Both physical states were retained. No power failure or ambiguous sync was injected. Other controls rejected an extra tail, an entry under the wrong key, stale HardState, missing ConfState, checksum damage, a missing backup file, duplicated witness, changed value, foreign pending, wrong scope and inconsistent retry history.

#### 225.4. Independent checks and limits

- Managed codec and supervision passed 75/75 with Sled, 67/67 without default features and 75/75 with all features. The seven new storage tests are included in the 75. The gate passed 5/5, rollback 2/2 and v1 vectors 3/3. IMap passed 3/3 in both builds. The paired test ran separately with the second executable. Library Clippy for Raft and scoped formatting passed.
- [Python 02](od7-local-225/python-02-03.json) and [Python 03](od7-local-225/python-03-03.json) each passed 47/47 checks including seven model groups. [Node 02](od7-local-225/node-02-03.json) and [Node 03](od7-local-225/node-03-03.json) each passed 18/18 checks covering 19 valid signatures including the rejected alternate. The independent readers verified retained files, commitments and observations. They did not reimplement the Sled engine.
- Early compiler diagnostic failures and the unsupported digest writer were retained. Short diagnostics exposed the type error, resolved by block reads. The first Python reader conflated the two epochs and rejected the additional space fields. The corrected reader checks both epochs separately, the full logical output, final decision and space observations. It returns 2 for the incomplete pilot, 1 for the pilot mixed with a later drift record and 0 for each complete set. Follow-up review accepted these controls.

The test compares stores with exports supplied by the fixture that prepared them. [Next §226](od7-h3-fixture-and-h2-process-plan.md#od7-225-next) separates extraction from that fixture and identifies the remaining [process admission criteria](od7-local-220/ACCEPTANCE.md). External custody, exclusion of previous writers and authorization of process tests remain open. No cluster, workload, external run or qualification. P1 with data, I5, R10 and OD-7 remain open. ADR-0024, MAX_READ_WAIT = 500 ms, 750 ms readiness, the latency budget, four adjacent A/A pairs within ±5%, fresh D1 and the 64 MiB reserve per volume remain unchanged. No commit or push.

<a id="od7-226"></a>
### 226. Extracting a sealed cut from isolated volume copies without a prepared Export

**22 December 2026. Accepted for the two archived fixtures only. Process admission remains denied.** [Results and reproduction](od7-local-226/README.md) · [Admission matrix](od7-local-226/ADMISSION.md) · [Measurements, checks and hashes](od7-local-226/verification.json) · [Next step](od7-h3-fixture-and-h2-process-plan.md#od7-226-next)

#### 226.1. Independent inputs and replay

The [offline controller](../../../../scripts/imap/od7-h4-prime/inspect_volumes_226.py) pins the §225 input ZIP before materializing any copy. It consumes source files, the physical manifest, authority records and the external cut witnesses for sets 02 and 03. It checks all 33 archived inventory entries against the checkpoint and the new trees against recorded content and modes. The original archive hash matched after inspection. Neither the old Raft and IMap exports nor the fixture builder feed the extraction. A separate reader uses the exports afterwards to compare both earlier rounds.

The [Raft reader](../../../../crates/hydracache-cluster-raft/src/managed_codec/supervision/extraction.rs) reads the actual Sled keys and checks the snapshot envelope, canonical encodings, configuration, HardState, applied boundary and consecutive log entries. The [archive adapter](../../../../crates/hydracache-cluster-raft/src/managed_codec/supervision/archive_replay.rs) verifies a separately held checkpoint commitment, signed pins and a 14-record history through the three terminal receipts. It supplies evidence only for the externally attested Seal. The independent signature reader passed 18 checks per set. A validly signed alternate pin for the same source and boundary was rejected. These archive checks establish neither external freshness nor exclusive ownership of live volumes.

| Original slot | Replayed input in each set | Boundary | IMap observation |
|---|---|---|---|
| 0 | Snapshot at 10, empty tail | Sealed at term 4, index 10 | Owner of partition 49 |
| 1 | Snapshot at 9 and Seal at 10 | Same D | Backup of partition 49 |
| 2 | Snapshot at 9 and Seal at 10 | Same D | Scope only |

Commit, applied and log end were 10 on all three copies in each set. We compared the three reconstructed rosters, 271 assignments and certificate histories. The resulting holder list and external scope drove the [IMap scan](../../../../crates/hydracache-server/src/od7_226_imap.rs). Exactly one partition was nonempty. Both holders retained one key, visible version 1, certified pending version 2 and two outcomes. The image hashes matched each other and the external witness. Each full journal digest matched its own reference. The scan rejects unsupported repair and capture contexts. The result does not establish that a first GET after Reopen will return version 2.

#### 226.2. Physical effects and refusal controls

The six database files grew and six snapshot files appeared in each disposable tree. Total file lengths increased from 14,447 bytes to 3,147,254 and 3,147,258 bytes respectively. No changes were observed outside the engine being inspected. At peak two trees could coexist during entry refusal tests. The initial bound for these fixtures was 64 MiB plus six 4 MiB allowances. The model accepted equality and rejected a one-byte deficit. Free space was rechecked during staging and across both opens. Live sizing must account for every concurrent tree, actual growth and evidence on each filesystem. File lengths do not measure peak block allocation.

The logical projection of the external reference, excluding source_root and files_before_open, had the same digest in both sets. This comparison does not alter the original Seal commitment to the full fixture file. A real cut needs independently held logical witnesses separate from paths and storage hashes. No new public format was introduced.

The final audit passed 12 refusal controls per set, including physical copies missing a marker or identity, invalid receipts and unexpected writes outside the current engine. The independent reader passed 10/10 checks across both sets and rejected 20 further in-memory changes. The repeat included stronger checks on receipt semantics, vote and newly added files. The corresponding Raft, IMap and assignment outputs matched the first audit byte for byte. The managed codec suite passed 81 tests including six extraction tests. Four IMap and two ordinary entry tests passed separately. The archive entry points ran explicitly. Initial compiler errors were fixed and retained. Formatting and strict library Clippy passed. Extending strict Clippy to tests reported seven Raft and four server findings in unchanged files.

#### 226.3. Why admission remains closed

The [minimum voter](../../../../crates/hydracache-server/src/grid_host.rs#L1872) is in slot 0 for both sets. The [campaign check](../../../../crates/hydracache-server/src/grid_host.rs#L273) requires [slot 2](../../../../crates/hydracache-server/src/od7_s2.rs#L108). This is a static Bootstrap/S2 conflict under the existing numbering. No election was observed. Do not relabel signed volumes. For a fresh disposable group, register a compatible roster and R11 map before the initial start. Verify the recovery path separately on nonempty roots.

The offline inspector refuses incomplete roots before opening storage. The [ordinary guard](../../../../crates/hydracache-server/src/b74_rollback.rs#L37) permits a missing marker and the [daemon](../../../../crates/hydracache-server/src/main.rs#L60) binds sockets before the member check. A managed recovery assignment must select the closed path before any bind, identity creation or ordinary store initialization. The archives lack a complete manifest preimage, current external authority and isolation attestation. Require a named custodian, exclusion of former writers and a second controller, a fresh external checkpoint check through handover, and a stop on uncertain sync with both candidate states preserved.

The smallest future live trial remains subject to separate approval and [§220](od7-local-220/ACCEPTANCE.md). Trace two distinct 128-byte PUTs to one key, both durable witnesses, a complete stop with zero remaining processes, closed recovery on the same roots, applied Reopen, renewed S2/R9/R11, an attempt-one GET with its own ReadIndex, both images before and after the read and a second complete stop. Q4 remains q4_departure_unproved. P1 with data, I5, R10 and OD-7 remain open. No cluster, workload, external run or qualification. ADR-0024, MAX_READ_WAIT = 500 ms, 750 ms readiness, the latency budget, four adjacent A/A pairs within ±5%, fresh D1 and the 64 MiB reserve per volume remain unchanged. No commit or push.

<a id="od7-227"></a>
### 227. Checking the recovery roster and closing daemon entry before initialization

**22 December 2026. Offline checks accepted. Startup admission remains closed.** [Results and reproduction](od7-local-227/README.md) · [Custody and handover](od7-local-227/CUSTODY.md) · [Next step](od7-h3-fixture-and-h2-process-plan.md#od7-227-next)

#### 227.1. Roster and generation checks

The [offline reader](../../../../scripts/imap/od7-h4-prime/check_roster_227.py) reproduced the registered R11 member identities, ordered ports and 271 owner and backup pairs. Voter IDs in slot order are 14934975041297632352, 15628229533716334769 and 4277545565994231707. The minimum is in slot 2. The computed R11 map hash is `710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77`. An independent comparison used archived grid evidence from §189 attempt 02 and found the same 271 pairs, slot 2 as the observed leader and generations 1/1/1. This was archive reading.

In the unchanged §225 archive sets 02 and 03, the minimum is in slot 0, and 223 of 271 ordered pairs differ from R11 in each set. The archived slot and root bindings were preserved. The reader also rejected an unregistered archive, a permutation of registered ports and generation exhaustion.

For the compatible roster, keeping IDs and slots preserves the minimum-voter predicate on restart. The Raft startup code seeds voters when the stored ConfState has no voters. A populated ConfState therefore does not require reseeding merely to retain the same roster. A model with durable generation maxima of 1 yields 2/2/2 on the next registration. Effective placement can depend on committed promotions or repairs and their generations, beyond the reproduced fallback calculation. The startup S2 gate checks campaign slot and live barriers under its ordinary Bootstrap profile. The fresh §189 observer additionally requires term 1 and empty partitions. Neither the old ordinary Bootstrap entry nor that first-start observer can qualify a closed recovery. Check live campaign, restored effective R11, renewed R9 and applied Reopen in the separate recovery profile.

#### 227.2. Process entry and offline refusals

The [daemon entry](../../../../crates/hydracache-server/src/main.rs) reads the launcher's `HYDRACACHE_MANAGED_RECOVERY_ASSIGNMENT` before CLI dispatch, rollback, config or Tokio. Every present value selects a closed refusal. This holds for empty and non-UTF-8 values. An ordinary member checks the final configured root before Tokio, TLS setup and socket binds, then the existing member guard checks again before normal storage. Local and Client roles retain their current ordinary path. Existing direct Rust library entry points retain their marker checks. If both the external assignment and the marker are absent, this process cannot infer the former managed status of the volume. Independent custody must maintain the exclusion of ordinary writers across that failure.

Four isolated process-entry tests passed in each of the default and R9 builds. The R9 variant used incomplete worker options as a control. With the marker present the root refusal precedes the worker error. With the marker removed the same command reaches the worker error before bind. Two existing read-attachment and rollback checks passed. The closed inspection suite passed 16 tests including three new regressions. The new cases cover every slot with a missing marker or identity before acquisition and at final inspection, and absent or incorrect signed pin data. Loss of latest custody evidence prevents a result, and separate attempts to lock each root fail while the inspection holds its leases. These cases use disposable fixtures. The existing inspection returns a boundary and releases the leases. No mutable handover capability was added.

#### 227.3. Conditions for the next step

The [handover checklist](od7-local-227/CUSTODY.md) requires the full manifest, a named custodian, independently maintained authority and writer exclusion, and custody continuity from the final checkpoint and volume recheck to acceptance of all three roots. Preserve both candidates after uncertain sync and keep the launch closed until the durable outcome is unique. Use one key with two distinct 128-byte values for the future process test, record both durable witnesses and the actual stop, then verify closed restart, Reopen, S2/R9/R11 and first-attempt GET with its own ReadIndex. Both value copies must agree before and after the read and survive a second complete stop. That trial needs separate approval and a ready external custody source. Q4 remains q4_departure_unproved. P1 with data, I5, R10 and OD-7 remain open. No cluster, workload, external stand or qualification was run. The latency budget, ADR-0024, MAX_READ_WAIT = 500 ms, 750 ms readiness, four adjacent A/A pairs within ±5%, fresh D1 and the 64 MiB reserve per volume remain unchanged. No commit or push.

<a id="od7-228"></a>
### 228. Modeling continuous custody of three volumes

**22 December 2026. Accepted for model tests. Process admission remains closed.** [Results](od7-local-228/README.md) · [Custody procedure](od7-local-227/CUSTODY.md) · [Next step](od7-h3-fixture-and-h2-process-plan.md#od7-228-next)

#### 228.1. Custody and acknowledgment

The [model](../../../../scripts/imap/od7-h4-prime/model_handover_228.py) binds an assignment to an execution, registered binary, source and target controllers, the current checkpoint, full manifest, terminal journal, and three original root claims. Each acknowledgment names its slot, original handle and pinned state. It is also bound to the target controller generation and the original fence epoch. An exact repeated acknowledgment leaves the accepted set unchanged. Under a modeled atomic check and update, the independent registry advances the controller generation and transfers the whole bundle only after three matching acknowledgments. The source releases its reference only after publication and a further current check. All six acknowledgment orders retained the same three handles through transfer.

The matrix covered eight subsets of acknowledgments and 186 expected refusals. It varied the current authority, checkpoint, assignment, journal, writer exclusion, competing controller, physical roots, handles and acknowledgment fields. The 27 boundary cases reject loss before preparation, when accepting a root, and before release. A separate set exercises five scenarios with a shared registry, 13 invalid initial observations and three stale controller generations. The late claimant cannot append an acknowledgment or publish over a completed transfer.

An unknown outcome before or after a durable controller update yields the same quarantine. The independent registry in the model retains both candidate records. Each record refers to the same checkpoint and fence, and the proposed record binds all three pins. The registry refuses both the waiting claimant and a fresh claimant. A known write failure leaves the source owner. No retry or release is permitted from quarantine. A real custodian must retain both actual candidate versions and establish a single durable outcome before resuming.

The final run reproduced the same JSON twice. Independent review accepted fixes that reject a faulty initial observation, require a durability result and share quarantine across claimants. The tester also checked evidence mutations. This model assumes an authenticated current observation at the atomic publication step, and assumes that handle identities and fence epochs cannot be reused after dropping and reacquiring them. It does not exercise filesystem sync, open-file handover or the external register. The existing Rust inspection consumes its lease and returns a position. It cannot grant custody. The daemon product path was left unchanged in §228.

#### 228.2. Recovery roster and process prerequisites

The supplemental model reused the registered §227 identities and 271 expected owner and backup pairs. Synthetic recovery held the previous nonempty ConfState and the original slot ordering. It modeled a later-term campaign at slot 2, a Reopen later than Seal, three durable applications, and then the ordered member generation updates. Under the assumed durable generation maxima of 1, each next generation was 2. Management epoch moved from 8 to 9, while the applied member updates moved topology epoch from 3 through 6. The certificate for the historical prefix retains epoch 3. Every synthetic effective assignment matched on both identities and their new generations. All 22 expected refusals passed, including a changed effective assignment from an override, an old backup generation and a rewritten certificate epoch.

A future run must use actual applied assignments, the actual elected leader and quorate term, live S2 and R9 evidence, and Reopen receipts. The custodian must hold independently established writer exclusion through all three root confirmations. A process test still requires separate permission and the stop and first-GET witnesses from §220 and §227. Q4 remains q4_departure_unproved. P1 with data, I5, R10 and OD-7 remain open. No cluster, loads, external stand or qualification. ADR-0024, MAX_READ_WAIT = 500 ms, 750 ms readiness, the latency budget, four adjacent A/A pairs within ±5%, fresh D1 and the 64 MiB reserve per volume remain unchanged. No commit or push.

<a id="od7-229"></a>
### 229. A closed custody interface and continuous leases on three local copies

**22 December 2026. Accepted for local copies and a modeled registry. Process admission remains closed.** [Results](od7-local-229/README.md) · [Authority and uncertain sync](od7-local-229/AUTHORITY.md) · [Next step](od7-h3-fixture-and-h2-process-plan.md#od7-229-next)

#### 229.1. Custodian authority and held roots

The [internal Linux interface](../../../../crates/hydracache-cluster-raft/src/managed_codec/supervision/closed/handover.rs) retains the original Inspection and RootLease across validation, acknowledgment, publication, readback and delivery. The earlier inspection still returns an observation and releases its lease. The new recipient object holds the original descriptors and exposes a closed observation. The executable startup guard is unchanged.

A single registry supplies the external checkpoint and the custody assignment. The offer pins the full checkpoint identity and digest, manifest, journal head, frozen decision, the run and expected receiver build, the controller generation, the receiver key, the external fence and the three physical root claims. The receiver signs the offer digest and each exact slot. A random nonce distinguishes successive leases of the same underlying directories. CAS accepts a non-cloneable capability borrowing the original RootLease and three validated acknowledgments. A cloned offer cannot enter that path. The current record compares checkpoint path bytes exactly. The registry implementation remains responsible for checking authority and publishing atomically under its independent fence. The closed interface requires readback of the expected receiver and next controller generation before delivering the held object.

#### 229.2. Real file descriptors and injected registry outcomes

Tests used local copies of three populated synthetic directory trees with distinct physical identities. File bytes and entry permissions were compared during copying and the envelopes and inventories were issued for the copies. Synthetic Raft exports supplied the replay inputs. The tests compared all six open directory and marker descriptors and their inode identities across the handover. Separate opens trying to acquire each directory lock returned EAGAIN while the holder or closed recipient remained alive. Acquisition was possible after release. These were local file operations in one test process.

The closed inspection suite passed 25 tests. The final focused repeat passed nine §229 tests, including wrong signatures, missing acknowledgments, replay of acknowledgments across distinct leases, path changes, loss of authority before and after commitment, fence changes inside compare-and-transfer and both unknown publication outcomes. The stale-fence control rejects a publication even when the previous readback was valid. With an unknown outcome, the memory registry retains the exact before and after records and offer digest, and rejects another claimant after local release. A failure during post-publication readback cannot undo a confirmed controller record and does not issue the closed recipient. The first compilation diagnostics were retained after correcting getrandom error conversion. Formatting and strict library Clippy passed.

The in-memory registry exercises the interface contract. Its tests do not establish external exclusion, a durable compare-and-transfer or descriptor transfer between processes. The recovery protocol preserves both candidate versions on an uncertain sync, consults independent durable evidence under the external fence, and refuses relaunch until there is one confirmed outcome. The local lock alone cannot authorize recovery.

#### 229.3. Recovery receipts and next step

The supplemental receipt design preserves the original member IDs, slots and populated ConfState. It binds a later-term S2 campaign to the recovery assignment, records a quorum-backed Reopen and three durable installations, and then checks ordered generation changes, fresh R9 and the effective 271-pair R11 map. A new session's first GET requires its own ReadIndex and a single authorized attempt after all receipts. The preparation reused §228's 271-row modeled recovery and 22 negative controls. Live observations and the external custodian remain prerequisites.

Q4 remains q4_departure_unproved. P1 with data, I5, R10 and OD-7 remain open. No cluster, loads, external stand or qualification. ADR-0024, MAX_READ_WAIT = 500 ms, 750 ms readiness, the latency budget, four adjacent A/A pairs within ±5%, fresh D1 and the 64 MiB reserve per volume remain unchanged. No commit or push.

<a id="od7-230"></a>
### 230. Custody journal fault boundaries and first GET receipt binding

**22 December 2026. Accepted for temporary-file checks and the recovery model. Process admission remains closed.** [Results](od7-local-230/README.md) · [Journal profile](od7-local-230/FORMAT.md) · [Next step](od7-h3-fixture-and-h2-process-plan.md#od7-230-next)

#### 230.1. Custodian journal

The test prototype writes a versioned signed record to a temporary Linux directory. It synchronizes the file and directory, verifies the candidate bytes, synchronizes a new pointer, atomically replaces the visible pointer, synchronizes its directory and reads the signed record back. The externally modeled registrar maintains the independent current revision and digest and holds both candidates during quarantine. Local visibility and a valid signature are insufficient to establish the current revision. After revision 42 was accepted, an independently verified, validly signed revision 41 was refused even after restoring the old pointer and removing the local revision 42 file.

The 14 cases include an interrupted record, cuts after each sync and replacement boundary, loss of a response before and after the modeled external commit, damage to the chosen signed record and repetition after a proved abort. Both controllers are refused during quarantine. The model accepts only the external decision for the pinned pair. An aborted but fully visible candidate can be moved to retained evidence after the older pointer is synchronized. A partial candidate and a staged pointer remain available after a new successful attempt. When the confirmed record has damaged bytes, resolution refuses to overwrite the evidence and remains closed. Unknown record versions are refused. Four focused Rust tests and all 29 closed-inspection tests passed.

Linux executed real file operations. Faults were injected between operations. The independent registrar runs in memory and survives reopening the local adapter within a test. Neither process loss nor power failure was exercised. The registered version describes only the test profile. The production recovery and writer admission paths are unchanged.

#### 230.2. Recovery and the first GET

The [model](../../../../scripts/imap/od7-h4-prime/model_first_get_230.py) binds every synthetic receipt to the confirmed registry record, including its owner, revision, run, controller generation, fence and signed digest. It requires the complete S2 ready barrier before the first tick and a campaign in a later term. It correlates the Reopen decision, three durable applications, member generation updates, a current R9 receipt, and all 271 ordered pairs of the effective R11 projection. It derives the partition from the canonical scoped key. The first GET uses its own request and session, attempt one and a fresh request-scoped ReadIndex. It observes version 2 from the registered primary and compares durable witnesses from both holders before and after reading. The same primary's applied watermark cannot go backward after lookup.

Two runs against the restored authority record produced identical primary JSON. The model checked 37 refusals before issue, including an incomplete receipt set, and 14 refusals after a single issue. Six recomputed substitutions of registry fields were independently rejected. A complete case issued once, returned exact version 2, and refused another request with fresh identifiers. Review corrections included exact registry field binding, canonical key partition, group-wide S2 ordering and monotonic applied observations. No receipt is a live launch grant.

A durable external registrar, actual cross-process custody, and the recovered group's first GET remain future checks under a separately authorized trial. Q4 remains q4_departure_unproved. P1 with data, I5, R10 and OD-7 remain open. No cluster, loads, external stand or qualification. ADR-0024, MAX_READ_WAIT = 500 ms, 750 ms readiness, the latency budget, four adjacent A/A pairs within ±5%, fresh D1 and the 64 MiB reserve per volume remain unchanged. No commit or push.

<a id="od7-231"></a>
### 231. Binding a custody receipt and modeling one first GET

**22 December 2026. Accepted for local copies and an offline model. Process admission remains closed.** [Results](od7-local-231/README.md) · [Receipt format](od7-local-231/FORMAT.md) · [Next step](od7-h3-fixture-and-h2-process-plan.md#od7-231-next)

#### 231.1. Independent receipt and closed handover

The private Linux handover expects a signed receipt from an independently established signing key. The current record is pinned by revision and the full signed SHA-256 digest. The receipt binds the previous receipt, successor grant, original offer and canonical three-acknowledgment digest. The receipt format and the signed local checkpoint have separate revisions. The offer carries the original receipt pin into the atomic compare-and-transfer together with the verified acknowledgments and the borrowed root lease. After a confirmed transfer, the holder checks the exact fresh successor and repeats the check at delivery and during closed inspection.

On the same three local copies, a change to the external frontier with an unchanged grant refused the operation both inside CAS and after confirmed publication before delivery. The initial controller never reacquired the original role from a refused transfer. If the reply was lost after the modeled external commit, the old holder stayed stopped with its original descriptors. A new adapter returning the old, correctly signed receipt was refused during quarantine and again after the external model confirmed the newer tip. Six focused tests and all 35 closed-inspection tests passed. A final targeted check rejected an exhausted receipt revision before opening any root. Strict library Clippy passed again after that guard. The holder makes no launch capability.

The receipt consumed by the first-GET model is the receipt from the original focused run. A second successful local test used a new hold nonce and produced a different valid receipt at the same revision. The model refused that receipt under the original pinned digest. These are separate fixture runs. They do not model two confirmed entries in the same live register.

#### 231.2. One-shot first GET

The model verifies the two custody receipt signatures and the three slot signatures. It reproduces the exact signed successor grant, checks the predecessor and the independently supplied frontier and rebuilds the recovery fixture with the newly bound grant. Reinstantiating the §230 in-memory model admitted the same request twice. The §231 first-GET journal uses SQLite with synchronous FULL. The local claim, simulated issue marker and terminal result are separate durable state transitions. Reopening the same database in a new local process cannot recreate a claimed, uncertain or consumed dispatch. An interruption after claim or issue leaves a refusal with the original witnesses. A missing ReadIndex field in a completion is persisted and refuses the attempt, including a replacement completion submitted to the original process.

Twenty scenario controls cover changes in authority, process or ReadIndex before claim, after claim, after modeled issue and after completion, plus incomplete results and restart cases. Thirteen changed registry inputs are refused. Two runs against the same pinned fixture byte-match. In the successful case one modeled dispatch returned the exact bytes of version 2 with its own ReadIndex and both before and after witnesses. Later changes leave the original terminal outcome intact. No live authorization is produced.

The offline journal measures state transitions within the same database. It cannot prove resistance to rollback of that database, actual atomic dispatch over HC/2, continuous external fencing or the durability of an independent registry. No cluster, loads, external stand or qualification. Q4 remains q4_departure_unproved. P1 with data, I5, R10 and OD-7 remain open. ADR-0024, MAX_READ_WAIT = 500 ms, 750 ms readiness, the latency budget, four adjacent A/A pairs within ±5%, fresh D1 and the 64 MiB reserve per volume remain unchanged. No commit or push.

<a id="od7-232"></a>
### 232. Closed claim at the frontier and rollback protection for the first GET

**22 December 2026. Accepted for local copies and the offline models. Process admission remains closed.** [Results](od7-local-232/README.md) · [Authority and descriptor acceptance](od7-local-232/COORDINATION.md) · [Next step](od7-h3-fixture-and-h2-process-plan.md#od7-232-next)

#### 232.1. Closing the gap between readback and closed claim

The previous closed interface read the signed receipt and independently pinned frontier just before returning the receiver. The new mandatory compare-and-claim on the frontier authority compares the full successor grant, receipt pin and fence at the claim operation. It uses a non-cloneable capability borrowing the same held RootLease. A previously recorded claim refuses a duplicate even when the grant and pin match. Refused or indeterminate results return the same stopped holder. No claim gives a live write capability. If the frontier changes after a successful operation, the closed receiver describes the earlier linearization point and a subsequent recheck refuses the stale view.

Seven cases on local Linux copies exercised a changed pin with otherwise identical grant, changed fence with unchanged pin, duplicate claim, loss of a reply before and after the modeled claim update, normal acceptance and a rotation after acceptance. Three independent lock attempts failed while the original six root and marker descriptors were held. The quarantine refused both the grant and the independent frontier during uncertainty, including a new adapter with internally matching old signed bytes. These checks cover one process and a modeled external record. They do not prove descriptor handoff across processes or external writer exclusion.

The planned interprocess path retains the complete inspection, journal and checkpoint locks and pinned images while both sides share the original open file descriptions. The recipient checks all three identities, inventories and the frozen cut over an authenticated local channel. Release follows confirmation of the closed claim and all three receipts. The external fence spans the entire interval, including unknown outcomes.

#### 232.2. Rollback of the first-GET journal

The baseline restored the exact bytes of a fresh §231 SQLite database over its completed image. A new §231 journal adapter issued the same modeled GET a second time. Restoring a database can remove its local evidence of consumption even when every SQLite transaction was synchronized.

The §232 model separates the monotone anchor from the journal file. The anchor binds the original opportunity to the run, group and recovery scope, and compares the exact entry, generation and predecessor digest. A newer authority receipt cannot mint another opportunity. The same anchor and sink are reused across modeled worker restarts. A modeled atomic step checks the authority, role, process, request and ReadIndex, records the irrevocable issue and gives the bound request to the modeled sink. Changes before issue block it and changes after issue do not permit another dispatch. A rollback between dispatch and completion leaves the authoritative entry intact and preserves the first observed completion as separate evidence. Two identical runs retained the primary JSON and hashed SQLite snapshots. The positive case dispatched once and verified both copies and exact version 2. Stale generations, different bytes at the same generation, duplicate ownership, higher registry revisions and uncertain outcomes failed closed.

The anchor resides in memory outside the SQLite file for these tests. The rollback test assumes that the independent authority survives. Durability of that authority and distributed atomic dispatch still require verification. No live GET was issued. Actual implementation must reconcile an unknown interval between a durable issue marker and dispatch without retrying the first read under the same opportunity.

Q4 remains q4_departure_unproved. P1 with data, I5, R10 and OD-7 remain open. No cluster, loads, external stand or qualification. ADR-0024, MAX_READ_WAIT = 500 ms, 750 ms readiness, the latency budget, four adjacent A/A pairs within ±5%, fresh D1 and the 64 MiB reserve per volume remain unchanged. No commit or push.

<a id="od7-233"></a>
### 233. Durable custody authority and the first-GET dispatch boundary

**[Model]** The offline witness and replaceable adapter each use a local SQLite database. The witness records the exact prior and candidate envelopes, appends the independent attestation, and confirms the outcome only after exact mirror readback. The model signs closed acceptance and reservation with fixture-only domain `HCDUR233` over the §232 custody and first-GET binding. The §231 transfer signature by itself precedes closed acceptance. Reopening the databases recovers a closed observation of authority. It does not reconstruct the holder or its file descriptors. [Record format](od7-local-233/FORMAT.md) · [Witness code](../../../../scripts/imap/od7-h4-prime/durable_custodian_233.py#L101).

**[Model]** The nine authority scenarios cover confirmed reservation, response loss around intent, mirror write, resolution and acknowledgment, older mirror restoration, valid alternative at the same revision, changed assignment and missing independent state. A pending pair and its unacknowledged resolution both block a fresh adapter. Recovery of a canceled attempt needs a decision for the exact pair and the matching mirror. An older valid mirror and a valid different envelope at the same revision fail the comparison with the witness. The confirmed reservation retires the opportunity. The same authority JSON and 13 SQLite snapshots were reproduced byte for byte. [Evidence index](od7-local-233/README.md).

**[Model]** Issuance in a subprocess persists an irreversible record before the simulated transport. Fifteen cases yielded two validated completions (including restart after terminal commit), three independently classified no-send cases, seven unknown outcomes, and three refusals of observed receipts. Seventy-five replay attempts were refused across the 15 cases. The raw sink distinguishes one attempted delivery with zero acceptance from one acceptance with a lost reply. After an irreversible mark, the sender can also be stopped with zero transport attempts. A copy of the pre-issue mirror cannot reopen the opportunity while the independent issue ledger is retained. The successful completion requires the assigned process, the ReadIndex evidence and primary and backup witnesses. [Dispatch model](../../../../scripts/imap/od7-h4-prime/model_get_send_233.py#L174) · [Reproduction and checks](od7-local-233/README.md).

**[Model]** Rotation before the final sender-side check yielded zero offers. Rotation immediately after that check yielded one offer and one acceptance by the unfenced synthetic receiver. The earlier authority could not complete its record and none of the five restart/retry paths could send it again. The result isolates the sender-side check-to-acceptance gap. §234 will model receiver-side fencing and capture its acceptance decision separately. A physical power cut, rollback of the independent witness itself, real process-to-process transfer of held descriptions, and a live response were outside the stage. [Coordination protocol](od7-local-233/COORDINATION.md) · [§234 plan](od7-h3-fixture-and-h2-process-plan.md#od7-233-next).

**Disposition.** Q4 remains `q4_departure_unproved`. P1 with data, I5, R10 and OD-7 remain open. No cluster, IMap load, AX42 or qualification ran. ADR-0024, MAX_READ_WAIT = 500 ms, 750 ms readiness, the latency budget, four adjacent A/A pairs within ±5%, fresh D1 and the 64 MiB reserve per volume remain unchanged. No commit or push.

<a id="od7-234"></a>
### 234. Receiver-side fencing and one-shot acceptance of the first GET

**[Model]** The model receiver checks authority and commits the durable one-shot decision in one write transaction. A separate authority-rotation transaction on the same witness serializes with admission. The receiver checks the exact frontier, the current fence and assignment, the original committed issue, the stable opportunity, the ReadIndex context and primary and backup witnesses. The offer and response are separate observations. Accepted admission, reply delivery and validated completion therefore have their own evidence. The archived §233 control and its raw sink were pinned and independently reread. [Evidence index](od7-local-234/README.md).

**[Model]** When the authority advanced after the last sender-side check and before admission, the fenced receiver recorded one offer and zero acceptances. The archived unfenced control recorded one offer and one acceptance in the same ordering. When rotation instead came after admission, the prior durable acceptance remained recorded and the old authority could not confirm completion. A lost reply after acceptance did not restore the opportunity. The same one-shot key also governed a new attempt after restart, adapter rollback or rotation. [Local primary evidence](od7-local-234/README.md).

**[Model]** The suite ran 16 cases, with 20 offers, 14 rejections, 6 acceptances and 4 completed outcomes. Changing only the registered numerical fence from 7 to 8, with the original registry revision and assigned controller retained, also produced one offer and zero acceptances. The genuine mirror rollback, concurrent duplicate and restart after loss of reply used the same packet under separate delivery identities. All kept exactly one recorded acceptance. The missing-witness case refused the offer without recreating the witness or writing an authority decision to the unavailable store. The independent reader checked 102 raw members including the §233 control, rejected six mutated evidence sets, and matched two pairs of JSON and ZIP outputs byte for byte. [Receiver transaction](../../../../scripts/imap/od7-h4-prime/model_get_receive_234.py#L145) · [Verification index](od7-local-234/verification.json).

**Disposition.** Q4 remains `q4_departure_unproved`. P1 with data, I5, R10 and OD-7 remain open. The local result relies on the retained synthetic witness and says nothing about a coordinated witness rollback, a power cut or kernel descriptor transfer. §235 will map the external witness and fence to the actual acceptance and mutation points and prepare the isolated transfer protocol before any separately authorized process trial with data. No cluster, IMap load, AX42 or qualification ran. ADR-0024, MAX_READ_WAIT = 500 ms, the 750 ms readiness period, the latency budget, four adjacent A/A pairs within ±5%, fresh D1 and the 64 MiB free reserve per volume remain unchanged. No commit or push. [Deployment requirements](od7-local-234/EXTERNAL-FENCE.md) · [§235 plan](od7-h3-fixture-and-h2-process-plan.md#od7-234-next).

<a id="od7-235"></a>
### 235. External fencing design and three-volume handover

**[Code review]** The managed daemon rejects an assigned process before ordinary initialization. The ordinary path has local role and epoch checks, shutdown controls and the Raft closed mutation gate. The source review mapped where the future external permit must be checked repeatedly or held through an effect, including the owner and response paths, queued local work, recovery and administrative work, and Raft ingress, persistence and application. [Source map](od7-local-235/FENCE-MAP.md).

**[Code review]** The HC/2 stream polls a queue after the invocation returns, so a response formed under the old permit can remain pending. A receiver must separate first-GET acceptance, the actual owner lookup and response release. IMap replica Apply can reach further checks during member drain, and repair `Status` can persist staging state. The Raft closing phase must leave only the tracked work and final Seal traffic authorized until quorum and the committed cut are proved. Close the remaining old paths before the successor takes write authority. [Source map and code links](od7-local-235/FENCE-MAP.md).

**[Design]** Record the exact authority frontier and the stable opportunity outside the restored state of the three volumes and adapters. Serialize authority rotation with receiver acceptance. Require independently observable enforcement at the actual mutation and admission boundaries. Close admission on an uncertain witness outcome and preserve the committed prefix. A signed transfer acknowledgement, the closed holder claim, the old writer exclusion and the actual kernel references are separate proofs. [External witness design](od7-local-235/WITNESS.md) · [Handover protocol](od7-local-235/HANDOVER.md) · [Registration manifest](od7-local-235/MANIFEST.md).

**Disposition.** This section is a code review and design. No process transfer, cluster, load, AX42 or qualification ran. Before a separate process test, the owner must name the custodian and approve the witness placement, trusted starting point, enforceable fence and isolated copies. Q4 remains `q4_departure_unproved`. P1 with data, I5, R10 and OD-7 remain open. ADR-0024, MAX_READ_WAIT = 500 ms, the readiness period of 750 ms, the latency budget, four adjacent A/A pairs within ±5%, fresh D1 and the 64 MiB free reserve per volume remain unchanged. No commit or push. [§236 plan](od7-h3-fixture-and-h2-process-plan.md#od7-235-next).

<a id="od7-236"></a>
### 236. Local Linux handover of held descriptions on three isolated volume copies

**[Measured locally]** Following approval of the [§235 design](od7-local-235/README.md), the diagnostic fixture recreated cut 02 from the pinned §225 archive on a private native Linux filesystem in WSL2. Its three copied roots share one filesystem. The registered comparison covers the three root directories, three markers, journal, journal parent and checkpoint. The original slot inventory supplied the baseline. The copied inodes, historical roster and fixture checkpoint confer no managed startup authority. [Registration and scope](od7-local-236/README.md).

**[Measured locally]** Both accepted runs met the expected outcomes in all 18 cases. In each, 240 open-description checks included three deliberate mismatches. The independent contender made 127 rounds of five lock attempts. The source, closed guard and receiver exchanged actual references through SCM_RIGHTS. Echoed descriptions compared equal with KCMP_FILE, while a separately reopened object with the same inode failed the comparison. A full closed handover succeeded in the normal case, after source exit following the closed claim, and after discarding a claim response and reading the exact decision back independently. A change of authority blocked retirement under the old grant. Loss of the receiver during release left the guard holding the full set. Without that guard, source exit after the first fragment let the contender acquire the other two roots, journal and checkpoint. The group correctly lost its continuity verdict. All pre/post inventories matched. The independent reader rejected six altered evidence sets. [Independent evidence](od7-local-236/independent.json).

**[Synthetic delayed action]** In a separate controlled exercise, an old process opened three disposable scratch files before the release barrier. The positive control wrote all three. Under a serialized cooperative check, the revoked actor wrote none, including when the revoking process committed and then exited before sending its response. The missing-witness and termination controls also preserved all three initial values. This result is limited to the cooperating harness. The real system still requires externally enforced old-writer exclusion, including pending I/O, and an independent durable authority outside the restore domain.

**Disposition.** The fixture stops at closed custody. The Rust inspector, active writers, S2/R11 deployment, Reopen and a live first GET remain outside the experiment. No cluster, workload, AX42 or qualification ran. Q4 remains `q4_departure_unproved`. P1 with data, I5, R10 and OD-7 remain open. ADR-0024, MAX_READ_WAIT = 500 ms, the readiness period of 750 ms, the latency budget, four adjacent A/A pairs within ±5%, fresh D1 and the 64 MiB free reserve per volume remain unchanged. No commit or push. [§237 plan](od7-h3-fixture-and-h2-process-plan.md#od7-236-next).

<a id="od7-237"></a>
### 237. Closed Rust inspection of nine held descriptors

**[Measured locally]** A private Linux socket pair transferred the three root/marker pairs, journal, journal directory and checkpoint with SCM_RIGHTS inside one Rust process. The receiver checked the originating inspection, access flags, current authority, isolation, history, file identities and pinned builds. It replayed from the held files and checked the closed claim before replacing the old references. Path checks remain for identity and inventory. No lock was reacquired by name. Copies with changed device/inode require fresh registration and evidence bound to their own manifest. [Implementation and registration](od7-local-237/README.md).

**[Measured locally]** All nine received descriptor numbers differed from the originals. The journal cursor remained at byte 17. Separate opens could acquire none of the five competing locks after source release and all five after final release. Closed replay accepted the three sealed exports, denied mutation and preserved the sampled bytes. An eight-rights message, cancellation, wrong origin, changed flags, identity replacement, stale authority, invalid history, changed isolation or build and individual loss of any of the five locks all failed safely or discarded the staged references. A changed fence stopped the receiver even after the prior grant was restored.

**Review and controls.** Review identified a missing lock check on the original inspection. Both sides now require Linux procfs lock evidence for the held descriptions. A separately opened handle held the journal exclusively while the original inspection refused observation. This competitor ran in the same process. The final supervision selection passed 100/100, including the 13/13 focused tests repeated separately. Archive replay and paired-volume inspection were excluded. The initial focused compile error is retained. The default library check passed. Clippy completed with seven warnings outside the changed files. [Test comparison](od7-local-237/crosscheck.json) · [Verification](od7-local-237/verification.json).

**Disposition.** This establishes custody at the tested boundaries under cooperating holders. Lock snapshots cannot detect every possible interruption between observations. The §236 cross-process harness did not exercise this Rust endpoint. [§238](od7-h3-fixture-and-h2-process-plan.md#od7-237-next) joins those boundaries on disposable copies. An independent durable witness, enforced exclusion of the old writer and pending I/O, Reopen and a live first GET remain open. No cluster, workload, AX42, qualification, commit or push. Q4 remains `q4_departure_unproved`. P1 with data, I5, R10 and OD-7 remain open. ADR-0024, MAX_READ_WAIT = 500 ms, readiness every 750 ms, the latency budget, four adjacent A/A pairs within ±5%, fresh D1 and the 64 MiB free reserve per volume are unchanged.

<a id="od7-238"></a>
### 238. Interprocess delivery into a closed Rust inspector

**[Measured locally]** A separate Rust test process prepared three fresh isolated volume copies, pinned its images and registered its manifest and signed checkpoint. A Python source opened the nine roles and took five locks. A Python guard held the entire set through the handoff. Private Linux sequenced-packet channels carried SCM_RIGHTS. Kernel credentials and the exact registration bound the processes to this offer. The source checked the guard's returned references and the guard checked the receiver's echo using KCMP_FILE. The receiver reconstructed the closed inspector without an existing source inspection in that process, checked all three sealed exports and refused mutation. [Procedure and limits](od7-local-238/README.md).

**[Measured locally]** The [final run](od7-local-238/independent.json) and [fresh repeat](od7-local-238/repeat.json) each produced one successful closed handoff, eleven stops and one detected gap. Each included 207 open-description comparisons, with exactly one deliberate mismatch from reopening the same marker inode. All 390 lock attempts per run matched the expected outcomes. With only the Rust receiver left, all five competing exclusive locks were denied. Closing the final references made all five available. All 13 pairs of 29-entry inventories matched per run. The independent reader rejected all 23 alterations on each run. [Comparison](od7-local-238/crosscheck.json) · [Verification](od7-local-238/verification.json).

**Review and controls.** The initial release sequence could rely on locks held solely by the guard after source exit. The guard now retains its set until the receiver rechecks the grant and claim and returns all nine held references again. A superseded grant at that boundary blocked release. Child termination controls checked channel closure and lock retention. The reader now requires the exact inventory, including the case where the same file is omitted from both snapshots. The selected supervision regression passed 100/100. The private receiver is ignored in that selection and explicitly launched by the process fixture. Paired-volume inspection and archive replay were excluded. The default library check passed. Clippy repeated seven existing warnings. All four development and final series are retained separately.

**Disposition.** The lost-ACK control discarded a received acknowledgment before the release decision. It demonstrated a safe stop. The local grant and claim files provide no independently durable authority. The probes do not exclude an interruption between observations or receiver death just after the final check. [§239](od7-h3-fixture-and-h2-process-plan.md#od7-238-next) will bind receipt readback to this specific handoff. Old-writer exclusion, pending I/O, Reopen and a live first GET remain open. No cluster, workload, AX42, qualification, commit or push. Q4 remains `q4_departure_unproved`. P1 with data, I5, R10 and OD-7 remain open. ADR-0024, MAX_READ_WAIT = 500 ms, readiness every 750 ms, the latency budget, four adjacent A/A pairs within ±5%, fresh D1 and the 64 MiB free reserve per volume are unchanged.

<a id="od7-239"></a>
### 239. Durable transfer receipts, interrupted replies and receiver exit

**[Measured locally]** The [closed process fixture](od7-local-239/README.md) bound the §238 registration to the existing Grant, Offer, three signed acknowledgments and DurableReceipt. The registration covers the manifest, checkpoint, process identities, voters, generations and epoch. The grant binds the executable, holder and fence. The initial and successor receipts are signed candidates. A separate local SQLite transaction selects the transfer and another records closed acceptance for the exact operation, receipt pin and successor grant. The test uses the existing receipt and acknowledgment checks. It introduces no product storage or wire format.

**[Measured locally]** Separate writer processes exited without replying before or after each commit. New processes read the selected bytes, revision, digest and acceptance record while the guard retained the complete set. Before the transfer commit the ledger retained revision 1. After it the ledger held the exact revision 2 without acceptance. For interruption around the acceptance commit, revision 2 remained selected in both cases and only the post-commit read included the matching acceptance. All four interrupted cases stopped without retry. A signed foreign offer, stale or truncated receipt, mismatched pin and superseded grant also stopped. [Decision table](od7-local-239/crosscheck.json).

**[Measured locally]** After the final acknowledgment and return of nine held descriptions, receiver exit before the guard released its references left five locks held. Exit after that release made all five locks available. The independently reread transfer and acceptance records were unchanged across each exit. The latter case is a custody gap. Recovery requires fresh evidence of exclusion and inspection. No historical receipt can restore the missing references.

**Review and verification.** Review moved the last grant and process check after ledger readback and added explicit classification of both uncertain writes. The [final series](od7-local-239/independent.json) and [fresh repeat](od7-local-239/repeat.json) each produced one closed handoff, ten stops and one detected gap. Each included 18 write attempts, 32 independent reads, 243 open-description comparisons and 355 lock attempts. All 12 pairs of 29-entry inventories matched per series. The independent reader rejected all 33 mutations per series. The [§238 regression](od7-local-239/previous.json) passed 13/13 process cases. The library selection passed 100/100, with two private receivers ignored there and explicitly exercised by their controllers. Archive replay and paired-volume inspection were excluded. The default library check and formatting checks passed. Clippy repeated seven existing warnings. [Evidence index](od7-local-239/verification.json).

**Disposition.** This evidence covers process exit on one local filesystem. The receiver creates the test keys and signed candidates. The ledger, grant file and descriptor release do not form an atomic external fence. Power loss, rollback of the witness, death immediately after a liveness check, exclusion of the previous writer and pending I/O remain open. [§240](od7-h3-fixture-and-h2-process-plan.md#od7-239-next) addresses writer exclusion. No cluster, workload, AX42, qualification, commit or push. No Reopen or live GET. Q4 remains `q4_departure_unproved`. P1 with data, I5, R10 and OD-7 remain open. ADR-0024, MAX_READ_WAIT = 500 ms, readiness every 750 ms, the latency budget, four adjacent A/A pairs within ±5%, fresh D1 and the 64 MiB free reserve per volume are unchanged.

<a id="od7-240"></a>
### 240. Old-writer exclusion and delayed writes on three disposable copies

**[Measured locally]** A guard held the five advisory locks from the §238 role layout. Three scratch files on one Linux filesystem carried distinct per-slot values. Each fresh action was bound to the exact §239 reference registration, selected receipt and claim. The local epoch change used a separate SQLite transaction. Independent processes observed the decision, completion rows, object identities and bytes at explicit barriers. [Method, code boundaries and owner options](od7-local-240/README.md) · [Per-slot observations](od7-local-240/effects.csv).

**[Measured locally]** A writer with an open descriptor changed all three files after revocation. An executor that had checked authority before the delay did the same. In the split case the first write was visible at the cut and two followed it. In another control all three writes were visible before revocation and all three fsync calls returned afterwards. With a cooperative transaction held through synchronization and completion, the competing revocation returned busy. On the successful drain paths all three completion rows were visible before revocation committed.

**[Measured locally]** In two controls a separate issuer transferred three writable descriptions. All returned references compared equal with KCMP_FILE. The issuer exited by SIGKILL before the epoch changed. The unchecked executor then wrote and synchronized three files. The executor checking current authority refused all three. Killing a writer after its first returned pwrite left slot 0 changed with no observed sync or completion row. Killing it after the completion commit but before the final ACK left three completion rows. Neither uncertain case enabled progress. Missing authority, loss of a revocation reply and deliberate loss of custody also kept the group closed.

**Verification.** The [final run](od7-local-240/independent.json) and [fresh repeat](od7-local-240/repeat.json) each matched 17 expected outcomes including four controls with post-revocation writes. Each included 340 lock attempts and 11 rejected evidence mutations. Review added checks of intermediate completion rows, epochs and busy responses. The initial 15-case series and both final series are preserved. [Comparison](od7-local-240/crosscheck.json) · [Evidence index](od7-local-240/verification.json).

**Disposition.** Stopping the issuer cannot revoke a delegated description. The observed transaction protects cooperating actors only. These barriers separate user-space queueing, returned writes, byte visibility, returned synchronization and replies. They do not prove cancellation inside a system call, device-level durability or exclusion of all old writers. [§241](od7-h3-fixture-and-h2-process-plan.md#od7-240-next) will assess enforcement and independent witness options for the intended deployment. No product changes, daemon, cluster, workload, AX42, qualification, commit or push. No Reopen or live GET. Q4 remains `q4_departure_unproved`. P1 with data, I5, R10 and OD-7 remain open. ADR-0024, MAX_READ_WAIT = 500 ms, readiness every 750 ms, the latency budget, four adjacent A/A pairs within ±5%, fresh D1 and the 64 MiB free reserve per volume are unchanged.

<a id="od7-241"></a>
### 241. Applicability of writer exclusion and an independent witness

**23 December 2026. Decision pending.** Keep the group closed. The retained material identifies the logical roster. It supplies no independent enforcement receipt for any of the three target volumes and no enrollment of an independent witness for this placement. This finding describes the available evidence. The capabilities of a particular storage provider remain unknown. [Owner choices](od7-local-241/README.md) · [Placement and paths](od7-local-241/PLACEMENT.md) · [Acceptance criteria](od7-local-241/ACCEPTANCE.md).

**[Archived observations]** The [offline cross-check](od7-local-241/crosscheck.json) verified sizes and SHA-256 against the retained evidence inventories for 233 files from §239 and 409 from §240, plus 12 companion files. In §189 attempts 02, 04 and 05 the three logical identities and all 271 ordered primary/backup pairs matched the §227 candidate. Slot 2 led at generations 1/1/1. Primary counts were 91/90/90. In all eight journal observations from attempts 04 and 05 the three imap-hc2 directories had distinct inodes on one visible ext4 device per observation. This says nothing about independent physical media, power, restore privileges or future storage paths. The two older §225 controls each differed in 223 pairs.

**[Separation of guarantees]** In both final §239 series, within each of complete, claim-after and receiver-after-drop, the selected receipt bytes, digest and revision 2 stayed fixed while the claim changed from absent to present. The last case retained the claim through loss of custody. A receipt pin alone cannot detect rollback of the claim. In both final §240 series four deliberately selected controls showed writes after logical revocation. A delegated executor wrote all three files after issuer exit. A separate control returned all three writes before revocation and all three syncs afterwards. The partial interruption changed slot 0 without a recorded completion. These are counterexamples to sufficiency of process exit, a precheck or a receipt. They do not measure device cancellation or power-loss durability.

**[Code and configuration]** [Closed transfer](../../../../crates/hydracache-cluster-raft/src/managed_codec/supervision/closed/handover.rs#L116) advances the controller generation while retaining the writer fence. [Receipt verification](../../../../crates/hydracache-cluster-raft/src/managed_codec/supervision/closed/handover/receipt.rs#L16) requires an independent current pin. The local ledger and test reader provide no independently protected history. [Managed entry](../../../../crates/hydracache-server/src/main.rs#L25) remains closed. The ordinary launcher, replacement paths and deployment templates do not certify exclusion of other executors, delegated rights, retries, outstanding I/O or old replies.

**[Recommendation to the owner]** Select a separately administered witness outside the group's snapshot and recovery domain, with one active history writer and no automatic failover for the first trial. Protect the latest decision including claims, spent opportunities and quarantine against rewind. Require conditional durable decisions and independent current readback by operation ID. Separately prefer enforced revocation with a completion or cancellation barrier covering all old paths. Process isolation is conditional on complete executor, restart, descriptor, reply and queue coverage with independently verified drainage.

For one registration require all three old boundaries, the last permitted effect, disposition of each accepted operation and continuous exclusion through reinspection of the sealed cut and both value proofs. Preserve committed history. Before any separately authorized successor write require a strictly higher effective fence on all paths and evidence of the first permitted effect or continued inactivity. A missing outcome, two volumes out of three, or a gap in custody keeps the group closed. [§242](od7-h3-fixture-and-h2-process-plan.md#od7-241-next) depends on the owner's choices and actual platform guarantees. [Status](od7-pipeline-status.md#od7-status-241) · [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-241).

**Scope.** Offline review only. No product or configuration change, daemon, cluster, workload, AX42, qualification, commit or push. No Reopen or GET. Q4 remains `q4_departure_unproved`. P1 with data, I5, R10 and OD-7 remain open. ADR-0024, MAX_READ_WAIT = 500 ms, readiness every 750 ms, the latency budget, four adjacent A/A pairs within ±5%, fresh D1 and 64 MiB free reserve per volume remain unchanged.

<a id="od7-242"></a>
### 242. Storage revocation and witness recovery guarantees

**23 December 2026. Owner decision recorded.** Both §241 recommendations are approved. Require enforced revocation with a barrier for completed or definitively cancelled prior I/O and an independently operated witness outside the group's restore domain with one active history writer and no automatic failover. Independent restart and response controls remain necessary. It cannot replace enforced storage revocation. No actual provider, driver version or witness enrollment was established for the target placement. Evidence covers **0/3 target barriers**. Keep the group closed.

**[Archive linkage]** The [offline comparison](od7-local-242/crosscheck.json) matched the §236 archive, checkpoint and Seal to §225 set 02. Three reader outputs for that set matched all three member and inventory bindings. The five other outputs matched none. Across 36 cases, 33 entries before and after each case yielded 2,376 matches. Each snapshot showed three root inodes on one visible device. Process admission in §226 failed with `s2_bootstrap_slot_mismatch`. The two §239 closed successes share all three Raft IDs with §236 and none with the §227 S2 candidate. Their checkpoint hashes differ from the §236 anchor. The 34 final §240 cases reference the exact §239 parent token, pin and claim but use 34 distinct registrations on scratch copies. This establishes fixture provenance only. [Chain and limitations](od7-local-242/README.md).

**[Witness evidence]** In §233 lost_prepare and lost_mirror the same pin occurred at history positions 1 and 4. We checked 13 snapshot hashes in each §233 archive and 102 entries in each §234 archive. The §234 repeat archive has the same digest as the original. In four of the 16 archived scenarios the SQLite frontier row was identical across the two images while accepted rows increased from zero to one. In lost_reply_restart there were two decisions, one acceptance and zero completions. A historical frontier alone cannot distinguish the spent opportunity. Require an independently protected tip covering every decision and a current read by original ID after restore. A simultaneous rollback of the service and its history was not performed. The local §239 DELETE/FULL configuration alone cannot establish power-loss durability across filesystems. [SQLite synchronous modes](https://www.sqlite.org/pragma.html#pragma_synchronous)

**[Deployment constraints]** The [operator schema](../../../../deploy/operator/hydracacheclusters.hydracache.io.crd.yaml#L46) requires a positive replica count. The [scale planner](../../../../crates/hydracache-operator/src/scale.rs#L165) refuses reductions below quorum and selects the desired count on observing zero. Ordinary scaling cannot serve as proof of sustained shutdown in this option. ReadWriteOnce does not revoke prior access. A successful controller unpublish may describe an already detached volume and carries no per-operation outcomes. These are interface limits, with no inference that this group runs on Kubernetes. [Kubernetes access modes](https://kubernetes.io/docs/concepts/storage/persistent-volumes/#access-modes) · [CSI v1.11.0](https://github.com/container-storage-interface/spec/blob/v1.11.0/spec.md#controllerunpublishvolume) · [Evidence matrix](od7-local-242/GUARANTEES.md).

**Disposition.** Request the [existing evidence](od7-local-242/EVIDENCE.md) for all paths, enforcement and independent restore. The condition for proposing a copy trial is unmet. [§243](od7-h3-fixture-and-h2-process-plan.md#od7-242-next) depends on actual service details. [Status](od7-pipeline-status.md#od7-status-242) · [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-242). Size and SHA-256 matched on NAS readback of 28 prior files across seven sections. No deployment, product changes, new experiments, cluster, workload, AX42, Reopen, GET, qualification, commit or push. Q4 remains `q4_departure_unproved`. P1 with data, I5, R10 and OD-7 remain open. ADR-0024, MAX_READ_WAIT = 500 ms, readiness every 750 ms, the latency budget, four adjacent A/A pairs within ±5%, fresh D1 and 64 MiB free reserve per volume remain unchanged.

<a id="od7-rv7"></a>
### RV7. Independent review of §216–242: the group-stop work is outside OD-7, and same-owner streaks explain most of the paced gap

Written on 2026-12-23 by a separate reviewing session, at the release owner's request. It ran no builds, tests or load and changed no code. The only new calculation is the read-only recount in RV7.4. Labels: **[measured]**, **[model]**, **[hypothesis]**, **[code]**. Proposals in RV7.6 are not owner decisions. The § numbering stays with the experiment agent.

#### RV7.1 Conclusions

1. §219–242 design a safe stop and recovery of a three-member group with data (3 → 0 → 3). The OD-7 contract does not ask for that. This work should leave the OD-7 critical path.
2. There is still no admissible L, R or I5 cell. The last latency series on AX42 is §177c (18 December). The last local IMap series is §201.
3. In the archived §175c series, GETs that did not follow another GET to the same follower have p99 of 974–991 µs, against 1,311–1,329 µs for all GETs. Streaks explain most of the paced gap. They do not explain all of it.
4. The P3 design of §217 is therefore the first service change to try. On these data it is unlikely to meet the budget alone.
5. A short AX42 reconnaissance can reuse the existing read preflight of §83. The 48-window plan of §216.4 is not needed for a first look.

#### RV7.2 What §216–242 delivered

| Sections | Content | Value for OD-7 |
|---|---|---|
| 216 | Answers to RV5 and RV6, corrected arithmetic, P1 plan | Useful |
| 217–218 | GET issuer with real time boundaries, controller replay, P3 design. No live GETs | Useful, P3 most of all |
| 219–220 | Analysis and design of a full coordinated stop | Clarifies the stop. Not an OD-7 input |
| 221 | Daemon shutdown could poll a finished task again and panic. Reproduced and fixed | A real defect fix, worth keeping on its own |
| 222–242 | Seal and Reopen codecs, custody journal, descriptor transfer, first-GET fencing, writer exclusion, witness requirements | None directly |

The conclusions of §239–242 look sound for the question they ask. A stopped process does not revoke a file descriptor it has already passed on, and a local ledger is not an independent witness.

#### RV7.3 Why 3 → 0 → 3 is not an OD-7 gate

- **Contract [code].** [latency-budget.json](latency-budget.json), the [runner](../../../../crates/xtask/src/imap_od7_run_075.rs) and the [evaluator](../../../../crates/xtask/src/imap_latency_budget_075.rs) contain no graceful stop, departure or shutdown condition.
- **Earlier practice [code].** The current AX42 fixture [preloads all 271 partitions](../../../../crates/hydracache-server/tests/support/imap_od7_ax42.rs#L1054), and its member processes are [killed when the test drops them](../../../../crates/hydracache-server/tests/hc2_daemon_process.rs#L182). This review did not re-read the frozen stand sources.
- **Origin.** The gate grew out of diagnostics: the cleanup caveat in §211.2, the [terminal rule](../../../../scripts/imap/od7-h4-prime/local214/primary214.py#L198) of §214, and Q4 and P6 in this reviewer's own RV6. In §218 the [controller](../../../../scripts/imap/od7-h4-prime/local218/controller218.py#L417) stops on it. Two different things were merged: every issued GET must have a known outcome, which a measurement needs, and members must leave gracefully, which it does not.
- **Release plan.** 0.75 does require a full-cluster restart with frozen RPO and RTO ([plan](../../../plans/V0_75_EXTENDED_IMAP_SURFACE_PLAN.md#L1946)). That is a separate fault test. No Seal, Reopen, custodian or external witness was found in that plan. Recovery on the same volumes after a forced stop was observed in §151 on an earlier fixture.
- **Cost.** The managed codec and its tests are about 13,000 lines of Rust. COMPAT gained ten custody rows. Two checks reached ordinary paths: [refusal of managed entries](../../../../crates/hydracache-cluster-raft/src/lib.rs#L2187) in Raft and [the assignment variable](../../../../crates/hydracache-server/src/main.rs#L25) at daemon start. All of it is uncommitted.

#### RV7.4 Recount: p99 with and without a same-owner streak

**Method.** Input: `01-inputs.zip` of the preserved §176 kit, SHA-256 `0ee949ef6a35d0b9739099bc5a21d926d7e54e31fc2d42ec2778ab1e34f7fc75`, groups `comparison-e-linux-1` and `-2`. Policy E, 128 B, 1,745 GET/s. Time runs from scheduled start to primary reply, with nearest rank ceil(0.99 n) in each arm. Position is the place of a GET in a run of consecutive planned GETs to one owner. An owner is idle when no earlier GET to it is unanswered at SDK start. The first row reproduces the four published values exactly.

| Population, p99 in µs **[measured, reviewer's recount]** | n per arm | 1A | 1B | 2A | 2B |
|---|---:|---:|---:|---:|---:|
| All GETs | 49,152 | 1,317.6 | 1,311.3 | 1,323.0 | 1,328.7 |
| Leader slot 2 | 16,328 | 594.9 | 598.0 | 599.0 | 599.2 |
| Followers, first in a run | 21,768 | 1,060.0 | 1,047.9 | 1,054.5 | 1,034.7 |
| Followers, second or later | 11,056 | 1,501.6 | 1,486.4 | 1,577.8 | 1,508.7 |
| Leader plus first-in-run followers | 38,096 | 990.6 | 983.5 | 982.3 | 973.7 |
| Leader plus followers with an idle owner | 37,814–37,866 | 973.5 | 969.7 | 964.5 | 958.9 |

This selects GETs from one run. It does not show what p99 would be if streaks were removed. The [§176 table](od7-local-176/tables/latencies.csv) agrees: outside the 750 ms windows, follower p99 rises with position from 989.5 to 1,161.7, 1,307.7, 1,464.1 and 1,624.9 µs.

| Order of owners at 1,745 GET/s, 128 B, nominal 200 µs | p99, µs | Against 877.71 µs |
|---|---:|---|
| Strict rotation, §104–105, reactors on CPUs 1/2/3 | 897–915 | +2% to +4% |
| Original order, without GETs that follow another to the same follower, §175c (this recount) | 974–991 | +11% to +13% |
| At most four in a row, §176h | 1,192–1,211 | +36% to +38% |
| Original order, §175c | 1,311–1,329 | +49% to +51% |

The limit of 877.71 µs is the historical §83 reference with the old RTT route, **not a verdict**. The first row comes from another campaign with a different key plan, map, QUICKACK trigger, fixture and build, so it is a reference point only. No section of this report was found that compares it with §175c.

**Reading [hypothesis].** The server handles one HC/2 stream [one request at a time](../../../../crates/hydracache-server/src/hc2.rs#L616). Along a follower streak, replies are 654–662 µs apart and starts 573 µs apart (§176.2), so each further GET waits longer. The rest of the gap sits on followers even without a streak. The 750 ms windows of §176.3 and the follower ReadIndex path are the open candidates there.

**What P3 could do [model].** With two GETs in progress, two arrivals span about 1,146 µs against about 655 µs of handling, so the queue should not grow at this rate. At 80% of the §83 saturation, about 2,792 GET/s, two arrivals span about 716 µs. The margin there is thin. A fresh ladder can change both numbers.

#### RV7.5 Corrections to earlier reviews

- **RV6, P3.** "Too small to close the gap" relied on the cap4 order alone. Cap4 only shortens long streaks, so it understates their effect. The narrower statement is that P3 is worth trying first and probably needs a second change.
- **RV6, Q4 and P6.** The review asked for shutdown evidence without separating a disposable diagnostic group from valuable data. That helped to open the 3 → 0 → 3 line.
- **This session's first reading.** It attributed almost the whole paced gap to streaks. The recount does not support that.

#### RV7.6 Proposals

Every item is **proposed**. V1, V2 and V4 change earlier owner decisions (§217 Q3 and Q4, §220, §242) and need explicit approval. The agent should answer each one as "agreed", "changed" or "rejected", with a reason, in its next numbered section.

| ID | Proposal | Limits |
|---|---|---|
| V1 | Take 3 → 0 → 3 off the OD-7 critical path. Do not choose storage or witness services for 0.75, and pause §243. Keep §220 and §242 as a basis for later work | No new series, models or formats on this topic |
| V2 | Limit Q4. Refusal stays for the product and for valuable data. A disposable group with synthetic data may be stopped by force once every issued GET has an outcome, none is outstanding, values match, and raw data are exported and verified | Record it as "forced end of a disposable group", never as proof of graceful departure |
| V3 | Prepare one short AX42 reconnaissance on [the existing read preflight](../../../../crates/hydracache-server/tests/support/imap_od7.rs#L221): owner GET 128 B, 200 µs, `inflight_1`, `util_50`, `util_80`, official order, policy E, S2, reactors on separate CPUs, plus one idle R9 window | L, budget, margin and verdict stay null. AX42 needs separate permission. State every difference from §83 first |
| V4 | Build P3 from the [§217 design](od7-local-217/P3.md) in a test build, off by default: window of two, own ReadIndex for each GET, replies in request order | Functional tests first: delayed first GET, same key, PUT between GETs, cancellation, stream loss, full queue. Measure only after V3 |
| V5 | Split the uncommitted work into small reviewable commits: §221 fix, QUICKACK, R9, diagnostics, and the managed code apart from the rest | Commit only on the owner's word |

V3 is small. Each §83 trial kept at most 3,932,160 bytes on ext4, and the nine cells had 90,000 GETs. The §216.4 plan reserves at least 12 GiB, while the persistent volume on AX42 had about 0.93 GB free in §176f. P1 as written would need its results on temporary storage.

#### RV7.7 How to use the V3 result

| Observation | Next step |
|---|---|
| Paced cells well above the reference, C1 near it | Measure P3 against the serial path at the same order and rate. The plan defers parallel GETs to 0.76, so the owner would have to reopen that |
| C1 clearly above it as well | Look for a fixed cost per request. The contract allows a fix or an accepted OD-7 revision ([on_miss](latency-budget.json#L117)) |
| All three near or below it | Prepare the admitted I5 with fresh D1 and R9 |
| Incomplete run or failed checks | Report raw data only. No replacement runs |

These are planning rules, not acceptance criteria.

#### RV7.8 Limits

The recount covers two E groups of §175c and not the A/A groups, §104–105 or §176h, whose values are quoted. Test results of §216–242 are quoted, not repeated. The budget, `MAX_READ_WAIT = 500 ms`, ADR-0024, the ±5% rule over four pairs, the 750 ms readiness period and the 64 MiB reserve stay unchanged. Q4, P1, I5, R10 and OD-7 remain open.

<a id="od7-rv7-response"></a>
### RV7 response. Disposable diagnostics and ordered owner reads

The owner superseded the previous sequencing after §242. This entry leaves RV7 and the numbered history intact. No §243 work, provider selection, live scout, benchmark or qualification was undertaken. [Current sequence](od7-h3-fixture-and-h2-process-plan.md#od7-rv7-results) · [Status](od7-pipeline-status.md#od7-status-rv7) · [Hypotheses](od7-hypothesis-verification-plan.md#od7-hypotheses-rv7).

| Item | Disposition | Reason and scope |
|---|---|---|
| V1 | Agreed | The [budget](latency-budget.json), [runner](../../../../crates/xtask/src/imap_od7_run_075.rs) and [evaluator](../../../../crates/xtask/src/imap_latency_budget_075.rs) have no graceful departure gate. The [full restart test](../../../plans/V0_75_EXTENDED_IMAP_SURFACE_PLAN.md#L1946) remains separate. Retain §§220 and 242 for future use. |
| V2 | Agreed within the owner's boundary | Q4 still refuses unsafe departure for the product and valuable data. Only a disposable synthetic group can record **forced end of a disposable group** after issue is closed, every issued GET has exactly one terminal outcome, none remains outstanding, values match and the raw export has been independently read back and verified. Missing evidence withholds permission. This proves neither graceful departure nor recovery. |
| V3 | Changed implementation, agreed scope | The [old FirstRead](../../../../crates/hydracache-server/tests/support/imap_od7.rs#L221) includes the old RTT route. [Default fixture creation](../../../../crates/hydracache-server/tests/hc2_daemon_process.rs#L713) does not pin S2/R11 and [Drop](../../../../crates/hydracache-server/tests/hc2_daemon_process.rs#L182) can kill live members on unwind. Prepared the [borrowed measurement body](../../../../crates/hydracache-server/tests/support/imap_od7_local189.rs#L732), [offline reader](../../../../scripts/imap/od7-h4-prime/rv7_preflight.py) and [pre-registration](od7-rv7-p3/V3.md). It is deliberately disconnected from live startup until process ownership is independent of test teardown. A separate owner command is required. |
| V4 | Agreed for functional work | [P3](../../../../crates/hydracache-server/src/hc2_p3.rs) can overlap the proof and lookup of B while A is held. Preserving output order still lets A delay B. There is no measured speedup. Measure only after V3 and a separate comparison decision. |
| V5 | Agreed | [Proposed slices](od7-rv7-p3/COMMITS.md) keep daemon completion, SDK E, R1, R9, instrumentation, V3, P3 and the deferred managed series independently reviewable. No staging, commit or push. |

#### Independent check of RV7.4–5

**[Measured from retained data]** Replayed the two local §176 E/Linux comparison timelines, 16 blocks of 12,288 GETs. Every count and rounded p99 in the six RV7.4 rows agrees. The input hashes in [the check record](od7-rv7-p3/checks.json) refer to those compressed CSV files. The original ZIP was not rehashed. Use scheduled start to primary reply and nearest rank separately in each arm. Reset planned runs at block boundaries. For overlap, sort by SDK start then ID and remove replies at or before that start. [Exact counts and ranks](od7-rv7-p3/recount.json) · [Calculation](od7-rv7-p3/recount.py.txt).

| E arm | All GETs, p99 µs | First follower GET in a run, p99 µs | Later follower GETs, p99 µs | Already outstanding to this owner on another partition at SDK start, count / 49,152 |
|---|---:|---:|---:|---:|
| 1A | 1,317.609 | 1,060.0 | 1,501.6 | 11,336 |
| 1B | 1,311.309 | 1,047.9 | 1,486.4 | 11,316 |
| 2A | 1,323.019 | 1,054.5 | 1,577.8 | 11,365 |
| 2B | 1,328.749 | 1,034.7 | 1,508.7 | 11,375 |

**[Hypothesis]** Change the headline inference. Repeated follower requests identify a high-latency population. Filtering it changes the population, so the resulting rank cannot quantify the fraction of the gap recoverable by concurrency. SDK overlap includes client-side queueing and does not prove that B reached the same server stream in time. §176h changed request order. Its 7.62–9.70% improvement at fixed load establishes neither a bound on P3 nor an answer for fresh utilization cells. A single-inflight request cannot overlap another. The old 877.710 µs reference uses capabilities and cannot adjudicate V3.

#### Local evidence and limits

**[Functional]** Only an explicitly equipped test member can activate a pair. The [normal constructor](../../../../crates/hydracache-server/src/hc2.rs#L167) has no window. The [route check](../../../../crates/hydracache-server/src/imap_hc2_route.rs#L221) restricts eligibility to compatible local owner GETs on distinct partitions and checks placement, tenant and scope again inside normal dispatch. Each GET uses its own existing ReadIndex path. The [test barrier](../../../../crates/hydracache-server/src/imap_owner_read.rs#L227) is after proof return, before the lane. The [single RPC test](../../../../crates/hydracache-server/src/hc2_p3_tests.rs#L387) observed different invocation IDs, B ready while A remained held, then correct replies A and B. Same key, same partition and intervening PUT serialize. Additional cases cover cancellation, lost stream, stale route, deadline while waiting, invalid generation, duplicate live ID, drain, output pressure and terminal error.

Rust 1.94.0 locked/offline passed 25/25 HC/2 tests including 13 P3, the same 13/13 with read tracing, and 14/14 contention tests. The default toolchain initially failed import resolution in the cluster testkit. Early P3 attempts failed before the fixture had a valid replica setup. The corrected fixture uses one local Raft voter and two logical replicas. It does not demonstrate multi-voter failover, memory limits under sustained traffic, or production readiness. No changes to the protocol, SDK or quorum rules.

**[Preparation]** Linux integration test compilation with both diagnostic features succeeded with `--no-run`. The reader accepted a deliberately isolated historical subset of §189 attempt 04 (one idle triplet, five ladder levels, 30,000 cell GETs), rejected the original interrupted campaign and rejected a loaded idle label, wrong value and missing completion. The selected files exercise the reader only. They are ineligible as a live V3 result or a V2 stop receipt.

Next, complete the V2 process boundary before arming FirstRead. Only after explicit authorization, collect one idle R9 window before preload, one fresh ladder and 10,000 owner GETs each at 128 B and 200 µs for inflight_1, util_50 and util_80 in the official order. Retain partial runs without replacements. Use RV7.7 only to choose the next investigation. L, release R, budget, margin and verdict remain null. P1, I5, R10 and OD-7 remain open. No change to ADR-0024, MAX_READ_WAIT of 500 ms, four A/A pairs within ±5%, readiness at 750 ms, the 64 MiB reserve or latency-budget.json.

<a id="od7-v3-consolidation"></a>
### Pre-V3 consolidation and local branch boundary

The owner authorized local commits after review and tests. The main development line keeps the SDK, bounded reads, R9/S2, daemon shutdown, diagnostics and the test-only P3 window. The separate `feature/managed-recovery-seal-reopen` line carries the managed codecs, supervision, closed entry, inspection, custody and descriptor handover. The managed tip at consolidation is `362378065d`. The common base of the two lines is `07fb983719`. The chronology in this report records both investigations. The code and format profiles for §§222–242 belong to the separate branch. No storage or witness selection is pending for 0.75. This is outside the numbered recovery sequence.

**Scope and preservation.** The pre-split backup covers all 7,115 tracked or non-ignored untracked files, verified against the source and read back individually. The ZIP SHA-256 is `232588305c1f07a7fb9b7900aead7cc17062beeaf5cf046ac983c4e5dfdee794`. Ignored build output and primary experiment directories remain local. The committed report retains the original Git baseline and resumes at §154. The intervening local history includes infrastructure details and stays in the full workspace copy and backup. Some links to raw evidence require the local archive. HEAD alone cannot reproduce those inputs.

**Tests and review.** Astra checked the split and repeated review after changes. Sol checked source dependencies and the scope of tests and portable evidence. The following counts are independent checks of candidate source trees with Rust 1.94.0 locked and offline, or Python offline replay. Repeats do not increase the number of unique scenarios.

| Slice | Evidence | Limitation |
|---|---|---|
| SDK and read path | 17 SDK and 3 transport tests. The value plane passed 31/31 serially and 31/31 on the same binary under the original two-thread setting. Contention passed 14/14 separately. Three Raft read-index unit tests passed. | The initial two-thread run had one DeadlineExceeded at the P1 independent GET. Its cause is unresolved. |
| R9 and shutdown | 6 RTT, 7 window, 6 daemon and 7 shutdown-budget tests passed. Standalone test executable compiled. | Ignored measurement paths were excluded. |
| Fixture | 10 xtask tests, 4 D1 allocator tests, 9 H3.4 checks after sealing the synthetic export. Python suites for §§188, 189, 211 and 217 passed 14, 21, 19 and 30 checks. | The initial unsealed replay lacked the manifest. An optional H3.4 background input was absent. Virtual and historical inputs only. |
| P3 | The refreshed HC/2 suite passed 25/25 before the timing correction. After the correction all 13 P3 tests passed with default features and in both serial and two-thread trace runs. | ID 4 had expired because three cases created their deadlines before the first fixture. Each ID 4 is now constructed after the first GET reaches its barrier. This does not explain an earlier unavailable response on setup PUT 2. |
| V3 | Linux integration test compiled with both diagnostic features. Verified reader imports and replayed the historical §189 subset, including negative controls. | No live authorization, measurement or stop permission. |
| Managed branch | 6 command tests, 10 snapshot tests, a golden-vector check, 5 gate tests and 5 capacity tests. 26 custody and descriptor cases and 2 refusal controls passed on isolated local data. | Rebuilt stale candidates and discarded zero-match filters as evidence. No live group transition, operator guarantee or recovery approval. |

[Portable check record](od7-v3-consolidation.json) · [Current plan](od7-h3-fixture-and-h2-process-plan.md#od7-v3-consolidation-plan) · [Pipeline](od7-pipeline-status.md#od7-v3-consolidation-status). Next, prove independent process ownership through failure of FirstRead and verified export before allowing a disposable forced end under V2. V3 still requires a separate instruction. No new performance result. OD-7 remains open.

<a id="od7-v2-supervision"></a>
### V2. Independent ownership and export checks before V3

**Local scope.** The [supervisor](../../../../scripts/imap/od7-h4-prime/rv7_supervisor.py) owns three Linux children and retains a pidfd per slot. The measurer is a separate child without the member handles. Only an explicitly disposable synthetic session can enter this path. The parent records each step in a new, synchronized journal. A nonzero, interrupted or unavailable wait status leaves Q4 in force, even if a complete export is already present. The old measurement entry point, product shutdown and valuable data rules are unchanged.

**What permits a signal.** The [reader](../../../../scripts/imap/od7-h4-prime/rv7_v2_export.py) binds the run, registration, three PIDs and independent observer input to a closed issue stream. It checks ordered R9 and preload boundaries, four group snapshots, each phase and ID, reserve, no foreign issuance and zero remaining work. It compares a pinned public inventory with the source and a separate copy by relative path, length and SHA-256, rejects shared file identities and replays the copy through the [existing reader](../../../../scripts/imap/od7-h4-prime/rv7_preflight.py). A final file check follows the authorization journal write. Only then may the owner signal its children. Each outcome is recorded separately. A failure during termination stops further attempts and may leave a partially ended group. A forced end of a disposable group proves neither graceful departure nor recovery.

**Results.** [Local evidence and exact command](od7-v2-checks.json) cover 20 supervisor, 21 inventory and replay, and 12 integration cases in Linux WSL. All 53 passed without skips. The positive integration case checked 76 files, 10,002 idle probes and 80,000 historical GETs across five ladder levels and three read cells. The 28 util_50 and 3 util_80 completions in drain count as terminal. All three inert children were signalled once. Each of the 11 negative integration cases left all three alive with zero supervisor signals before test cleanup. Removing one reap from both copies and rebuilding the inventory failed semantic replay. A separate control removed a file immediately after the authorization record was synced and blocked the first signal.

**Review and limits.** The initial wait implementation could turn a lost exit status into success. The regression with automatic child reaping now fails closed through waitpid. Review also tightened concurrent finish, voter identity, status ordering and independence of the copies. The [test projection](../../../../scripts/imap/od7-h4-prime/test_rv7_v2_export.py) selects data from interrupted §189 attempt 04. PID bindings, dashboard indices, owner events and preload times are simulated. The source archive remains interrupted. There was no live group, new GET, AX42 run, qualification or budget decision.

**Next.** Follow the [integration plan](od7-h3-fixture-and-h2-process-plan.md#od7-v2-plan) and [status](od7-pipeline-status.md#od7-v2-status). Bind FirstRead to an external owner before the first spawn and obtain independent observations from actual admission, completion and export. The current module trusts its caller for that evidence and requires the owner to remain alive on Q4. The exercise does not cover loss of the owner, physical isolation, real placement or durable storage. Keep the live route disconnected until separate acceptance and owner authorization. P3 timing follows V3. OD-7 remains open.

<a id="od7-v3-firstread"></a>
### V2 and FirstRead. Offline integration and V3 launch preparation

**Decision, 23 December 2026.** Accepted for offline preparation after implementation, fault controls and independent review. Live admission remains with the owner. No member, workload, remote run or qualification was started. There is no new p99 or budget decision.

**Ownership and admission.** The [Linux owner](../../../../scripts/imap/od7-h4-prime/rv7_v3.py) asks the [isolated Rust preparation test](../../../../crates/hydracache-server/tests/support/od7_v3_entry.rs) for a private plan. Only the owner may launch and retain the three children with pidfds. It publishes the S2 roster with PID, parent and start ticks. [FirstRead](../../../../crates/hydracache-server/tests/hc2_daemon_process.rs) selects the supervised branch before legacy startup and borrows the clients. The [join checks](../../../../crates/hydracache-server/tests/support/od7_grid189.rs) bind native S2 marks, campaign slot, executable, registration, listener and reactor task. The first preparation used the historical startup barrier. Review caught this before any launch. The replacement uses native S2 with standalone R9 and rejects mixed controls. Reactor selection uses the attested TID because a blocking helper can share its name.

**Evidence.** A [private channel](../../../../crates/hydracache-server/tests/support/imap_od7_rv7_receipts.rs) carries ordered status, preload, issue, terminal, close and drain events. The [receiver](../../../../scripts/imap/od7-h4-prime/rv7_firstread.py) checks peer credentials, membership and every phase against the raw ledger. The owner checks all three registered commands and replays idle R9 before acknowledging the boundary that permits the first PUT. The [observer](../../../../scripts/imap/od7-h4-prime/rv7_observer.py) reconciles per-slot SDK and service counters, including a second closed-client observation after readback. A stop marker revokes new admissions. A failed transfer preserves partial observations. V2 checks the original public set, independent copy and manifest, reopens both trees after journal sync and checks file identities and metadata again after the last counter sample. These checks reduce the observation gap and do not provide an atomic filesystem or traffic fence. Q4 retains the supervisor and any remaining members for operator review. Only a fully verified disposable synthetic group is eligible for forced termination.

**Local results.** [Check record and input hashes](od7-v3-firstread-checks.json). Rust 1.94.0 compiled the test target with default features and with both diagnostics enabled. Ten isolated Rust checks passed. The separate preparation test produced three commands and a private plan with mode 0600. It started zero members. All three injected legacy command variants were refused. Automatic review blocked the legacy preflight invocation because it could start members. That entry was not executed. Four grid reader tests passed, including digest substitution and mixed historical and standalone commands. All 83 Linux Python checks passed without skips.

| FirstRead simulator case | Observation before test cleanup | Supervisor signals |
|---|---|---:|
| Complete | 19 channel barriers, 76 public files, 60,191,946 bytes in this projection, verified close and drain | 3 |
| Invalid idle clock bridge | Refused before preload | 0 |
| Measurer disappeared | Truncated stream retained | 0 |
| Interrupted copy | Export incomplete | 0 |
| Late foreign operation | Slot 0 direct count changed from 27,608 to 27,609. Both samples retained | 0 |

All four refusals left the three inert children alive. Separate deletion controls removed a file during the last source or counter check. Both blocked the first signal. Early failures exposed missing nested copy directories and an overly strict test assumption about EOF after cancellation. The corrected cancellation control accepts either EOF or reset only with no further events. The original interrupted §189 attempt 04 remains unchanged. Its selected records represent 80,000 historical GETs and one idle window. The event stream, status additions, metrics, placement and network observations in the simulator were synthetic. Rust socket tests and Python replay exercised their respective sides separately.

**Next.** Follow the [launch plan](od7-h3-fixture-and-h2-process-plan.md#od7-v3-firstread-plan), [hypotheses](od7-hypothesis-verification-plan.md#od7-v3-firstread-hypotheses) and [pipeline](od7-pipeline-status.md#od7-v3-firstread-status). A fresh release build and provenance record, real isolation, CPU availability, storage headroom, election, service counters, two-second barrier acknowledgements and timing overhead still need confirmation under separate admission. The controller checks hashes against the supplied declaration. It cannot certify build provenance or operator permission. The initial storage allowances are estimates, and the 64 MiB reserve still applies on every device. One 128-byte V3 pass cannot establish I5, R10, P3 performance, safe product shutdown or recovery. OD-7 stays open.
