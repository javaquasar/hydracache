"""Descriptive post-hoc check of planned same-owner spacing, never actual poll order."""
import argparse
from collections import Counter
import gzip
import hashlib
import json
from pathlib import Path


def check(ok, why):
    if not ok:
        raise ValueError(why)


def distances(slots):
    positions = {}
    gap = {}
    for i, slot in enumerate(slots):
        check(slot["id"] == i and slot["owner"] == slot["endpoint"] and slot["operation"] == "get",
              "invalid plan")
        owner = slot["owner"]
        if owner in positions:
            gap[positions[owner]] = i - positions[owner]
        positions[owner] = i
    return gap


def observe(root, row):
    run = row["id"]
    native = root / "controller-01" / ("campaign-" + row["scope"][-2:]) / run / "archive/data/evidence"
    raw = (native / "plan.json").read_bytes()
    plan = json.loads(raw)
    slots = plan["slots"]
    gap = distances(slots)
    cycle = [slot["partitions"][0] for slot in slots[:271]]
    check(len(slots) == 12288 and plan["seed"] == 75007 and sorted(cycle) == list(range(271)) and
          all(s["partitions"] == [cycle[i % 271]] and s["owner"] == plan["placement"]["primary"][cycle[i % 271]]
              for i, s in enumerate(slots)) and len(gap) == 12285, "plan cycle, owner or block tail")
    trace = root / "coordinator-01" / (run + "-next-02") / "observations.jsonl.gz"
    strict = {}
    if row["scope"].endswith("03"):
        with gzip.open(trace, "rt", encoding="utf-8") as f:
            for line in f:
                r = json.loads(line)
                if (r["reason"] == "same_packet" and r["outstanding_class"] == "previous_reply_data"
                        and r["write_ack_tx_order"] and r["next_poll_to_packet_ns"][0] > 0):
                    key = (r["block"], r["id"])
                    check(key not in strict, "duplicate strict witness")
                    strict[key] = r
    arms = {"A": [], "B": []}
    digest = hashlib.sha256(raw).hexdigest()
    for block, arm in enumerate("ABBABAAB"):
        doc = json.loads((native / f"block-{block:03}.json").read_bytes())
        check(doc["plan_sha256"] == digest and doc["passed"] and doc["arm"] == arm and
              doc["index"] == block and doc["placement_stable"], "block identity")
        rows = doc["measurement"]["phase"]["attempts"]
        check(len(rows) == len(slots) and sorted(r["id"] for r in rows) == list(range(len(slots))),
              "not the same set of measured slots")
        for r in rows:
            i = r["id"]
            check(r["endpoint_slot"] == r["owner_slot"] == slots[i]["owner"] and
                  r["issue"] is None and r["primary"]["issue"] is None, "foreign or unsuccessful GET")
            arms[arm].append((r["primary"]["reply_ns"] - r["scheduled_ns"], block, i))
    out = {}
    for arm, timings in arms.items():
        timings.sort()
        p99 = timings[48660][0]
        check(len(timings) == 49152 and p99 == row["p99_ns"]["all"]["reply_from_schedule"][arm.lower()+"_p99_ns"],
              "independent p99 differs")
        check(timings[48661][0] > p99, "ambiguous rank boundary")
        tail = timings[48661:]
        selected = [(b, i) for _, b, i in tail if (b, i) in strict]
        check(all(strict[b, i]["arm"] == arm and strict[b, i]["latency_ns"] == t
                  for t, b, i in tail if (b, i) in strict), "different raw and strict records")
        out[arm] = {"schedule_p99_ns": p99,
                    "tail_planned_steps": dict(Counter(str(gap.get(i, "end")) for _, _, i in tail)),
                    "strict_ack_carrier": len(selected),
                    "strict_successor_is_next_planned_owner_id": sum(
                        i in gap and strict[b, i]["next_id"] == i + gap[i] for b, i in selected),
                    "strict_actual_id_delta": dict(Counter(str(strict[b, i]["next_id"] - i) for b, i in selected))}
        if not row["scope"].endswith("03"):
            for name in list(out[arm]):
                if name.startswith("strict_"):
                    del out[arm][name]
    check(sum(v.get("strict_ack_carrier", 0) for v in out.values()) == len(strict), "non-tail strict witness")
    return {"plan_sha256": digest, "planned_steps_per_block": dict(Counter(str(v) for v in gap.values())),
            "ends_per_block": 3, "arms": out}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    reg = json.loads((args.root / "coordinator-01/ax42-registry.json").read_bytes())
    rows = [r for r in reg["attempts"] if r["measured"] == 98304 and "-c1-" not in r["id"]]
    results = {r["id"]: observe(args.root, r) for r in rows}
    check(len(results) == len(rows) == 6, "not all paced rows")
    with args.output.open("x", encoding="utf-8", newline="\n") as f:
        json.dump({"scope": "post-hoc, same-owner planned spacing per block, stock paced GET",
                   "rows": results}, f, indent=2, sort_keys=True)
        f.write("\n")


if __name__ == "__main__":
    main()
