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
