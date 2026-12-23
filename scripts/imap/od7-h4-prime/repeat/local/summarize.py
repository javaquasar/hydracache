"""Produce public, address-free tables from verified local §162 raw archive replays."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import sys
import tarfile

sys.path.insert(0, str(Path(__file__).resolve().parent / "audit"))
from local_audit import check
from partial_stop import replay


def read(path):
    return json.loads(path.read_bytes())


def save(path, data):
    with path.open("x", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, sort_keys=True, indent=2, ensure_ascii=False)
        f.write("\n")


def digest(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def timer_table(work, output):
    registry = read(work / "registration-timer.json")
    cases = {spec["tag"]:spec for spec in registry["matrix"]}
    rows = []
    for group in ("02", "03", "04"):
        for path in sorted((work / ("start-"+group)).glob("*.json")):
            r = read(path)
            native = r["evidence"]
            name = r["tag"]
            side = read(work / "runs" / (name+".json"))
            check(r["archive_sha256"] == side["sha256"] == digest(work / "runs" / (name+".tar.gz")),
                  "startup archive differs")
            check(native["blocks"] == 0 and not native["preload_present"] and native["sealed"], "not startup only")
            result = dict(tag=name, archive_sha256=r["archive_sha256"], member_delay_ms=r["plan"]["delays_ms"],
                          barrier=r["plan"]["barrier"], admitted=native["startup_only_passed"],
                          observed=native.get("owners-initial"), stable=native.get("owners-stable"),
                          strict_attempts=r["early_attempts"], ambiguous=r["ambiguous"],
                          vote_counts=r["vote_counts"], missing_witnesses=r["missing_evidence"])
            if group == "04":
                receipt = side["receipt"]
                timer = r["timer"]
                variant = cases[name]["pos"]
                check(receipt["overlay_sha256"] == registry["overlays"][receipt["build"]]
                      and receipt["runner_sha256"] == registry["pins"]["run.py"]
                      and timer["gate_placement"] == ("before_timer" if variant == "early" else "after_first_poll"),
                      "timer variant or registration differs")
                ticks = [timer["timers"][str(i)] for i in range(3)]
                result.update(gate=timer["gate_placement"], ticks=ticks,
                              expired_by_slot=[len(z["proved_debt"]) for z in ticks],
                              uncertain_by_slot=[len(z["uncertain_debt"]) for z in ticks],
                              calls_by_slot=[z["tick_calls"] for z in ticks],
                              returns_by_slot=[z["tick_returns"] for z in ticks],
                              role_swaps_rejected=len(r.get("owner_controls", {}).get("role_swaps_rejected", [])))
            rows.append(result)
    check(len(rows) == 20 and [r["tag"] for r in rows[10:]] == list(cases), "incomplete startup registration")
    save(output / "startup.json", dict(qualification=False, planned_gets=0, rows=rows))


def count_partial(work, tag, output):
    path = work / "runs" / (tag+".tar.gz")
    report = replay(path)
    totals, failures = Counter(), []
    for block in report["blocks"]:
        for name, phase in block["phases"].items():
            for field in ("successful", "issued", "planned", "released", "reaped"):
                totals[name+"_"+field] += phase[field]
            if phase["first_failure_id"] is not None:
                ident = phase["first_failure_id"]
                reason = phase["terminal_failures"].get(str(ident), {})
                failures.append(dict(index=block["index"], phase=name, id=ident, kind=reason.get("kind"),
                                     limit=reason.get("limit"), successful=phase["successful"],
                                     sdk_rows=phase["sdk_rows"], sdk_duplicates=phase["duplicate_sdk_ids"]))
    with tarfile.open(path, "r:gz") as archive:
        for fail in failures:
            index, phase = fail["index"], fail["phase"]
            block = json.load(archive.extractfile(f"evidence/block-{index:03d}.json"))
            name = f"evidence/quickack-block-{index:03d}-{phase}.json"
            if name not in archive.getnames():
                continue
            receipt = json.load(archive.extractfile(name))
            slots = receipt["slots"]
            actual = Counter(op["endpoint_slot"] for op in block[phase]["phase"]["attempts"]
                             if op["issue"] is None and op["primary"]["issue"] is None
                             and op["primary"]["reply_ns"] is not None)
            diff = [{k:z["after"]["value"][k] - z["before"]["value"][k] for k in z["after"]["value"]}
                    for z in slots]
            fail.update(quickack_passed=receipt["passed"], expected=[z["expected_values"] for z in slots],
                        successful_by_slot=[actual[z["slot"]] for z in slots], value_deltas=diff,
                        error_free_on_successful_values=all(
                            c["attempts"] == c["successes"] == actual[z["slot"]]
                            and c["failures"] == c["skipped"] == c["unbound"] == 0
                            for c,z in zip(diff,slots,strict=True)))
    return dict(blocks=len(report["blocks"]), counts=dict(totals), failures=failures)


def recorder_table(work, folder, output):
    manifest = read(folder / "summary.json")
    check(manifest["registration_sha256"] == digest(work / "registration-matrix.json"), "matrix drift")
    rows = []
    for case in manifest["rows"]:
        tag = case["tag"]
        result = {k:case[k] for k in ("tag", "mask", "mode", "rev", "status")}
        rows.append(result)
        if case["status"] == "unissued":
            continue
        row = read(folder / (tag+".json"))
        side = read(work / "runs" / (tag+".json"))
        check(side["sha256"] == row["archive_sha256"] == digest(work / "runs" / (tag+".tar.gz")),
              "recorder archive differs")
        result["archive_sha256"] = row["archive_sha256"]
        result["whole_process_cpu"] = side["receipt"]["cpu_with_drain"]
        if row["status"] == "technical_stop":
            result["partial"] = count_partial(work, tag, output)
            continue
        check(row["status"] in {"not_admitted", "verified"}, "ineligible audit")
        native = read(work / "audit-01" / (tag+".json"))
        binding = read(work / "audit-01" / (tag+"-schedule.json"))
        check({k:v for k,v in row.items() if k != "historical_schedule"} == native
              and binding == row["historical_schedule"] and binding["checked_measured_slots"]
              and len(binding["window_comparisons"]) == 16, "independent replay drift")
        events, sends = Counter(), Counter()
        for w in row["windows"]:
            events.update(w["events"])
            sends.update(w["sends"].get("counts", {}))
        check(sends["send_started"] == sends["send_cancelled"] + sends["send_finished"],
              "unaccounted send events")
        for field in ("measured", "warmup", "six_p99", "cpu_ticks", "cpu_within_20_percent",
                      "marker_p99_pass", "term", "owner_boundaries"):
            result[field] = row[field]
        result.update(raw_events=dict(events), raw_rows=sum(events.values()),
                      joins=sum(w["joins"] for w in row["windows"]), observational_ids=sum(w["ids"] for w in row["windows"]),
                      matched_schedule_windows=len(binding["window_comparisons"]),
                      passed_p99=sum(metric["within_5_percent"] for pair in row["six_p99"].values()
                                     for metric in pair.values()))
    save(output / "recorder.json", dict(qualification=False, rows=rows, matched_pairs=manifest["comparisons"]))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("work", type=Path)
    cli.add_argument("audit", type=Path)
    cli.add_argument("output", type=Path)
    args = cli.parse_args()
    args.output.mkdir()
    timer_table(args.work, args.output)
    recorder_table(args.work, args.audit, args.output)
