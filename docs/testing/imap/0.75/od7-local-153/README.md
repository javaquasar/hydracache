# §153 preliminary local H4 evidence

The developer and independent series each contain C1 and paced exports for the no-op dispatcher and 128 B owner GET. The four run manifests are distinct. Both series report the same source manifest, daemon SHA-256 and exact release harness SHA-256. The portable copy preserves all 72 files covered by the developer's original seal and all 32 files from the two closed independent run directories. [§153 decision](../od7-read-refusal-analysis.md#h4-local-diagnostic)

| Archive | Contents |
| --- | --- |
| Developer runs | 51 original files, the original 72-entry seal and the archive index |
| Independent runs | 32 original files and a packaging index that records their SHA-256 |
| Shared source | 13 frozen sources, their manifest, seven command templates and the archive index |

[Developer evidence](developer.zip), [independent evidence](tester.zip), [source snapshot](source-h4-01.zip), [SHA-256 manifest](SHA256SUMS)

The raw JSON, logs and recorded commands retain their original bytes. Exported logical member IDs, slots and the fixture's loopback and distinct-listener assertions establish the scope of the owner GET. The source and command templates preserve test literals and the expressions used to replace listener addresses. Technical logs retain the runner's recorded path placeholders. [Source and binary provenance](checker/provenance-01.json)

<a id="offline-replay"></a>

## Replay offline

Use Python 3.10 or later from this directory. The script extracts into a new temporary directory, validates relative paths, types, listings and hashes, and rechecks the written files. It reconciles the shared source manifest, recorded binary identities, exact test entry points and all four original export manifests. It then invokes the five frozen Python modules, checks both full results against the archived outputs and runs the independent audit and controls from the extracted evidence. [Frozen checker manifest](frozen-01/SHA256SUMS), [independent raw auditor](tester/raw_audit.py), [independent semantic controls](tester/negative_probes.py)

```text
python -B replay_h4.py verify
```

Both series must yield `status=verified`, `suite_complete=true` and 14 passing tests with no skips. The two export tests exercise 12 no-op and six GET mutations against resealed copies of each series. The separate independent checker rejects eight resealed copies per series. The replay compares those reasons to the saved independent results. [Developer CLI result](checker/h4-local-01.json), [independent CLI result](tester/independent-recomputed.json), [combined raw audit](tester/raw-audit.json), [independent controls](tester/negative-probes.json), [portable replay results](verification.json)

The no-op preflight stopped before measurement because its guard expected five passing measurement tests and the test group returned six. The corrected developer Cargo no-op ran one test and returned 0. The outer PowerShell wrapper returned 127 after that test when it passed a trailing CR. Both independent wrapper exits were 0. The developer archive retains the exact test exits, logs and earlier guard. The original shared-file formatting difference is reproduced in `format-baseline-h4-01/compare.log`. The separate `verify-h4-02/` records the successful format checks for new code and successful Cargo check and Clippy. [Independent no-op wrapper exit](tester/noop-shell-exit-code.txt), [independent GET wrapper exit](tester/get-shell-exit-code.txt), [developer tests log](tester/developer-tests.log), [independent tests log](tester/independent-tests.log)

<a id="recorded-commands"></a>

## Recorded process commands

The `source-h4-01/runner-h4-command.txt` template inside the [source archive](source-h4-01.zip) contains the regression guards, source comparison and release binary checks. It ran the following exact tests with Rust 1.94.0 on the matching Linux snapshot. Each process invocation uses a fresh evidence directory and the local fixture opt-ins. These are provenance commands for the earlier process runs.

```bash
HYDRACACHE_RUN_DAEMON_PROCESS_E2E=1 HYDRACACHE_OD7_H4_LOCAL=1 \
  HYDRACACHE_OD7_RUN_DIR="$H4_NOOP_EVIDENCE" \
  cargo +1.94.0 test --offline --locked --jobs 4 --release -p hydracache-server \
    --test hc2_daemon_process -- --ignored --exact od7_h4_dispatch_noop --nocapture --test-threads=1

HYDRACACHE_RUN_DAEMON_PROCESS_E2E=1 HYDRACACHE_OD7_H4_LOCAL=1 \
  HYDRACACHE_OD7_RUN_DIR="$H4_GET_EVIDENCE" \
  cargo +1.94.0 test --offline --locked --jobs 4 --release -p hydracache-server \
    --test hc2_daemon_process -- --ignored --exact od7_h4_owner_get_smoke --nocapture --test-threads=1
```

The accepted scope is local dispatcher timing and correctness of the owner GET fixture. CPU snapshots span each whole phase including drain. `cpu_split_at_window_end` and `wire_observation` are `null`. Full H4 and the R1 comparison still require the agreed generator and testbed. [Full §6.1 criteria](../od7-h3-fixture-and-h2-process-plan.md#61-сначала-проверка-генератора-и-чистого-чтения)
