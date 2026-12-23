"""Compare the independent primary-data replay against a saved candidate."""
import argparse
from collections import Counter
import json
from pathlib import Path


def load(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def compare(candidate, baseline):
    counts, differences = Counter(), []
    context = "inventory"

    def check(group, field, actual, expected):
        counts[group] += 1
        if actual != expected:
            differences.append(dict(scope=context, field=field, actual=actual, expected=expected))

    positions = load(candidate / "positions.json")
    blocks = {}
    for item in load(candidate / "blocks.json"):
        key = (item["label"], item["timing"]["index"])
        check("inventory", "unique candidate block", key in blocks, False)
        blocks[key] = item
    ids = {x["tag"].split("-")[0].upper() for x in baseline["trials"]}
    check("inventory", "position IDs", sorted(positions), sorted(ids))
    expected_blocks = {(x["tag"].split("-")[0].upper(), b["index"])
                       for x in baseline["trials"] for b in x["blocks"]}
    check("inventory", "block IDs", sorted(blocks), sorted(expected_blocks))
    for pos in baseline["trials"]:
        label = pos["tag"].split("-")[0].upper()
        context = label
        if label not in positions:
            continue
        p = positions[label]
        for field in ("tag", "section", "build", "order", "width", "sha256"):
            check("profile", field, p[field], pos[field])
        check("coverage", "reached blocks", p["reached"], len(pos["blocks"]))
        check("coverage", "unreached blocks", p["unreached"], pos["missing_blocks"])
        check("coverage", "measurement success total", p["success"],
              sum(x["measurement"]["windows"]["all"]["successful"] for x in pos["blocks"]))
        for block in pos["blocks"]:
            index = block["index"]
            context = f"{label}/block-{index:03d}"
            if (label, index) not in blocks:
                continue
            candidate_block = blocks[(label, index)]
            timing, audit = candidate_block["timing"], candidate_block["audit"]
            check("coverage", "native_passed", timing["native_passed"], block["passed"])
            check("profile", "arm", timing["arm"], block["arm"])
            limit = timing["warmup_to_measurement"]["actual_gap_ns"]
            observed_gap = block["gaps_ns"]["producer"]
            check("clock", "producer gap in bridged range",
                  limit["min_ns"] <= observed_gap <= limit["max_ns"], True)
            for phase in ("warmup", "measurement"):
                context = f"{label}/block-{index:03d}/{phase}"
                raw, other = block[phase], timing[phase]
                for field in ("window_end_ns", "elapsed_ns", "drain_ns"):
                    check("coverage", field, other[field], raw[field])
                check("coverage", "phase observations", other["observed_attempts"],
                      raw["windows"]["all"]["observed"])
                check("coverage", "successful", audit[phase]["successes"], raw["windows"]["all"]["successful"])
                check("coverage", "failure ID", audit[phase]["refusal_id"], raw["first_failure_id"])
                check("clock", "producer mono time", other["first_producer_release_mono_ns"],
                      raw["first_producer_mono_ns"])
                check("clock", "last SDK reply mono time", other["clock_start_mono_ns"]+other["last_reply_ns"],
                      raw["last_sdk_reply_mono_ns"])
                native = raw["cpu_ticks"]
                issue = [x["total_ticks"] for x in native["window"]["processes"]]
                total = [x["total_ticks"] for x in native["drained"]["processes"]]
                drain = [b-a for a, b in zip(issue, total, strict=True)]
                for field, a in [("issue", issue), ("total", total), ("drain", drain)]:
                    check("cpu", field, audit[phase]["cpu"]["process_ticks"][field], a)
                cohorts = {"all": raw["windows"]["all"]} if phase == "warmup" else {
                    "first_1024": raw["windows"]["ids_1024"],
                    "scheduled_lt_1s": raw["windows"]["scheduled_lt_1s"],
                    **raw["scheduled_halves"]}
                for key, expectation in cohorts.items():
                    cohort = other["cohorts"][key]
                    for a, b in [('expected', 'planned'), ('observed', 'observed'),
                                 ('successful', 'successful'), ('after_1s', 'late_replies_after_1s')]:
                        check("cohorts", f"{key}/{a}", cohort[a], expectation[b])
                    rank = expectation["reply_p99"]
                    for a, b in [('p99_rank', 'rank'), ('p99_total_ns', 'value_ns')]:
                        check("rank", f"{key}/{a}", cohort[a], rank[b])
                    for field in ("slot", "id"):
                        check("rank", f"{key}/{field}", cohort["p99_operation"][field], rank[field])
                    check("rank", f"{key}/producer", cohort["p99_producer_lag_ns"],
                          expectation["producer_lag_p99"]["value_ns"])
                check("sdk", "window count", len(other["half_second_windows"]), len(raw["observed_half_seconds"]))
                for win, independent in zip(other["half_second_windows"], raw["observed_half_seconds"]):
                    check("sdk", "window endpoint", win["observed_end_ns"], independent["end_ns"])
                    check("sdk", "complete window", win["complete"], independent["complete"])
                    for item in independent["groups"]:
                        group = item["group"]
                        values = win["all"] if group == "all" else win["by_slot"][group]
                        for field in ('starts', 'replies', 'pending', 'pending_oldest_age_ns'):
                            expect = item["age_ns"] if field == "pending_oldest_age_ns" else item[field]
                            check("sdk", f"{independent['end_ns']}/{group}/{field}", values[field], expect)
                expected_growth = {k: raw["sustained_growth"].get(k) for k in ("all", "0", "1", "2")}
                check("sustained_growth", "two positive full windows",
                      other["accumulation"]["first_sustained_by_group"], expected_growth)
    return dict(passed=not differences, checks=dict(sorted(counts.items())), total=sum(counts.values()),
                failed=len(differences), differences=differences)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    result = compare(args.candidate, load(args.baseline))
    with args.output.open("x", encoding="utf-8") as output:
        json.dump(result, output, indent=2)
        output.write("\n")
    print(f"{result['total']} comparisons, {result['failed']} differences")
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
