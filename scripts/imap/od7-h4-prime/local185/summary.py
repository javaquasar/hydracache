"""Link format-only observations and arm metrics to the sealed registration. No issuance."""
import argparse
import csv
import json
from pathlib import Path

import common as c
from common import need, equal, emit, digest, read


def table(folder, name, rows):
    with (folder / name).open("x", encoding="utf8", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def link(p_dir, c_file, out):
    roster = c.registration()
    pdoc = read(p_dir / "verification.json")
    cdoc = read(c_file)
    equal([pdoc["scope"], pdoc["positions"], pdoc["observations_admitted"], pdoc["execution_authorized"],
           pdoc["issued_gets"], cdoc["scope"], cdoc["phase_count"], cdoc["execution_authorized"],
           cdoc["issued_gets"], cdoc["state"]],
          ["offline_shape_fixture", 15, False, False, 0, "format_fixture", 208, False, 0, "complete"],
          "require full format controls")
    with (c.DOC / "tables/positions.csv").open(encoding="utf8") as src:
        positions = list(csv.DictReader(src))
    summaries = read(p_dir / "positions.json") + cdoc["positions"]
    warm = measured = 0
    arm_rows, phases, short = [], [], []
    with (p_dir / "phases.jsonl").open(encoding="utf8") as stream:
        timeline = [json.loads(l) for l in stream]
    equal(len(timeline), 200, "P phase count")
    for pos, result in zip(positions, summaries, strict=True):
        branch, key, order = pos["kind"], pos["position"], pos["order"]
        is_p = branch == "P"
        equal([result["position"], result["stage"], pos["authority"]], [key, pos["stage"], "False"],
              "registered order")
        spec, = [s for s in roster["branches"][branch]["positions"] if s["position"] == key]
        equal([spec["order"], spec["issued_gets"], spec["execution_authorized"]], [order, 0, False],
              "registered scope")
        if pos["stage"] in ("P-short", "cal"):
            short.append(dict(pos, branch_ordinal=spec["ordinal"]+1))
        if is_p:
            equal([result["specification_sha256"], result["build_sha256"], result["source_kind"],
                   result["execution_authorized"], result["order"]],
                  [pos["specification"], pos["build"], "offline_shape_fixture", False, order], "P binding")
            events = [v for v in timeline if v["position"] == key]
        else:
            events = result["phases"]
        equal(len(events), 2*len(order), "phase count")
        for i, event in enumerate(events):
            tag = "measurement" if i%2 else "warmup"
            count = int(pos[tag])
            label = f"block-{i//2:03}-{tag}"
            if is_p:
                clock = event["clock"]
                equal([clock["released"], clock["reaped"]], [count]*2, "P drain")
                part = event["label"]
            else:
                equal(event["count"], count, "C1 rows")
                part = event["part"]
            equal([part, event["arm"]], [label, order[i//2]], "block order")
            phases.append(dict(scope="format_only", branch=branch, position=key, arm=event["arm"],
                               phase=label, count=count, specification=pos["specification"]))
            if i%2:
                measured += count
            else:
                warm += count
        for arm in "AB":
            if is_p:
                ticks = result["cpu"][arm]
                window, drain, closing = ticks["window"], ticks["drain"], ticks["gate"]
                metrics = {m["group"]+"/"+m["clock"]: m["p99_"+arm.lower()+"_ns"] for m in result["metrics"]}
            else:
                a = result["arms"][arm]
                metrics = a["p99_ns"]
                window, drain, closing = a["cpu"]["window_ticks"], a["cpu"]["drain_ticks"], ""
            equal(sorted(metrics), [g+"/"+t for g in ("F0","F1","all") for t in ("schedule","sdk")],
                  "six clocks")
            arm_rows.append(dict(scope="format_only", branch=branch, position=key, arm=arm,
                                 window_ticks=window, drain_ticks=drain, closure_ticks=closing,
                                 **{n.replace("/", "_")+"_p99_ns": metrics[n] for n in sorted(metrics)}))
    equal([len(short), len(arm_rows), len(phases), warm, measured], [7, 58, 408, 187812, 2781184],
          "complete ledger")
    equal([sum(sum(r["passed"].values()) for r in cdoc["aa"]), len(cdoc["contrasts"])], [48,24], "C1 totals")
    out.mkdir()
    table(out, "calibrations.csv", short)
    table(out, "format-phases.csv", phases)
    table(out, "format-arms.csv", arm_rows)
    emit(out / "links.json", dict(scope="format_only", positions=len(positions), phases=len(phases),
                                  arm_metrics=6*len(arm_rows), warmup=warm, measurement=measured,
                                  inputs=[digest(p_dir/n) for n in ("positions.json", "verification.json",
                                                                    "phases.jsonl")] + [digest(c_file)],
                                  registration=digest(c.ROSTER), stand_observations_admitted=False,
                                  actual_calibrations=0, issued_gets=0, execution_authorized=False))
    print("format", len(positions), len(phases), warm, measured)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("p", type=Path)
    cli.add_argument("c1", type=Path)
    cli.add_argument("out", type=Path)
    args = cli.parse_args()
    link(args.p, args.c1, args.out)
