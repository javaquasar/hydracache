"""Recheck timing samples and report each series independently."""
from collections import Counter, defaultdict
import argparse
from pathlib import Path
import statistics

from marker_replay import MODES, check, digest, emit, json_file


def p99(values):
    ordered = sorted(values)
    return ordered[(len(ordered) * 99 + 99) // 100 - 1]


def summarize(series, root):
    stats = defaultdict(lambda: dict(rows=0, hot=0, drain=0, setup=0, samples=[]))
    events = Counter()
    window_comparisons = Counter()
    tag = series["tag"]
    windows, rounds = series["windows"], defaultdict(list)
    repeats = 3 if series["scope"].startswith("complete_raw_tsv_section_162") else 1
    expected_windows = 3 if series["scope"].endswith("_first_window") else 12
    check(len(windows) == len({(w["block"], w["slot"]) for w in windows}) == expected_windows and
          {w["slot"] for w in windows} == {0, 1, 2}, f"expected {expected_windows} unique slot/windows")
    for window in windows:
        by_round = defaultdict(dict)
        events.update(window["events"])
        folder = root / f'{tag}-b{window["block"]:02}-s{window["slot"]}'
        receipt = json_file(folder / "verified.json")
        check(receipt == dict(**window, source_archive_sha256=series["archive_sha256"]), folder.name)
        run = json_file(folder / "run.json")
        lines = run["stdout"].splitlines()
        expected = MODES[:3 * repeats]
        check(run["exit_code"] == 0 and tuple(run["command"][4:]) == expected and
              len(lines) == len(window["runs"]) == len(expected), "wrong repetition/order")
        for i, result in enumerate(window["runs"]):
            mode = result["mode"]
            iteration = result["iteration"]
            values = [mode] + [str(result[k]) for k in (
                "rows", "hot_ns", "drain_ns", "samples", "p99_ns", "staging_bytes",
                "setup_ns", "reserve_bytes")]
            check(mode == expected[i] and iteration == i // 3 and
                  result["sample_file"] == f"{i}-{mode}.samples" and
                  lines[i] == "\t".join(values), "timings do not match subprocess output")
            total = stats[mode, iteration]
            body = (folder / result["sample_file"]).read_bytes()
            check(digest(body) == result["samples_sha256"], "sample digest")
            sample = list(map(int, body.splitlines()))
            check(len(sample) == result["samples"] == (window["rows"] + 31) // 32 and
                  p99(sample) == result["p99_ns"], "sample p99")
            check(result["sha256"] == window["sha256"] and result["rows"] == window["rows"], "raw digest")
            total["rows"] += result["rows"]
            total["hot"] += result["hot_ns"]
            total["drain"] += result["drain_ns"]
            total["setup"] += result["setup_ns"]
            total["samples"].extend(sample)
            by_round[iteration][mode] = result
        for modes in by_round.values():
            window_comparisons["comparisons"] += 1
            for other in ("legacy", "buffer162"):
                for metric in ("hot_ns", "p99_ns", "drain_ns"):
                    window_comparisons[f"packed_lower_{metric}_than_{other}"] += (
                        modes["packed"][metric] < modes[other][metric]
                    )
    for (mode, iteration), data in sorted(stats.items()):
        n = data["rows"]
        rounds[mode].append(dict(iteration=iteration, hot_ns_per_row=data["hot"]/n,
            drain_ns_per_row=data["drain"]/n, combined_ns_per_row=(data["hot"]+data["drain"])/n,
            all_phases_ns_per_row=(data["setup"]+data["hot"]+data["drain"])/n,
            setup_ns_per_window=data["setup"]/len(windows),
            sample_p99_ns=p99(data["samples"]), samples=len(data["samples"])))
    peak = {m: max(r["staging_bytes"] for w in windows for r in w["runs"] if r["mode"] == m)
            for m in rounds}
    reserve = {m: max(r["reserve_bytes"] for w in windows for r in w["runs"] if r["mode"] == m)
               for m in rounds}
    series_stats = {m: {key: statistics.median(row[key] for row in rows) for key in
                    ("hot_ns_per_row", "drain_ns_per_row", "combined_ns_per_row", "sample_p99_ns",
                     "setup_ns_per_window", "all_phases_ns_per_row")}
                    for m, rows in rounds.items()}
    return dict(tag=tag, scope=series["scope"], windows=len(windows), rows=sum(events.values()),
                source_receipt_rows=sum(w["receipt_rows"] for w in windows),
                source_receipt_bytes=sum(w["receipt_bytes"] for w in windows),
                replay_bytes=sum(w["bytes"] for w in windows), kinds=dict(events),
                peak_staging_bytes_per_process=peak, reserve_bytes_per_process=reserve,
                rounds=rounds, metrics=series_stats,
                window_comparisons=window_comparisons)


def verify_series(report, argv):
    scope = argv[argv.index("--scope") + 1] if "--scope" in argv else "all"
    expected = []
    if scope in ("all", "raw"):
        expected.extend(("t05-server-legacy", "t06-server-buffered"))
    if scope in ("all", "projection"):
        expected.extend(f"plain-e-linux-{mode}-{traversal}-p" for mode in ("both", "server")
                        for traversal in (1, 2))
    check(expected and [item["tag"] for item in report] == expected, "missing or reordered archive series")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--match-first-window", action="store_true", help="select the raw windows used in the cold control")
    args = parser.parse_args()
    root = args.root
    report = json_file(root / "report.json")
    verify_series(report, json_file(root / "environment.json")["argv"])
    if args.match_first_window:
        report = [dict(series, scope=series["scope"] + "_first_window",
                       windows=[w for w in series["windows"] if w["block"] == series["windows"][0]["block"]])
                  for series in report if series["scope"] == "complete_raw_tsv_section_162"]
        check(len(report) == 2, "expected two complete raw series")
    results = [summarize(series, root) for series in report]
    emit(args.output, results)
    for r in results:
        print(r["tag"], r["rows"], {mode: (round(m["hot_ns_per_row"], 1), m["sample_p99_ns"])
              for mode, m in r["metrics"].items()})
