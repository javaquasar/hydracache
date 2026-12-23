"""Cross-check the independent reader and calculate bounds and observed rates."""
import argparse
from collections import defaultdict, Counter
import csv
import gzip
import json
from pathlib import Path
from anchor import emit, pins, read, require, sha
from metrics import Slot, NS, windows, stages


def table(folder, name, rows):
    fields = list(dict.fromkeys(k for row in rows for k in row))
    with (folder/name).open("x", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def summary(records):
    metrics = defaultdict(list)
    for r in records:
        for name, value in stages(r).items():
            metrics[name].append(value)
    report = {}
    for key, values in metrics.items():
        values.sort()
        n = len(values)
        report[key] = dict(n=n, negative=sum(v < 0 for v in values), sum_ns=sum(values),
                           p50_ns=values[(n-1)//2], p99_ns=values[(99*n-1)//100])
    return report


def select(rows, n):
    if n is None:
        return rows
    return [v for v in rows if v["id"] is None or v["id"] < n]


def measure(folder, reference, output):
    output.mkdir(exist_ok=False)
    for name in ("gaps.py", "flow.py"):
        key = "scripts/imap/od7-h4-prime/repeat/local/busy_intervals/"+name
        require(sha(Path(key)) == pins(167)["source_sha256"][key], "historical window module changed")
    witness = read(reference)
    require(witness["anchors"]["t12_equalities"] == 84 and len(witness["archives"]) == 8,
            "independent coverage")
    tests, differences = Counter(), []
    slots, rates, ranks, runs = [], [], [], []
    reference_plan = None

    def compare(field, a, b):
        tests[field] += 1
        if a != b:
            differences.append(dict(**meta, field=field, computed=a, independent=b))

    for num in range(5, 13):
        label = f"t{num:02d}"
        run = read(folder/(label+".json"))
        ref = witness["archives"][run["tag"]]
        for block in run["blocks"]:
            i = block["index"]
            meta = dict(run=label.upper(), block=i, mode=run["mode"], mask=run["mask"], arm=block["arm"])
            ref_block = ref["blocks"][str(i)]
            for key in ("sha256","mode","mask","exit_code"):
                compare("run."+key, run[key], ref[key])
            for key, value in (("success", block["success"]), ("elapsed_ns", block["elapsed"]),
                               ("window_end_ns", block["end"]), ("arm", block["arm"]),
                               ("binding_count", block["identities"] or None),
                               ("passed", not block["stopped"]), ("marked", block["marked"]),
                               ("issues", {"in_flight_limit":1} if block["stopped"] else {})):
                compare("block."+key, value, ref_block[key])
            compressed = folder/f"{label}-{i}.jsonl.gz"
            require(sha(compressed) == block["sha256"], "call table changed")
            with gzip.open(compressed, "rb") as f:
                calls = [json.loads(next(f)) for _ in range(block["success"])]
                records = [json.loads(line) for line in f]
            plan = [(c["schedule"], c["slot"]) for c in calls]
            if reference_plan is None:
                reference_plan = plan
            require(plan == reference_plan[:len(plan)], "different scheduled slot plan")
            require(len(records) == len(calls)*block["marked"], "missing service row")
            sources = []
            for slot in range(3):
                ss = [v for v in records if v["slot"] == slot]
                cc = [c for c in calls if c["slot"] == slot]
                model = Slot(cc, ss, bool(block["identities"]))
                sources.append(model)
                if not ss:
                    continue
                target = ref_block["slots"][slot]
                compare("slot", slot, target["slot"])
                compare("n", len(ss), target["n"])
                for cohort, size in (("metrics",None), ("prefix_4059",4059)):
                    sub = select(ss, size)
                    results = summary(sub)
                    for key, values in target[cohort].items():
                        if key == "first_heartbeat_tx_to_response_tx":
                            # The independent reader permits multiple sends. The scalar decoder censors them.
                            continue
                        for f, v in values.items():
                            compare(cohort+"."+key+"."+f, results.get(key, {}).get(f), v)
                    row = dict(**meta, slot=slot, cohort=cohort, n=len(sub),
                               offset_lo=model.lo, offset_hi=model.hi)
                    for key, v in results.items():
                        slots.append(dict(**row, metric=key, **{k if k!="n" else "present":x for k,x in v.items()}))
            all_windows = list(windows(block["end"], block["elapsed"], block["stopped"]))
            for kind, a, b in all_windows:
                for s, m in enumerate(sources):
                    rates.append(dict(**meta, slot=s, kind=kind, **m.window(a,b)))
            first = sorted((c for c in calls if c["schedule"] < NS), key=lambda c: (c["reply"]-c["schedule"], c["id"]))
            require(len(first) == 1746, "first-second population")
            for rank, c in enumerate(first[1728:], 1729):
                observed = sources[c["slot"]].rank(c)
                ranks.append(dict(**meta, rank=rank, **observed))
                if rank == 1729:
                    w = ref_block["first_second_p99"]
                    for key, value in w.items():
                        if key == "server":
                            for name, x in value.items():
                                if name != "first_heartbeat_tx_to_response_tx":
                                    compare("rank."+name, observed.get(name), x)
                        else:
                            compare("rank."+key, dict(observed, n=len(first),start_ns=c["start"],
                                                       reply_ns=c["reply"]).get(key), value)
                    runs.append(dict(**meta, **{k:v for k,v in block.items() if k not in
                                                     ("raw_slices","arm","index","marked","sha256")},
                                     id=c["id"], slot=c["slot"], p99_ns=observed["latency_ns"]))
            print(label, i, len(records), "differences",len(differences), flush=True)
    require(len(runs) == 63 and len(ranks) == 63*18 and len({r["plan"] for r in runs}) == 1, "counts")
    table(output, "blocks.csv", runs)
    table(output, "stages.csv", slots)
    table(output, "windows.csv", rates)
    table(output, "ranks.csv", ranks)
    emit(output/"comparison.json", dict(tests=tests, total=sum(tests.values()), differences=differences,
                                         failed=len(differences), t12_anchor_checks=84))
    require(not differences, "independent comparisons failed")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("folder", type=Path)
    p.add_argument("reference", type=Path)
    p.add_argument("output", type=Path)
    args = p.parse_args()
    measure(args.folder, args.reference, args.output)
