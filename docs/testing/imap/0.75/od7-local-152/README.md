# §152 local H2 evidence

Each source-09 diagnostic run used three separate loopback daemons and RF=2. The matrix covered both owner roles. The extension exercised the stale-read and policy boundaries. The two additional authority cohorts repeated four authority changes on fresh clusters. The ordinary-binary control ran separately under §151. [§152 decision](../od7-read-refusal-analysis.md#h2-local-acceptance), [§151 kit](../od7-local-151/README.md)

| Archive | Verified contents |
| --- | --- |
| Developer 09 | 286 original files, including its four stage receipts, plus the archive index |
| Independent tester 09 | 286 original files, including its four stage receipts, plus the archive index |
| Shared source 09 | 27 frozen source files, the source manifest, the exact recorded runner command, `New-H2StageReceipts.ps1`, and the archive index |

[Developer evidence](h2-developer-09.zip), [independent evidence](h2-tester-09.zip), [source snapshot](source-09.zip), [SHA-256 manifest](SHA256SUMS)

The three ZIP files preserve the accepted transport package byte for byte. The extractors check the archive listing and entry types before writing. The transport record retains all eight receipt hashes, the single shared source manifest, and the two binary hashes. Appending one line feed to `release.log` in each extracted copy caused the pinned stage verifier to reject it. [Transport verification](checks/transport.json)

## Replay offline

Keep the [§151 kit](../od7-local-151/README.md) beside this directory, or pass its location with `--plain-kit`. Use Python 3.10 or later. Run from this directory. The script uses the standard library, makes temporary working copies for controls, and verifies both package manifests before opening the evidence.

```text
python -B replay.py
```

The script runs the full §5 analyzer, the independent raw audit and semantic negative controls, and all 54 frozen Python regressions against each diagnostic archive. It also recomputes both ordinary-binary runs under §151. Results are compared to the archived independent outputs. The comparison uses the final path component for the relative authority cohort labels so the extraction location can change. Each run must yield `section_5.status=verified`, an empty `unverified` list, and 12 semantic control outcomes comprising 11 `rejected` and one `not_proven`. The two §151 replays must each reject eight modified histories. [Analyzer](independent/run-09/frozen/od7_verify_h2.py), [54 regressions](independent/run-09/frozen/test_od7_verify_h2.py), [raw audit](independent/run-09/audit_09.py), [semantic controls](independent/run-09/negative_09.py)

To run the full diagnostic analyzer on a single bundle directly, use a fresh extraction directory.

```text
python -B pack_h2.py verify --archive h2-developer-09.zip --extract developer-copy --analyzer independent/run-09/frozen/od7_verify_h2.py
python -B independent/run-09/frozen/od7_verify_h2.py developer-copy/run/release --authority-repeat developer-copy/run/authority-b --authority-repeat developer-copy/run/authority-c --extension developer-copy/run/extension --stage-receipts developer-copy/run/stage-receipts
```

For the tester bundle use `h2-tester-09.zip` and a separate extraction directory. The runtime logs for the two release entry points, the two authority cohorts and the Rust checks are inside each ZIP. The frozen runner and receipt generator are in `source-09.zip`. [Exact process entry points](../od7-h3-fixture-and-h2-process-plan.md#local-process-runs)

| Retained check | Developer | Independent |
| --- | --- | --- |
| Full analyzer | [Result](checks/developer/recomputed.json) | [Result](checks/independent/recomputed.json) |
| Raw audit | [Result](checks/developer/raw-audit.json) | [Result](checks/independent/raw-audit.json) |
| Semantic controls | [12 outcomes](checks/developer/negative.json) | [12 outcomes](checks/independent/negative.json) |
| Python tests | [54 checks](checks/developer/python-tests.log) | [54 checks](checks/independent/python-tests.log) |
| §151 ordinary binary | [Replay](checks/developer/plain-151.json) | [Replay](checks/independent/plain-151.json) |

The independent timing record contains elapsed times for ten invocation checks. These are fixture durations. [Independent timing record](checks/independent/timing.json)
