# H6 ReadIndex replay

Run this script on a retained §156 fixture with at least one marked owner GET block. Pass the directories containing the fixture JSON and diagnostic captures from the same run.

```powershell
python -B scripts/imap/od7-h56/h6/replay.py --fixture <fixture> --diag <diag> --out <new-output-directory>
python -B scripts/imap/od7-h56/h6/summarize.py --replay <output-from-replay> --out <new-cohort-directory> --expected-requests 49152 --fixture <fixture>
python -B scripts/imap/od7-h56/h6/verify_frozen.py --build <frozen-build-export> --attempt <attempt-export-data> --replay <output-from-replay> --out <new-proof.json>
python -B -m unittest discover -s scripts/imap/od7-h56/h6 -v
```

The Linux daemon emits one `h6-<PID>.tsv` when `od7-read-trace`, the daemon process-test and AX42 controls, and `OD7_156_DIR` are all active. The first marked block opens the file. Files are flushed before the existing OFF acknowledgement. The capture uses the same process-relative `Instant` origin as H4. Header identity is PID, Raft node ID, boot ID and Linux time namespace. Clock rows bracket the origin and each marked block using `CLOCK_MONOTONIC`. Rows carry the ON epoch, event, context, Linux TID and stage fields. The terminal receipt contains the OFF epoch, recorded rows and drops.

The replay uses `run.json`, `plan.json`, `block-*.json`, `h4-gate-*.json` and `window-*-measurement.json` from the same run. It joins requests by fixture run, arm, block, physical slot, connection generation, correlation and exact ReadIndex context. The fixture run digest identifies the pairing record when combining runs. Each decisive ACK is joined by leader PID and ACK sequence, with its source, wire term and exact triggering context. A single heartbeat ACK can release older contexts. A missing decisive ACK leaves the path unresolved. The original source timestamps and witnesses are retained.

Owner timelines include waiting, Ready, local metadata application, proof publication and resumption, value-prefix verification, lookup and return. Health rows retain the probe start, observation end, readiness sample timestamp from `IMapOps::publish`, completion of that call, epoch and reason. Age is evaluated against the current published sample at the request event, with a separate same-epoch indicator and the existing 3 s freshness threshold. Samples racing with a publication or missing from capture are reported explicitly. Health overlap uses the calibrated clock bounds for a remote leader.

The HTTP submission and decoded envelope bound an application transport interval. The raw socket readiness, first read, returning epoll invocation, I/O waker, first I/O poll, oneshot wake and independent request-frame readiness appear under `unobserved`. Successor matching requires an unambiguous later poll in the same block and generation. Matching the previous dispatch gives a signed causal bound from request poll to dispatch completion.

Exit status 0 means the supplied marked blocks joined. Exit status 1 reports unresolved ID paths. Exit status 2 reports invalid inputs or an incompatible clock and writes the reason and any clock witnesses to `summary.json`.

Pass `--gzip` to the replay for a compressed per-ID ledger. The cohort tool selects arm B by default and requires full coverage of that arm. Its tail starts strictly after the nearest-rank schedule-to-reply p99, with block and ID breaking ties. For every tail ID, the five nearest available control IDs come from the inclusive middle 40th–60th percentile window ranked within the same physical owner and block. The output retains those IDs and reports excess and readiness overlaps by physical slot. The 877 and 888 µs sensitivity each retains the full arm denominator. It reports both sides of the ±50 µs band and replaces one measured interval at a time for requests at or above the lower band edge on either schedule clock. This historical comparison uses the full marked arm's middle 40th–60th percentile window, with the same block and owner restriction on eligible donors. Bounds include clock uncertainty. The resulting counts describe a fixed-trace sensitivity across the retained requests.

For archived evidence, the frozen-build verifier checks the source, build, daemon and raw capture receipts before verifying the latest possible event in each measured GET path. Each joined path must finish before the fixture drain and OFF request. The verifier retains the nearest boundary witness and counts unknown health probe endings.

With `--fixture`, the cohort report also includes native observer-off and observer-on p99 by physical owner. It validates route identity and successful GET outcomes against the frozen plan before comparing schedule and SDK clocks.
