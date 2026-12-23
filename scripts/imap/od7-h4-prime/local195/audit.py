"""Independent Â§195 OFF/OFF latency replay from exported C1 ledgers."""
import argparse
import hashlib
import json
from pathlib import Path
import statistics
import sys

WARM = 2_000_000_000
END = 32_000_000_000
SLOTS = range(3)


def need(ok, reason):
    if not ok:
        raise ValueError(reason)


def load_json(path):
    def unique_pairs(pairs):
        data = dict(pairs)
        need(len(data) == len(pairs), "duplicate JSON key")
        return data

    return json.loads(path.read_bytes(), object_pairs_hook=unique_pairs)


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_files(root, files):
    for name, expected in files.items():
        relative = Path(name)
        need(not relative.is_absolute() and ".." not in relative.parts and relative.drive == "",
             "invalid evidence member")
        path = root / relative
        need(path.resolve().is_relative_to(root.resolve()) and not path.is_symlink(),
             "evidence member escapes root")
        need(path.is_file() and sha(path) == expected, f"missing or changed file {name}")


def samples(phase):
    measure = phase["measurement"]
    ledger = measure["ledger"]
    rows = ledger["attempts"]
    need(phase["schema_version"] == 1 and phase["mode"] == "closed"
         and phase["in_flight_limit"] == 1 and phase["offered_ops_per_sec"] is None
         and measure["stop_reason"] is None and ledger["planned"] == 100_000
         and ledger["peak_active"] == 1 and ledger["first_failure_id"] is None
         and 0 < len(rows) < ledger["planned"], "invalid C1 measurement")
    elapsed = ledger["elapsed_ns"]
    need(END <= measure["dispatch"]["window_end_ns"] <= elapsed, "invalid C1 controller clock")
    count_warm = count_drain = previous_done = 0
    result = {}
    for i, row in enumerate(rows):
        call = row["primary"]
        slot = row["owner_slot"]
        due, permit, begin, reply, done = (row["scheduled_ns"], row["permit_ns"], call["start_ns"],
                                         call["reply_ns"], row["done_ns"])
        need(row["id"] == i and row["issue"] is None and call["issue"] is None
             and row["restore"] is None and slot in SLOTS and row["endpoint_slot"] == slot, "bad C1 row")
        need(previous_done == due <= permit <= begin <= reply <= done <= elapsed
             and permit < END, "invalid C1 call clock")
        previous_done = done
        if WARM <= done < END:
            result[i] = (slot, reply - due)
        elif done < WARM:
            count_warm += 1
        else:
            count_drain += 1
    need(previous_done >= END, "last GET before close")
    need(count_warm >= 4 and len(result) >= 20 and count_drain == 1, "incomplete C1 window")
    return result, dict(issued=len(rows), warm=count_warm, scored=len(result), drained=count_drain,
                        last_done_ns=previous_done, elapsed_ns=elapsed)


def ranks(values):
    ordered = sorted(values)
    size = len(ordered)
    return dict(count=size, p50_ns=statistics.median(ordered) if size else None,
                p99_ns=ordered[(99*size+99)//100-1] if size else None, ops_per_s=size/30)


def stats(rows):
    return dict(all=ranks(n for _, n in rows.values()),
                slots=[ranks(n for s, n in rows.values() if s == slot) for slot in SLOTS])


def within_five(a, b):
    return a > 0 and b > 0 and 100*abs(b-a) <= 5*a


def pair(first, second, a, b):
    ids = first.keys() & second.keys()
    need(all(first[i][0] == second[i][0] for i in ids), "common GET slot drift")
    p, q = a["stats"]["all"]["p99_ns"], b["stats"]["all"]["p99_ns"]
    need(p > 0 and q > 0, "missing positive p99")
    return dict(first=a["index"], second=b["index"], p99_before_ns=p, p99_after_ns=q,
                delta_ns=q-p, delta_pct=100*(q-p)/p, within_five_percent=within_five(p, q),
                common_ids=len(ids), common_first=stats({i:first[i] for i in ids}),
                common_second=stats({i:second[i] for i in ids}))


def audit(root, *, diag=None, series_pin=None):
    series_path = root / "h6-series.json"
    series_hash = sha(series_path)
    need(series_pin is None or series_hash == series_pin, "series SHA mismatch")
    series = load_json(series_path)
    need(series["schema_version"] == 1 and series["release_eligible"] is False
         and series["position"] == "aa" and series["aa_series_sha256"] is None, "not an OFF/OFF series")
    base = {"grid.json", "role.json", "connect-194.jsonl"}
    base.update(f"results/ready-{slot}.json" for slot in SLOTS)
    need(base <= series["base_files"].keys(), "missing required base receipt")
    verify_files(root, series["base_files"])
    if diag is not None:
        need(set(series["diag_files"]) == {p.name for p in diag.iterdir()}, "diagnostic inventory mismatch")
        required = {"h4-native-seal.json", "local-h6-seal.json"}
        required.update(f"h4-member-{slot}.tsv" for slot in SLOTS)
        for i in range(1, 9):
            required.update((f"window-{i:03}-measurement.json", f"local-h6-block-{i:03}.json",
                             f"h4-gate-{2*i-1:03}.json", f"h4-gate-{2*i:03}.json"))
        need(required <= series["diag_files"].keys(), "missing required diagnostic receipt")
        verify_files(diag, series["diag_files"])
    refs = series["blocks"]
    need(len(refs) == 8, "eight OFF blocks required")
    evidence = []
    summaries = []
    prior_end = 0
    plan_hash = None
    for index, ref in enumerate(refs, 1):
        need(ref["index"] == index and ref["marked"] is False, "wrong OFF block order")
        block_root = root / f"block-{index:03}/c1-off"
        verify_files(block_root, {"h6-block.json": ref["sha256"]})
        block = load_json(block_root / "h6-block.json")
        need(block["index"] == index and block["run_id"] == series["run_id"] and block["position"] == "aa"
             and block["marked"] is False and block["arm"] == "A" and block["transport"] is None,
             "wrong OFF block identity")
        files = block["files"]
        need(set(files) == {p.name for p in block_root.iterdir() if p.name != "h6-block.json"},
             f"block {index} inventory mismatch")
        need({"phase.json", "plan.json"} <= files.keys(), "missing required phase or plan")
        verify_files(block_root, files)
        phase = load_json(block_root / "phase.json")
        if plan_hash is None:
            plan_hash = files["plan.json"]
        need(phase["profile"]["run_id"] == series["run_id"] and
             phase["plan_sha256"] == block["plan_sha256"] == files["plan.json"] == plan_hash,
             "plan or registration drift")
        start = phase["measurement"]["clock"]["start_mono_ns"]
        need(prior_end <= start, "overlapping C1 windows")
        rows, counts = samples(phase)
        prior_end = start + counts["elapsed_ns"]
        summary = stats(rows)
        need(block["issued"] == counts["issued"] and
             block["p99_ns"] == ref["p99_ns"] == summary["all"]["p99_ns"], "wrong reported p99 or count")
        summaries.append(dict(index=index, start_mono_ns=start, **counts, stats=summary))
        evidence.append(rows)
    pairs = [pair(evidence[i], evidence[i+1], summaries[i], summaries[i+1]) for i in range(0,8,2)]
    passed = all(p["within_five_percent"] for p in pairs)
    need(series["aa_passed"] is passed, "A/A decision differs")
    return dict(release_eligible=False, passed=passed, series_sha256=series_hash,
                series_pin_checked=series_pin is not None, diagnostics_checked=diag is not None,
                build_sha256=series["build_sha256"], fixture_sha256=series["fixture_sha256"],
                blocks=summaries, pairs=pairs)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--diag", type=Path)
    parser.add_argument("--series-sha256")
    args = parser.parse_args()
    try:
        report = audit(args.root, diag=args.diag, series_pin=args.series_sha256)
    except (OSError, KeyError, TypeError, IndexError, ValueError) as error:
        print(json.dumps({"release_eligible": False, "issue": str(error)}))
        return 3
    print(json.dumps(report, indent=2))
    return 0 if report["passed"] else 2


if __name__ == "__main__":
    sys.exit(main())

