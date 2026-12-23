"""Export the four closed §176h S2 comparisons and their matched contrasts."""

import argparse
import csv
import json
import math
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from order176g import summarize_aa as common


NAMES = ("comparison-1-original", "comparison-1-cap4", "comparison-2-cap4", "comparison-2-original")
SCOPE = "order176e-176h-comparison"
SDK_LIMIT_NS = 1_200_000
CHECKS = dict(blocks=8, ranks=16, sdk_counts=8, technical="PASS")
POPS, CLOCKS, ARMS = common.POPS, common.CLOCKS, common.ARMS
need, read, sha = common.need, common.read, common.sha
FIELDS = {k: common.FIELDS[k] for k in ("ranks", "cpu", "phases", "order")}
FIELDS.update({"deltas": ("traversal arm role clock original_ns cap4_ns delta_ns delta_pct "
                          "threshold_original threshold_cap4 threshold_delta"),
               "cpu-deltas": "traversal arm process original_ns_get cap4_ns_get delta_ns_get delta_pct"})


def load_closed(section, name, previous, stage_seal, stage_registration):
    location = section / "accepted" / name
    path = location / "closed.json"
    closure_hash = sha(path)
    closed = read(path)
    middle = f"{name}.json"
    need(closed["position"] == name and closed["scope"] == SCOPE and closed["seal"] == stage_seal
         and closed["previous"] == previous and closed["marker"] == sha(section / "issued" / middle)
         == sha(section / "reserved" / middle), f"closed prefix, stage or issue pin differs for {name}")
    need(closed["result"] == "PASS" and closed["checks"] == CHECKS, f"technical closure differs for {name}")
    need({"primary.json", "closed-reader.json", "pin.json", "pending.json"} <= closed["reports"].keys(),
         f"missing report pins for {name}")
    common.check_files(location, closed["reports"])
    common.check_files(section / SCOPE / "attempts" / name, closed["files"])
    primary = read(location / "primary.json")
    report = read(location / "closed-reader.json")
    pin, transfer, outcome, witness = (primary[k] for k in ("pin", "transfer", "outcome", "witness"))
    files = closed["files"]
    need(pin == read(location / "pin.json") and pin["position"] == outcome["position"] == report["position"] == transfer["key"] == name
         and report["scope"] == transfer["scope"] == SCOPE and report["session"] == transfer["session"]
         and report["external_pin_sha256"] == closed["reports"]["pin.json"]
         and report["pending_report_sha256"] == closed["reports"]["pending.json"]
         and pin["stage_registration_sha256"] == report["stage_registration_sha256"] == stage_registration
         and all(report[k] == pin[k] for k in ("authority_sha256", "build", "build_receipt_sha256", "reference_sha256"))
         and report["archive_sha256"] == transfer["archive_sha256"] == files["archive/evidence.tar.gz"] == witness["archive_sha256"]
         and pin["export_receipt_sha256"] == report["transfer_manifest_sha256"] == transfer["manifest_sha256"]
         == files["archive/data/export-receipt.json"] == witness["export_sha256"]
         and report["native_issue_sha256"] == outcome["actual_issue_sha256"] == files["archive/data/evidence/order176e-issue.json"]
         == files["archive/data/order176e-consumed.json"] and report["s2_id"] == witness["s2_id"], f"evidence pins differ for {name}")
    need(report["technical_result"] == outcome["technical_result"] == witness["result"] == "PASS"
         and report["status"] == outcome["status"] == "complete" and report["blocks_attempted"] == outcome["blocks_attempted"] == 8
         and report["qualification"] is outcome["qualification"] is False and report["can_advance"] is True
         and report["reason"] == "reader-and-cleanup-pass" and report["cleanup"]["state"] == "closed"
         and report["cleanup"]["removal_confirmed"] is True
         and report["cleanup"]["receipt_sha256"] == files["journal/journal-disposal.json"], f"comparison is not closed: {name}")
    need(all(outcome[k] == report[k] for k in ("p99_ns", "rank", "denominator", "elapsed_ns", "drain_ns")),
         f"primary and independent results differ for {name}")
    need(sha(path) == closure_hash, f"closure changed while reading {name}")
    return report, outcome, closure_hash


def latency_rows(rows, name, report, outcome):
    need(type(report["sdk_threshold_ns"]) is int and report["sdk_threshold_ns"] == SDK_LIMIT_NS, "wrong fixed threshold")
    for arm in ARMS:
        for role in POPS:
            n = report["denominator"][arm][role]
            tail = report["sdk_at_or_above_threshold"][arm][role]
            counts = outcome["at_least_1_2ms"][arm][role]
            need(type(n) is int and n == common.COUNTS[role] and tail["denominator"] == n
                 and counts["sdk"] == tail["count"] <= counts["schedule"], "threshold population differs")
            for clock in CLOCKS:
                pct = report["latency_quantiles"][arm][role][clock]
                p50, p99, p999 = pct["p50_ns"], report["p99_ns"][arm][role][clock], pct["p999_ns"]
                rank, count = report["rank"][arm][role][clock], counts[clock]
                need(all(type(v) is int for v in (p50, p99, p999, rank, count)) and 0 < p50 <= p99 <= p999
                     and rank == (99*n + 99)//100 and 0 <= count <= n, "invalid latency rank or population")
                for value, k in ((p50, (n+1)//2), (p99, rank), (p999, (999*n+999)//1000)):
                    need((count >= n-k+1) == (value >= SDK_LIMIT_NS), "tail count contradicts a latency quantile")
                rows["ranks"].append((name, arm, role, clock, n, rank, p50, p99, p999, count))
        for clock in CLOCKS:
            by_role = outcome["at_least_1_2ms"][arm]
            need(by_role["all"][clock] == sum(by_role[r][clock] for r in POPS[1:]), "fixed tail counts do not sum")


def phase_rows(rows, name, report, outcome):
    _, traversal, variant = name.split("-")
    order = "ABBABAAB" if traversal == "1" else "BAABABBA"
    need(report["block_order"] == order and report["variant"] == variant, "wrong comparison block order")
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
        overall = primary["sdk"]["all"]
        need(stats["sdk_strict_inversions"] == overall["pair_inversions"]
             and stats["sdk_adjacent_inversions"] == overall["adjacent_drops"]
             and stats["sdk_ties"] == overall["excess_ties"] and stats["sdk_rank_displaced"] == overall["displaced"],
             "full SDK inversions or ties differ")
        rows["phases"].append((name, block, arm, phase, n, stats["actual_rate_per_second"],
                               stats["completed_per_second"], stats["peak"], stats["drain_ns"], coverage["samples"],
                               observed["permit_adjacent_time_inversions"], overall["pair_inversions"], overall["excess_ties"],
                               observed["cross_owner_tie_groups"], overall["displaced"], *maxima, *tails))
        for index, role in enumerate(POPS, -1):
            key = "all" if index == -1 else str(index)
            sdk, other = primary["sdk"][key], observed["progression"][role]
            local_tails = tails if index == -1 else [v["five_plus"][index] for v in series]
            local_maxima = maxima if index == -1 else [v["longest"][index] for v in series]
            first = sdk["first_drop"]
            other_change = other["first_changed_rank"]
            change = [other_change[k] for k in ("rank", "scheduled_id", "sdk_id")] if other_change else None
            need(sdk["rows"] == (n if index == -1 else stats["counts"][index])
                 and [other[k] for k in ("adjacent_inversions", "tied_starts", "equal_pairs", "changed_ranks")]
                 == [sdk[k] for k in ("adjacent_drops", "excess_ties", "tied_pairs", "displaced")]
                 and local_tails == [sdk[k] for k in ("scheduled_5_plus", "actual_5_plus", "reverse_ties_5_plus")]
                 and ([item["id"] for item in first] if first else None) == other["first_adjacent_inversion_ids"]
                 and sdk["first_changed_rank"] == change, "role SDK order differs")
            rows["order"].append((name, block, arm, phase, role, sdk["rows"], sdk["adjacent_drops"],
                                  sdk["pair_inversions"], other["adjacent_ties"], sdk["excess_ties"], sdk["tied_pairs"],
                                  sdk["displaced"], sdk["displaced_reverse_ties"], *local_maxima, *local_tails,
                                  common.examples(first), common.examples(other_change), common.examples(sdk["first_five"])))


def contrasts(rows, closed):
    checks = []
    regressions = dict(p99=[], threshold=[], cpu=[])
    for traversal in (1, 2):
        original, cap4 = (closed[f"comparison-{traversal}-{variant}"] for variant in ("original", "cap4"))
        for arm in ARMS:
            match = dict(traversal=traversal, arm=arm)
            strict = {}
            for role in POPS:
                for clock in CLOCKS:
                    a, b = (r["p99_ns"][arm][role][clock] for r, _ in (original, cap4))
                    x, y = (o["at_least_1_2ms"][arm][role][clock] for _, o in (original, cap4))
                    rows["deltas"].append((traversal, arm, role, clock, a, b, b-a, common.percent(a, b), x, y, y-x))
                    if b > a:
                        regressions["p99"].append(match | dict(role=role, clock=clock, original_ns=a, cap4_ns=b, delta_ns=b-a))
                    if y > x:
                        regressions["threshold"].append(match | dict(role=role, clock=clock, original_count=x, cap4_count=y,
                                                                      delta_count=y-x))
                    if role == "all":
                        strict[f"p99_{clock}"] = dict(original_ns=a, cap4_ns=b, delta_ns=b-a, strictly_lower=b < a)
                        if clock == "sdk":
                            strict["sdk_threshold"] = dict(original_count=x, cap4_count=y, delta_count=y-x, strictly_lower=y < x)
            checks.append(match | strict | dict(passed=all(v["strictly_lower"] for v in strict.values())))
            for process in common.PROCESSES:
                o, c = (r["cpu_by_arm"][arm] for r, _ in (original, cap4))
                need(o["clk_tck"] == c["clk_tck"] and o["denominator"] == c["denominator"] == common.COUNTS["all"],
                     "CPU tick rate or volume changed between matched arms")
                a, b = (r["ns_per_completed_get"][process] for r in (o, c))
                original_ticks, cap4_ticks = (r["ticks"][process] for r in (o, c))
                delta = (cap4_ticks - original_ticks) * 10**9 / (o["clk_tck"] * o["denominator"])
                rows["cpu-deltas"].append((traversal, arm, process, a, b, delta, common.percent(original_ticks, cap4_ticks)))
                if delta > 0:
                    regressions["cpu"].append(match | dict(process=process, original_ns_get=a, cap4_ns_get=b, delta_ns_get=delta))
    passed = sum(c["passed"] for c in checks)
    return dict(direction="cap4_minus_original", sdk_threshold_ns=SDK_LIMIT_NS, qualification=False,
                matched_arms=4, matched_arms_strictly_lower=passed, all_matches_strictly_lower=passed == 4,
                checks=checks, regressions=regressions)


def summarize(section):
    missing = [name for name in NAMES if not (section / "accepted" / name / "closed.json").is_file()]
    need(not missing, "four closed comparisons required, missing: " + ", ".join(missing))
    phase = section / SCOPE
    stage_seal, stage_registration = sha(phase / "seal.json"), sha(phase / "registration.json")
    need(read(phase / "seal.json")["registration.json"] == stage_registration, "stage registration seal differs")
    rows = {name: [] for name in FIELDS}
    previous, closed, s2_ids = [], {}, set()
    for name in NAMES:
        report, outcome, closure_hash = load_closed(section, name, previous, stage_seal, stage_registration)
        need(report["s2_id"] not in s2_ids, "S2 identity is shared by multiple comparisons")
        if previous:
            preceding = closed[previous[-1]["position"]][0]
            need(report["started_utc"] >= preceding["cleanup_utc"]
                 and all(report[k] == preceding[k] for k in ("scope", "session", "build", "authority_sha256", "build_receipt_sha256")),
                 "comparison chronology, session or build differs")
        latency_rows(rows, name, report, outcome)
        phase_rows(rows, name, report, outcome)
        common.cpu_rows(rows, name, report)
        closed[name] = report, outcome
        previous.append(dict(position=name, seal=closure_hash))
        s2_ids.add(report["s2_id"])
    return rows, contrasts(rows, closed) | {"closed_positions": previous}


def write_tables(output, rows, effect):
    output.mkdir()
    for name, fields in FIELDS.items():
        with (output / f"{name}.csv").open("x", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream, lineterminator="\n")
            writer.writerow(fields.split())
            writer.writerows(rows[name])
    with (output / "effect.json").open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(effect, stream, indent=2, allow_nan=False)
        stream.write("\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("section", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    section = args.section.resolve(strict=True)
    need(section.is_dir() and not args.output.exists() and not args.output.is_symlink(), "new output directory required")
    rows, effect = summarize(section)
    write_tables(args.output, rows, effect)
    print(", ".join(f"{name}.csv {len(rows[name])}" for name in FIELDS))
    print(f"matched arms strictly lower: {effect['matched_arms_strictly_lower']}/{effect['matched_arms']}")


if __name__ == "__main__":
    main()
