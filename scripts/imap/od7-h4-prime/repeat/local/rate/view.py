"""Generate a self-contained, network-free viewer of the sealed rate comparison."""
import csv
import json
from pathlib import Path


def data_for_view(output):
    rates = json.loads((output/"rates.json").read_bytes())
    matched = json.loads((output/"matched.json").read_bytes())
    rounds = [dict(full=pair["full"],half=pair["half"],blocks=[]) for pair in matched]
    series, all_blocks = {}, {}
    with (output/"queues.csv").open("r", encoding="utf-8", newline="") as f:
        for x in csv.DictReader(f):
            if x["kind"] != "regular" or int(x["end_ns"])-int(x["begin_ns"]) != 500_000_000:
                continue
            block = all_blocks.setdefault((x["tag"],int(x["block"])),
                                          dict(tag=x["tag"][:3].upper(), block=int(x["block"]),
                                               arm=x["arm"], complete=x["complete"]=="True", samples={}))
            point = block["samples"].setdefault(int(x["begin_ns"]),[0,0,0,0])
            for i, label in enumerate(("starts","replies","pending_end")):
                point[i] += int(x[label])
            point[3] += 1
            series.setdefault((x["tag"],int(x["block"]),int(x["slot"])),[]).append(int(x["peak_pending"]))
    for summary,pair in zip(rounds,matched,strict=True):
        for row in pair["blocks"]:
            count = (row["end_ns"] or 0)//500_000_000
            chart = dict(index=row["block"],arm=row["arm"],n=row["n"],points=count)
            for label in ("full","half"):
                r = row[label]
                lines = [series.get((pair[label],row["block"],slot),[])[:count] for slot in range(3)]
                if count:
                    for lane, slot in zip(lines,r["slots"],strict=True):
                        if len(lane)!=count or max(lane) != slot["peak_pending"]:
                            raise ValueError("chart peak mismatch")
                chart[label] = dict(p99=r["p99_ns"],pre=r["pre_ns"],overlap=r["overlap_ns"],
                                    end=r["remainder_ns"],earlier=r["earlier"],whole=r["full_window"],lines=lines)
                if r["pre_ns"]+r["overlap_ns"]+r["remainder_ns"]!=r["p99_ns"]:
                    raise ValueError("rank split mismatch")
            summary["blocks"].append(chart)
    cases = []
    for r in rates["runs"]:
        gate = r.get("admission")
        p = gate["ranks"]["all"]["reply_from_schedule"] if gate else None
        cases.append(dict(tag=r["tag"][:3].upper(), percent=r["rate_percent"], status=r["status"],
                          count=r["measured"], peak=r.get("peak"), stop=r.get("stop",{}).get("id"),
                          a=p["a_ns"] if p else None, b=p["b_ns"] if p else None,
                          cpu=gate["cpu_passed"] if gate else None,ranks=gate["ranks_passed"] if gate else None))
    for block in all_blocks.values():
        previous, samples = 0, []
        for begin, (starts, replies, pending, n_slots) in block["samples"].items():
            if n_slots != 3 or previous+starts-replies != pending or begin != len(samples)*500_000_000:
                raise ValueError("chart flow mismatch")
            samples.append([starts,replies,pending])
            previous = pending
        block["samples"] = samples
    return dict(levels=rates["levels"], cases=cases, matches=rounds, blocks=list(all_blocks.values()))


def render(output):
    data = json.dumps(data_for_view(output),ensure_ascii=False,separators=(",",":"),allow_nan=False)
    template = Path(__file__).with_name("viewer.html").read_text("utf-8")
    if "<" in data or template.count("__DATA__") != 1:
        raise ValueError("invalid view data")
    with (output/"overview.html").open("x", encoding="utf-8", newline="\n") as f:
        f.write(template.replace("__DATA__",data))
