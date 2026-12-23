"""Generate a standalone, offline-only viewer of all §165 positions and the paired comparisons."""
import json
from pathlib import Path


def chart_data(result, compared, histories):
    cases, blocks, pairs = [], [], []
    for r,h in zip(result["results"],histories,strict=True):
        tag = r["tag"][:3].upper()
        gate = r.get("admission")
        p = gate["ranks"]["all"]["reply_from_schedule"] if gate else None
        cases.append(dict(tag=tag,width=r["connections_per_slot"],status=r["status"],count=r["measured"],
                          peak=r.get("peak"),stop=r.get("stop",{}).get("id"),
                          a=p["a_ns"] if p else None,b=p["b_ns"] if p else None,
                          cpu=gate["cpu_passed"] if gate else None,ranks=gate["ranks_passed"] if gate else None))
        for phase in h["phases"]:
            groups = {"all":[], **{str(i):[] for i in range(3)}}
            for lane in phase["lanes"]:
                groups[f'{lane["slot"]}.{lane["lane"]}']=[]
            for interval in phase["intervals"]:
                if interval["end_ns"]-interval["begin_ns"]!=500_000_000:
                    continue
                def add(key,flow):
                    groups[key].append([flow[n] for n in ("starts","replies","pending_end","peak_pending")])
                add("all",interval["all"])
                for slot in interval["slots"]:
                    add(str(slot["slot"]),slot)
                for lane in interval["lanes"]:
                    add(f'{lane["slot"]}.{lane["lane"]}',lane)
            blocks.append(dict(tag=tag,block=phase["index"],arm=phase["arm"],complete=phase["full"],
                               peak=phase["peak_active"],groups=groups))
    for pair in compared:
        data=dict(one=pair["one"],two=pair["two"],blocks=[])
        for b in pair["blocks"]:
            chart=dict(index=b["block"],arm=b["arm"],n=b["n"],points=b["slices"])
            for width,key in enumerate(("one","two"),start=1):
                tag=pair[key][:3].upper()
                record=next(x for x in blocks if x["tag"]==tag and x["block"]==b["block"])
                lines=[[row[3] for row in record["groups"][str(slot)][:b["slices"]]] for slot in range(3)]
                if b["slices"] and max(map(max,lines))!=b[key]["flow"]["peak_slot"]:
                    raise ValueError("unexpected plotted peak")
                w=b[key]["rank"]
                chart[key]=dict(p99=b[key]["p99_ns"],pre=w["pre_sdk_ns"],overlap=w["lane_overlap_ns"],
                                end=w["lane_remaining_ns"],earlier=w["lane_older"],lines=lines,
                                slotOverlap=w["slot_overlap_ns"],slot=w["slot"],lane=w["lane"],id=w["id"],
                                whole=record["complete"])
                if w["pre_sdk_ns"]+w["lane_overlap_ns"]+w["lane_remaining_ns"]!=b[key]["p99_ns"]:
                    raise ValueError("unbalanced rank split")
            data["blocks"].append(chart)
        pairs.append(data)
    return dict(levels=result["levels"],cases=cases,blocks=blocks,matches=pairs,
                common=result["comparison"]["common"])


def render(dest,result,compared,timelines):
    payload=json.dumps(chart_data(result,compared,timelines),ensure_ascii=False,separators=(",",":"),allow_nan=False)
    template=Path(__file__).with_name("viewer.html").read_text("utf-8")
    if "<" in payload or template.count("__DATA__")!=1:
        raise ValueError("bad inline report")
    with (dest/"overview.html").open("x", encoding="utf-8",newline="\n") as f:
        f.write(template.replace("__DATA__",payload))
