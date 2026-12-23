# OD-7 member-mode latency budget

OD-7 sets how slow the distributed member path may be compared with the local path. The
contract is [`latency-budget.json`](latency-budget.json). This page describes what the code
in `crates/xtask` and the `od7_member_latency_run` scenario do with it.

## Status

| Item | State |
| --- | --- |
| Coefficients | Accepted by the release owner on 2026-11-28 |
| Closure | `open` |
| Single-host measurement | Not run on AX42 |
| Multi-host measurement | Not run; no multi-host launcher exists |
| Contract validation and canaries | Implemented in `imap-contract-check` |
| Report evaluation | Implemented: `imap-latency-budget-evaluate` |
| fsync probe | Implemented: `imap-fsync-probe` |
| RTT probe over the cluster transport | Implemented in the scenario |
| Three-member single-host runner | Implemented: `imap-od7-run` |
| Single-host RTT emulation | Implemented: `scripts/imap/od7-netem.sh`, not yet exercised on Linux |
| `raft_wait_p99_us` attribution | Not implemented; the write group-commit remedy cannot be admitted until it is |

## Open modelling question for the multi-host stage

The budget counts round trips between members. On separate hosts the client also crosses the
network once to reach a member, and the formula has no term for that hop. The single-host stage
is not affected: netem delays only the cluster ports, so the client hop stays on loopback. The
release owner must decide before the multi-host stage whether to add a client RTT term or to
subtract a measured client RTT from each cell. Until then the multi-host stage would fail
conservatively.

## Budget

For each cell:

```text
member_p99 <= k * local_p99 + n * rtt_p99 + f * fsync_p99 + c_us
```

`n` is `n_owner` for a request sent to the partition owner and `n_non_owner` for a request
sent to another member. The two differ by exactly one forwarded hop.

| Family | Operations | k | n owner | n non-owner | f | c | Reference ceiling |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `read` | `get` | 1 | 2 | 3 | 0 | 300 us | 2 ms |
| `write` | `put`, `delete` | 1 | 3 | 4 | 4 | 500 us | 10 ms |
| `conditional` | `compare_and_set`, `remove_if_value` | 1 | 3 | 4 | 4 | 500 us | 10 ms |
| `bulk_group` | `batch` of 16 items over at most 8 partitions | 1 | 3 | 4 | 4 | 1 ms | 15 ms |

- `k = 1`: the local p99 is a floor. D1 separately protects the local path from regression.
- `f = 4` for mutations: the owner journal, the backup journal, the Raft log on the leader
  and the Raft log on a follower flush one after another. The networked member uses
  `SledRaftLogStore`, whose `must_sync()` is `true`.
- `c` covers TLS, framing and scheduling. It was fixed before any measurement and is not
  derived from one.
- A reference ceiling is not a release gate. A cell above its ceiling still passes if it is
  within the budget, but the family is listed in `claims_withheld` and cannot be used in a
  product latency claim.

The cells are every combination of family, endpoint (`owner`, `non_owner`), load point
(`inflight_1`, `util_50`, `util_80`) and payload (128 B, 4 KiB): 48 cells per run. Keys are
uniform over the 271 partitions with seed 75007. Saturation for the `util_*` points is
measured on the same stand in the same run.

## Contract rules enforced by `imap-contract-check`

The check fails when:

- a family, load point, payload, endpoint split or the fsync or constant term is missing;
- `k` is not 1, `n_non_owner` is not `n_owner + 1`, `n_owner` is 0, a read budgets a flush,
  or a mutation does not budget four flushes;
- tmpfs is admitted, or the single-host emulation is not `tc_netem` at 200, 500 and 1000 us;
- the write group-commit remedy is missing or does not forbid relaxing coefficients;
- ceilings are anything other than `claim_withheld`;
- a measurement is recorded while the budget is only `proposed`;
- `accepted` lacks `accepted_by` or a `YYYY-MM-DD` date;
- `closure` is `accepted_single_host` without a passed single-host measurement, or
  `accepted_multi_host` without both measurements passed.

`closure_admits` exposes the stages to other gates. The skeleton checkpoint needs
`accepted_single_host` or later. W11 internal cells and the release need
`accepted_multi_host`.

## Evaluating a report

The standalone command replays budget arithmetic on an archived report.
New measurement admission goes through `imap-od7-run`, which verifies the raw
fixture evidence before constructing a report. A passing historical calculation
does not attest the origin or completeness of the archived evidence.

```powershell
cargo xtask imap-latency-budget-evaluate --release 0.75 --historical --report <report.json> --output <verdict.json>
```

The command rejects the report, and evaluates nothing, when:

- the contract is invalid or the budget is not `accepted`;
- the journal is not persistent or tmpfs was used;
- a `single_host` report does not have exactly one run at each emulated RTT of 200, 500
  and 1000 us, or a `multi_host` report does not have exactly one run without emulation;
- a run lacks RTT p99 from 10,000 samples under `idle` and `under_load`, fsync p99 from
  10,000 samples of 4096 bytes, or a local p99;
- `local_baseline_source` is empty;
- a run lacks an under-load RTT p99 from 10,000 samples;
- a cell is missing, repeated or unknown, or has fewer than 10,000 samples.

Otherwise it writes a verdict with the budget, measured p99 and result for every cell. The
command exits with an error when any cell misses its budget.

`write_group_commit_remedy_admitted` is `true` only when every missed cell is a `write` cell
at `util_50` or `util_80` and its `raft_wait_p99_us` is at least half of its p99. In that
case the only admitted fix is grouping partition certificates into one Raft commit with
unchanged single-key semantics. Relaxing a coefficient is not a fix.

Report format (`report_version` 1):

```json
{
  "release": "0.75",
  "report_version": 1,
  "host_layout": "single_host",
  "source_commit": "<commit>",
  "local_baseline_source": "<D1 receipt>",
  "storage": {"journal": "persistent", "tmpfs": false, "fs_type": "ext4"},
  "runs": [
    {
      "emulated_rtt_us": 200,
      "rtt": {"p99_us": 210.0, "p50_us": 204.0, "samples": 10000,
              "under_load_p99_us": 260.0, "under_load_samples": 10000,
              "conditions": ["idle", "under_load"]},
      "fsync": {"p99_us": 900.0, "samples": 10000, "payload_bytes": 4096},
      "local_p99_us": 2.6,
      "cells": [
        {"family": "write", "endpoint": "owner", "load_point": "util_50",
         "payload_bytes": 128, "samples": 10000, "member_p99_us": 4100.0,
         "saturation_ops_per_sec": 2100.0, "saturation_concurrency": 8,
         "offered_ops_per_sec": 1050.0}
      ]
    }
  ]
}
```

The budget uses the idle RTT p99. The under-load RTT is recorded but is not a budget input,
because it includes queueing inside the members.

`raft_wait_p99_us` is optional. It is the time between the backup journal flush and the Raft
certificate commit. The runner does not record it yet, so a write miss cannot admit the
group-commit remedy.

## Running the measurement

```powershell
cargo xtask imap-od7-run --release 0.75 --output <new-dir> --local-p99-us <us> --local-baseline <D1 receipt> --emulated-rtt-us 200,500,1000 --netem-hook scripts/imap/od7-netem.sh
```

The command:

1. requires a clean commit and creates the output directory, which must not exist;
2. on Linux, reads `/proc/self/mountinfo` and refuses a directory on `tmpfs` or `ramfs`; on
   other systems it records `journal: unverified`, which the evaluator rejects;
3. for each emulated RTT, runs `cargo test --release` of the `od7_member_latency_run`
   scenario in `hc2_daemon_process` with the run directory in `HYDRACACHE_OD7_RUN_DIR`;
4. after each scenario run, runs the fsync probe in that run directory, the same volume as the
   member journals;
5. writes `report.json`, evaluates it and writes `verdict.json`, or `evaluation-error.txt`
   when the report is not admitted. It exits with an error on a miss or a rejected report.

Without `--emulated-rtt-us` it does one unemulated run. That report is never admitted for a
single-host verdict; use it only as a smoke check. `--samples` lowers the sample count for the
same purpose.

The scenario:

- starts three member daemons with the distributed HC/2 profile, RF=2, TLS and durable storage
  under the run directory;
- builds key pools from rendezvous placement: for each member, one key in each partition it
  owns (at most 128) and eight bulk groups of two keys in each of eight owned partitions;
- applies the netem hook to the three cluster ports when an emulated RTT is set, and clears it
  when the run ends, including on failure;
- measures RTT with 32 warm-up requests per member, then `--samples` authenticated
  `GET /cluster/management/capabilities` requests over the cluster transport, round robin
  over the members. With emulation, it fails if the idle p50 is below 90% of the emulated
  RTT;
- for each family, endpoint and payload, finds saturation: a closed loop at concurrency 1, 2,
  4, 8, 16 and 32 that stops at the first level with a refused request or less than 5% more
  throughput. Saturation is the best refusal-free throughput, recorded with its concurrency.
  A refusal at concurrency 1 fails the run. A request that fails during the search leaves its
  key out of the pool, because its outcome is unknown;
- then measures the `inflight_1` cell with one request in flight, and `util_50` and `util_80`
  paced at that share of saturation. Paced latency counts from the scheduled send time. A
  cell fails when more than 1024 requests are in flight;
- stops the run at the first refused request in a measured cell, or at a refusal with one
  request in flight during the saturation search. It then writes the cells measured so far,
  the idle RTT and the failure (family, endpoint, payload, phase, saturation and error) to
  `run.json`, and `imap-od7-run` copies them to `failure.json` in the output directory. Such
  a run never enters a report;
- measures RTT again while owner writes of 128 bytes run at `util_50`.

Request mix per family:

| Family | Requests |
| --- | --- |
| `read` | `get` of a preloaded key |
| `write` | `delete` of a present key or `put` of an absent key, so every write changes state |
| `conditional` | `compare_and_set` to a new value; every fourth request is `remove_if_value`, followed by an unmeasured restoring `put` that adds load beyond the labelled rate |
| `bulk_group` | `batch` of 16 puts over 8 owned partitions |

A request goes to the owner's endpoint for `owner` cells and to the next member's endpoint for
`non_owner` cells. Owners rotate per request. Each in-flight mutation holds its own key, so no
measured request races another. Any client error, unapplied mutation or missing preloaded value
fails the run; nothing is retried.

`od7-netem.sh apply <delay_us> <ports>` installs a `prio` root qdisc on `lo` with a `netem`
band and `u32` filters on the source and destination port of each cluster port. Each direction
is delayed by half the emulated RTT. It refuses to replace a root qdisc it did not create, and
`clear` removes only its own. It needs `CAP_NET_ADMIN` and uses `sudo -n` when not root.

## Measuring fsync

```powershell
cargo xtask imap-fsync-probe --dir <journal-dir> --samples 10000 --payload-bytes 4096 --output <fsync.json>
```

The probe creates `od7-fsync-probe.bin` in the directory and refuses to start if that file
exists. It appends one record per sample, calls `File::sync_data` after each append and
times each pair. It then removes the file and reports nearest-rank p50 and p99 and the
maximum, in microseconds. The probe cannot detect tmpfs; run it on the journal volume
that the members use.

## Stages

1. **`accepted_single_host`**: AX42 with a persistent journal and `tc netem` at 200, 500 and
   1000 us RTT. It unblocks the skeleton checkpoint and widening of the operation set.
2. **`accepted_multi_host`**: three server hosts and a separate load-generator host, with the
   same coefficients. It is required for W11 S2 and the release.
