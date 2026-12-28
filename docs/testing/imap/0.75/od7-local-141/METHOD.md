# Measurement method and limits

## H1 and H2

The named tests are deterministic interleavings. P1 holds the owner after applying the batch and before completion of its flush. P2 holds a proven read across the return of a backup ACK. P3 holds one proven read while another enters. The clients are independently connected and counted by the listener. The fixture uses one Raft voter, three members and one synchronous backup in process. Timing watchdogs detect a deadlock, never decide which execution arrived first.

Two stored images must match the mutation certificate before success. The pending image is invisible before certification. Queue admission consumes the original deadline. A stale proof or read expiry must lead to zero lookups. The promotion case checks the actual old and new scoped operation IDs. Cancellation may release a reservation but cannot release a different holder. The system keeps exclusion through flush and the callbacks run under the original Raft authority checks.

Two additional controls close and reopen both on-disk journals after cancelling a queued proposal, retry delivery before and after certification, and independently inject changed local bytes or a changed Raft predecessor. Neither fault may authorize an old proposal. The in-memory metadata runtime survives journal reopen. The separate child-exit test addresses abrupt termination at install and flush.

No process-failure frequency or physical latency can be inferred. No full cluster campaign ran. The verified source overlays include historical work already present in the worktree.

## H3

Use test-only schema version 1. The files are generated with an explicit destination. Each must be an ordinary UTF-8 file. Times with suffix ns are nanoseconds on the paused local clock. The SDK adapter returns scripted values and advances that clock. No source file, certificate or token is copied into the rows.

| File | Meaning |
| --- | --- |
| schedule.jsonl | Eight contiguous 10,000-ID runs for logical operations over four families and two routes, from seed 75007. Count (family, route, id) once. Owner/client are zero-based, from three synthetic members in fixed order. The keys and partitions arrays are in the order sent. A restoring PUT is recorded on its parent, excluded from the logical count. Visits count items. The schedule uses one operation at a time, 128-byte payloads, and excludes preload. |
| ledger.jsonl | Independent virtual owner GET control, 10,000 IDs, 100 calls/s. Clock order is scheduled, released after permit, SDK operation entry, completion. SDK entry is the start of the operation wrapper, not a TCP timestamp. The control allows one 3 ms completion per 10 ms slot. It does not exercise saturation. |
| cell.json | Aggregate for that ledger. Sort completion minus scheduled in nanoseconds, take one-based rank 9,900 and divide by 1,000. The 200/s reference is a test input. |
| partial.json | Separate failure control. One completed synthetic util_50 cell, failed util_80, null RTT. This is intentionally not an accepted run. Do not join this file to the paced ledger. |

The tests also exercise generator limits, pool exhaustion, phase-specific delays, malformed batch replies and the authenticated in-process capabilities response. The reader validates the schedule structure and stable key/partition and partition/owner mapping. It does not independently implement the partition hash. The Rust controls drive the actual placement, workload selection and SDK. The strict one-cell reader is a local audit oracle, not the release evaluator.

Every local conclusion, including underdetermined behavior, is in §§141–143. A real release measurement still needs an agreed chargeable boundary, a partition-uniform schedule, full batch evidence, an exact RTT probe, achieved rates and refusal retention. Keep every failure separate from the next attempt.
