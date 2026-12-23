# Independent offline checks for the local H4′ runs

The historical control reads the original compressed transfers. It verifies both E/Linux traversals for SDK, server and combined observation. It also checks the 27 initial placements and the four retained server volume measurements.

```powershell
$reader = 'scripts/imap/od7-h4-prime/repeat/local/audit'
$stage = 'target/od7-pipeline-075/section-162'
$old = 'target/od7-pipeline-075/section-161'
python -B -X utf8 "$reader/historical.py" $old "$stage/tester/historical-new.json"
python -B -X utf8 "$reader/local_audit.py" "$stage/runs/example.tar.gz" --result "$stage/tester/example-audit.json"
python -B -X utf8 "$reader/compare.py" "$stage/tester/legacy-audit.json" "$stage/tester/buffered-audit.json" --result "$stage/tester/like-arms.json"
python -B -X utf8 "$reader/historical_schedule.py" "$stage/runs/example.tar.gz" $old --result "$stage/tester/example-schedule.json"
python -B -X utf8 "$reader/partial_stop.py" "$stage/runs/example-stopped.tar.gz" --result "$stage/tester/example-partial.json"
python -B -X utf8 "$reader/campaign_audit.py" $stage $old "$stage/tester/matrix-audit-new"
```

The example requires local archives and a directory for the new result. All output paths are created exclusively, so a replay needs a fresh result name. The reader verifies each archive member hash. Successful GET trials must retain the registered leader, owner pairs and roles at preload and every block boundary, the original workload and timing, each GET ID and clock, the mask and server event coverage, the CPU process identities and the source-to-export mapping.

A marked window consumes exactly the per-member TSV byte range in its receipt. Before reproducing native filtering, the reader counts every TSV row, including event types excluded from the native export. It joins required events by owner slot, connection generation, correlation and ReadIndex context. The buffer must have no sticky fault. Short trials report p99 and CPU descriptively. A full measurement can return `not_admitted` after a valid replay. A technical stop or invalid evidence exits with code 2 and remains in the output.

The pair comparator requires matching full registered workload plans, mask, lengths, order and map. It returns both like-arm comparisons using legacy as the baseline. For each of six nearest-rank p99 it evaluates the exact ±5% test. It records CPU ticks separately and applies the 20% upper bound with the 32-tick margin on both sides. Pair results remain local diagnostics.

The schedule checker independently reproduces both hashes from the same raw slot list and the corresponding historical and local dispatch records. Its output names the changed fields. The partial stop checker reports successful, issued, released and reaped counts alongside SDK coverage in each attempted block. The matrix reader is intended for use after measurement. It verifies the recorded roster and assembles eligible like-arm comparisons while keeping all technical stops and unissued positions visible.

Run the archive and event mutations with `python -B -m unittest discover -s "$reader" -p 'test_*.py' -v`. The workspace's `tester` directory can be used as `TMP` and `TEMP` if sandboxed Python cannot create temporary files in its default directory.
