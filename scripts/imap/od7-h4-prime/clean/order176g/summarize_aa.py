"""Export CSVs from the accepted, SHA-bound §176g A/A prefix."""

import argparse
import csv
import hashlib
import json
import math
from pathlib import Path, PurePosixPath


NAMES = ("aa-1-original", "aa-1-cap4", "aa-2-cap4", "aa-2-original",
         "aa-3-cap4", "aa-3-original", "aa-4-original", "aa-4-cap4")
SCOPE = "order176e-176g-aa"
POPS = ("all", "F0", "F1", "L2")
CLOCKS = ("schedule", "sdk")
ARMS = ("A", "B")
COUNTS = dict(zip(POPS, (49152, 16500, 16324, 16328), strict=True))
PROCESSES = ("generator", "F0", "F1", "L2", "triple")
FIELDS = {
    "checks": "position role clock a_ns b_ns delta_ns delta_pct gated passed",
    "ranks": "position arm role clock n rank p50_ns p99_ns p999_ns ge_1200us",
    "cpu": "position process a_ticks b_ticks a_ns_get b_ns_get delta_pct",
    "phases": ("position block arm phase completed released_s completed_s peak drain_ns samples permit_inversions "
               "sdk_inversions sdk_ties owner_ties displaced planned_max sdk_max reverse_max planned_5plus sdk_5plus reverse_5plus"),
    "order": ("position block arm phase role n adjacent_inversions pair_inversions adjacent_ties sdk_ties tied_pairs "
              "displaced reverse_displaced planned_max sdk_max reverse_max planned_5plus sdk_5plus reverse_5plus "
              "first_inversion first_changed_rank first_sdk_five"),
}


def need(condition, message):
    if not condition:
        raise ValueError(message)


def read(path):
    def unique(pairs):
        obj = dict(pairs)
        need(len(pairs) == len(obj), f"duplicate key in {path.name}")
        return obj
    return json.loads(path.read_bytes(), object_pairs_hook=unique)


def sha(path):
    need(path.is_file() and not path.is_symlink() and path.resolve() == path, f"missing or indirect pin: {path}")
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def check_files(base, pins):
    for name, value in pins.items():
        rel = PurePosixPath(name)
        need(rel.parts and not rel.is_absolute() and rel.as_posix() == name and ".." not in rel.parts
             and ":" not in name and "\\" not in name, f"invalid pinned path {name}")
        need(sha(base / name) == value, f"pinned file changed: {name}")


def load_closed(section, name, previous, stage_seal, stage_registration):
    root = section / "accepted" / name
    path = root / "closed.json"
    closure_hash = sha(path)
    closed = read(path)
    need(closed["position"] == name and closed["scope"] == SCOPE and closed["seal"] == stage_seal
         and closed["previous"] == previous and closed["marker"] == sha(section / "issued" / f"{name}.json"),
         "closed prefix, stage or issue pin differs")
    need({"primary.json", "closed-reader.json", "pin.json", "pending.json"} <= closed["reports"].keys(),
         "missing report pins")
    check_files(root, closed["reports"])
    check_files(section / SCOPE / "attempts" / name, closed["files"])
    primary = read(root / "primary.json")
    report = read(root / "closed-reader.json")
    pin, transfer, outcome, witness = (primary[k] for k in ("pin", "transfer", "outcome", "witness"))
    files = closed["files"]
    need(pin == read(root / "pin.json") and pin["position"] == outcome["position"] == report["position"] == transfer["key"] == name
         and report["scope"] == transfer["scope"] == SCOPE and report["session"] == transfer["session"]
         and report["external_pin_sha256"] == closed["reports"]["pin.json"]
         and report["pending_report_sha256"] == closed["reports"]["pending.json"]
         and pin["stage_registration_sha256"] == report["stage_registration_sha256"] == stage_registration
         and all(report[k] == pin[k] for k in ("authority_sha256", "build", "build_receipt_sha256", "reference_sha256"))
         and report["archive_sha256"] == transfer["archive_sha256"] == files["archive/evidence.tar.gz"] == witness["archive_sha256"]
         and pin["export_receipt_sha256"] == report["transfer_manifest_sha256"] == transfer["manifest_sha256"]
         == files["archive/data/export-receipt.json"] == witness["export_sha256"]
         and report["native_issue_sha256"] == outcome["actual_issue_sha256"] == files["archive/data/evidence/order176e-issue.json"]
         == files["archive/data/order176e-consumed.json"] and report["s2_id"] == witness["s2_id"],
         "report identities or evidence pins differ")
    need(report["technical_result"] == outcome["technical_result"] == witness["result"] == "PASS"
         and report["status"] == outcome["status"] == "complete" and report["blocks_attempted"] == outcome["blocks_attempted"] == 8
         and report["qualification"] is outcome["qualification"] is False and report["can_advance"] is True
         and report["reason"] == "reader-and-cleanup-pass" and report["cleanup"]["state"] == "closed"
         and report["cleanup"]["removal_confirmed"] is True
         and report["cleanup"]["receipt_sha256"] == files["journal/journal-disposal.json"], "attempt is not closed")
    need(all(outcome[k] == report[k] for k in ("p99_ns", "rank", "denominator", "elapsed_ns", "drain_ns")),
         "primary and independent results differ")
    need(sha(path) == closure_hash, "closure changed while reading")
    return closed, report, outcome, closure_hash


def percent(a, b):
    return f"{100 * (b - a) / a:.6f}" if a else ""


def latency_rows(rows, name, closed, report, outcome):
    need(type(report["sdk_threshold_ns"]) is int and report["sdk_threshold_ns"] == 1_200_000, "wrong fixed threshold")
    for arm in ARMS:
        for role in POPS:
            n = report["denominator"][arm][role]
            tail = report["sdk_at_or_above_threshold"][arm][role]
            counts = outcome["at_least_1_2ms"][arm][role]
            need(type(n) is int and n == COUNTS[role] and tail["denominator"] == n
                 and counts["sdk"] == tail["count"] <= counts["schedule"], "threshold population differs")
            for clock in CLOCKS:
                pct = report["latency_quantiles"][arm][role][clock]
                p50, p99, p999 = pct["p50_ns"], report["p99_ns"][arm][role][clock], pct["p999_ns"]
                rank, count = report["rank"][arm][role][clock], counts[clock]
                need(all(type(v) is int for v in (p50, p99, p999, rank, count)) and 0 < p50 <= p99 <= p999
                     and rank == (99*n + 99)//100 and 0 <= count <= n, "invalid latency rank or population")
                for value, k in ((p50, (n+1)//2), (p99, rank), (p999, (999*n+999)//1000)):
                    need((count >= n-k+1) == (value >= 1_200_000), "tail count contradicts a latency quantile")
                rows["ranks"].append((name, arm, role, clock, n, rank, p50, p99, p999, count))
        for clock in CLOCKS:
            by_role = outcome["at_least_1_2ms"][arm]
            need(by_role["all"][clock] == sum(by_role[r][clock] for r in POPS[1:]), "fixed tail counts do not sum")
    checks = []
    need(set(report["gates"]) == set(POPS[:-1]), "unexpected gated roles")
    for role in POPS:
        for clock in CLOCKS:
            a, b = (report["p99_ns"][arm][role][clock] for arm in ARMS)
            gated = role != "L2"
            passed = 20 * abs(b-a) <= a if gated else None
            if gated:
                expected = dict(a_ns=a, b_ns=b, delta_ns=b-a, passed=passed)
                gate = report["gates"][role][clock]
                need(gate == expected and gate["passed"] is passed, "integer A/A gate differs")
                checks.append(dict(role=role, clock=clock, a_ns=a, b_ns=b, passed=passed))
            rows["checks"].append((name, role, clock, a, b, b-a, percent(a, b), gated, passed))
    passed = sum(c["passed"] for c in checks)
    need(checks == closed["checks"] and all(type(x["passed"]) is bool for x in closed["checks"])
         and report["gates_passed"] == passed and (closed["result"] == report["aa_result"] == ("PASS" if passed == 6 else "FAIL"))
         and report["order_can_continue"] is (passed == 6), "closed A/A judgment differs")


def cpu_rows(rows, name, report):
    hz = {p["cpu"]["clk_tck"] for p in report["phases"]}
    need(len(hz) == 1, "CPU tick frequency changed within the position")
    hz = hz.pop()
    need(type(hz) is int and hz > 0, "invalid CPU tick frequency")
    by_arm = {}
    for arm in ARMS:
        counts = dict.fromkeys(PROCESSES, 0)
        phases = [p for p in report["phases"] if p["arm"] == arm and p["phase"] == "measurement"]
        need(len(phases) == 4 and sum(p["complete"] for p in phases) == COUNTS["all"], "CPU measurement volume differs")
        for p in phases:
            roles = p["cpu"]["processes"]
            need(set(roles) == set(PROCESSES[:-1]), "unexpected CPU roles")
            for key, times in roles.items():
                window, drain = times["window_ticks"], times["through_drain_ticks"]
                need(type(window) is type(drain) is int and 0 <= window <= drain, "invalid CPU ticks")
                counts[key] += window
        counts["triple"] = sum(counts[role] for role in POPS[1:])
        per_get = {p: ticks * 10**9 / (hz * COUNTS["all"]) for p, ticks in counts.items()}
        recorded = report["cpu_by_arm"][arm]
        need(recorded == dict(clk_tck=hz, denominator=COUNTS["all"], ticks=counts, ns_per_completed_get=per_get)
             and all(type(t) is int for t in recorded["ticks"].values()), "CPU aggregation or normalization differs")
        by_arm[arm] = counts, per_get
    a, b = (by_arm[arm] for arm in ARMS)
    for process in PROCESSES:
        rows["cpu"].append((name, process, a[0][process], b[0][process], a[1][process], b[1][process],
                             percent(a[0][process], b[0][process])))


def examples(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False) if value is not None else ""


def phase_rows(rows, name, report, outcome):
    order = "ABBABAAB" if name[3] in "14" else "BAABABBA"
    need(report["block_order"] == order and report["variant"] == name.rsplit("-", 1)[1], "wrong A/A block order")
    expected = [(i, arm, phase) for i, arm in enumerate(order) for phase in ("warmup", "measurement")]
    ordered = zip(expected, report["phases"], report["storage_coverage"], outcome["windows"], outcome["sdk_order"],
                  outcome["peaks"]["nonfinal_samples_by_phase"], strict=True)
    for (block, arm, phase), stats, coverage, window, primary, resource in ordered:
        need(all((v["block"], v["arm"], v["phase"]) == (block, arm, phase) for v in (stats, window, primary))
             and coverage == resource and (coverage["block"], coverage["phase"]) == (block, phase)
             and type(coverage["samples"]) is int and coverage["samples"] > 0, "misaligned phase or storage samples")
        n = 1024 if phase == "warmup" else 12288
        validated = outcome["blocks"][block][phase]
        need(stats["planned"] == stats["complete"] == window["reaped"] == window["attempted"] == n
             and validated["complete"] is True and stats["counts"] == validated["successful_by_owner"]
             and validated["released"] == validated["reaped"] == n
             and sum(stats["counts"]) == n and type(stats["peak"]) is int and 0 < stats["peak"] == validated["peak"] <= 1024
             and stats["drain_ns"] == window["drain_ns"] >= 0
             and stats["start_mono_ns"] == window["start_mono_ns"] and stats["drain_mono_ns"] == window["drained_mono_ns"]
             and stats["completed_per_second"] == n*10**9/window["elapsed_ns"]
             and math.isfinite(stats["actual_rate_per_second"]) and stats["actual_rate_per_second"] > 0
             and (phase != "measurement" or stats["within_one_percent"] is True), "phase volume, rates or timing differs")
        observed = stats["ordering"]
        series = [observed[k] for k in ("schedule", "sdk_ascending_id_ties", "sdk_descending_id_ties")]
        need(all(len(v["longest"]) == len(v["five_plus"]) == 3 and all(type(x) is int and x >= 0
                 for x in v["longest"] + v["five_plus"]) for v in series), "order streak shape differs")
        maxima = [max(v["longest"]) for v in series]
        tails = [sum(v["five_plus"]) for v in series]
        full = primary["sdk"]["all"]
        need(stats["sdk_strict_inversions"] == full["pair_inversions"]
             and stats["sdk_adjacent_inversions"] == full["adjacent_drops"]
             and stats["sdk_ties"] == full["excess_ties"] and stats["sdk_rank_displaced"] == full["displaced"],
             "full SDK inversions or ties differ")
        rows["phases"].append((name, block, arm, phase, n, stats["actual_rate_per_second"],
                               stats["completed_per_second"], stats["peak"], stats["drain_ns"], coverage["samples"],
                               observed["permit_adjacent_time_inversions"], full["pair_inversions"], full["excess_ties"],
                               observed["cross_owner_tie_groups"], full["displaced"], *maxima, *tails))
        for index, role in enumerate(POPS, -1):
            key = "all" if index == -1 else str(index)
            sdk, other = primary["sdk"][key], observed["progression"][role]
            local_tails = tails if index == -1 else [v["five_plus"][index] for v in series]
            local_maxima = maxima if index == -1 else [v["longest"][index] for v in series]
            first = sdk["first_drop"]
            change = sdk["first_changed_rank"]
            need(sdk["rows"] == (n if index == -1 else stats["counts"][index])
                 and [other[k] for k in ("adjacent_inversions", "tied_starts", "equal_pairs", "changed_ranks")]
                 == [sdk[k] for k in ("adjacent_drops", "excess_ties", "tied_pairs", "displaced")]
                 and local_tails == [sdk[k] for k in ("scheduled_5_plus", "actual_5_plus", "reverse_ties_5_plus")]
                 and ([item["id"] for item in first] if first else None) == other["first_adjacent_inversion_ids"]
                 and (change is None) == (other["first_changed_rank"] is None), "role SDK order differs")
            if change is not None:
                # The independent JSON key order is irrelevant to the tuple emitted by the primary reader.
                observed_change = [other["first_changed_rank"][k] for k in ("rank", "scheduled_id", "sdk_id")]
                need(change == observed_change, "first SDK rank movement differs")
            rows["order"].append((name, block, arm, phase, role, sdk["rows"], sdk["adjacent_drops"],
                                  sdk["pair_inversions"], other["adjacent_ties"], sdk["excess_ties"], sdk["tied_pairs"],
                                  sdk["displaced"], sdk["displaced_reverse_ties"], *local_maxima, *local_tails,
                                  examples(first), examples(other["first_changed_rank"]), examples(sdk["first_five"])))


def summarize(section):
    rows = {name: [] for name in FIELDS}
    present = {name for name in NAMES if (section / "accepted" / name / "closed.json").is_file()}
    if not present:
        return rows, []
    phase = section / SCOPE
    stage_seal, stage_registration = sha(phase / "seal.json"), sha(phase / "registration.json")
    need(read(phase / "seal.json")["registration.json"] == stage_registration, "stage registration seal differs")
    previous, stopped, pending = [], set(), False
    for name in NAMES:
        variant = name.rsplit("-", 1)[1]
        if variant in stopped:
            need(name not in present, f"closed {name} after its variant failed")
            continue
        if name not in present:
            pending = True
            continue
        need(not pending, f"closed {name} before the preceding eligible position")
        closed, report, outcome, closure_hash = load_closed(section, name, previous, stage_seal, stage_registration)
        latency_rows(rows, name, closed, report, outcome)
        phase_rows(rows, name, report, outcome)
        cpu_rows(rows, name, report)
        previous.append(dict(position=name, seal=closure_hash))
        if closed["result"] == "FAIL":
            stopped.add(variant)
    return rows, [r["position"] for r in previous]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("section", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    section = args.section.resolve(strict=True)
    need(section.is_dir() and not args.output.exists() and not args.output.is_symlink(), "new output directory required")
    table, positions = summarize(section)
    args.output.mkdir()
    for name, fields in FIELDS.items():
        with (args.output / f"{name}.csv").open("x", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream, lineterminator="\n")
            writer.writerow(fields.split())
            writer.writerows(table[name])
    print(f"{len(positions)} closed positions: {', '.join(positions)}")
    print(", ".join(f"{name}.csv {len(table[name])}" for name in FIELDS))


if __name__ == "__main__":
    main()
