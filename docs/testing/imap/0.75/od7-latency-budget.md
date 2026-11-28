# OD-7 member-mode latency budget

OD-7 sets how slow the distributed member path may be compared with the local path. The
contract is [`latency-budget.json`](latency-budget.json). This page describes what the code
in `crates/xtask` does with it.

## Status

| Item | State |
| --- | --- |
| Coefficients | Accepted by the release owner on 2026-11-28 |
| Closure | `open` |
| Single-host measurement | Not run |
| Multi-host measurement | Not run |
| Contract validation and canaries | Implemented in `imap-contract-check` |
| Report evaluation | Implemented: `imap-latency-budget-evaluate` |
| fsync probe | Implemented: `imap-fsync-probe` |
| RTT probe over the cluster transport | Not implemented |
| Three-member load runner that writes the report | Not implemented |

The runner and the RTT probe are needed before the skeleton checkpoint can run.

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

```powershell
cargo xtask imap-latency-budget-evaluate --release 0.75 --report <report.json> --output <verdict.json>
```

The command rejects the report, and evaluates nothing, when:

- the contract is invalid or the budget is not `accepted`;
- the journal is not persistent or tmpfs was used;
- a `single_host` report does not have exactly one run at each emulated RTT of 200, 500
  and 1000 us, or a `multi_host` report does not have exactly one run without emulation;
- a run lacks RTT p99 from 10,000 samples under `idle` and `under_load`, fsync p99 from
  10,000 samples of 4096 bytes, or a local p99;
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
  "storage": {"journal": "persistent", "tmpfs": false},
  "runs": [
    {
      "emulated_rtt_us": 200,
      "rtt": {"p99_us": 210.0, "samples": 10000, "conditions": ["idle", "under_load"]},
      "fsync": {"p99_us": 900.0, "samples": 10000, "payload_bytes": 4096},
      "local_p99_us": 2.6,
      "cells": [
        {"family": "write", "endpoint": "owner", "load_point": "util_50",
         "payload_bytes": 128, "samples": 10000, "member_p99_us": 4100.0,
         "raft_wait_p99_us": 1300.0}
      ]
    }
  ]
}
```

`raft_wait_p99_us` is optional. It is the time between the backup journal flush and the Raft
certificate commit.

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
