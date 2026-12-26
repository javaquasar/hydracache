# PLAN-016 · Start response checks

26 December 2026 · [Plan](../../../../plans/0.75/PLAN-016.md) · [Decision](../od7-read-refusal-analysis.md#plan016-evidence)

The evidence set is `od7-m3-plan016-075-20261226-01`. Use a fresh local Linux directory and the locked offline toolchain 1.94.0. Keep the synthetic volumes separate from any existing data. The parent revision is `44b55e718f317e608b41a949f402ca31527bd74c`.

| Stage | Contents |
| --- | --- |
| baseline | Git archive `source.tar` SHA-256 `0b16c03e3a9ea8e9db8d479b0973889a9d5bda516cd2a34ba2a232cb43411b42` and initial status |
| measurements | `checks.zip` SHA-256 `78131fc0783b5accd9a0f7ce020a70d4a91933c0c1d78211f3966125ef187d0c`. Includes commands, environment, manifests, six source overlays, return codes, all logs, both W10f archives and independent recount |
| review | Reviewed source and documents, expected hashes, the two commit identities and incremental Git bundle requiring the parent revision |

Verify each stage against its SHA256SUMS. Unpack the source into an empty working directory. Check Cargo.lock against env.log. For the final checks overlay the contents of s06 at the project root and run `sha256sum -c` on s06.sha256 there. Earlier snapshots are cumulative. For historical controls start from the parent and apply s01 through the desired stage in order. Never mix a later implementation into a baseline control.

Use commands.json in the following order. Set the environment recorded there and define `r` for the isolated run root with source under `candidate`, `b` for a new output directory containing a copy of the input manifests. Preserve output by command name with both streams and record exit codes. The live commands expect w10build.log from the same run and fresh wave and automatic directories.

| Step | Check |
| --- | --- |
| basecmd | PLAN-015 11/11, two known wrong replies. PLAN-013 7/7 |
| s01, s02, s03 | Historical strict controls 3/4, 7/12 and 7/13. Each returned 101. The last adds the race between manual Start and automatic drain |
| s04, suite16 | 18/18 with the four unchanged s03 test files plus five unit tests. Preliminary repetitions, formatting, Clippy, ordinary units and W10f build |
| s05 | Both held-send tests failed with exit 101 |
| s06 | Same held-send tests passed, 20/20 total. Formatting, traced Clippy and ordinary W10f build |
| live | Execute the two exact process tests serially with process opt-in. Check one pass each, process exit, the binary hash and both file inventories. Retain all synthetic data and logs |
| reg | Ten rounds, ordinary units, retained PLAN-015 controls, both library suites, Raft, barriers, the clean M3 harness, reconnect and ordinary Clippy |

The W10f archive comparison reads every regular file and validates its SHA-256 against its run manifest. Virtual time applies only to controlled scheduling tests. The local process runs do not establish production latency or full M3 readiness.
