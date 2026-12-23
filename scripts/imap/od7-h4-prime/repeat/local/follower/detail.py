"""Within-window controls. CPU samples remain phase-level and cover their own read edges."""
import argparse
import gzip
import json
from pathlib import Path
import tarfile
from bisect import bisect_right
from anchor import KIT, RUNS, pins, read, require, sha
from calculate import stages, table
from metrics import Slot, NS, windows
from blocks import clock_bridge, unique
import resources


def processor(tar, series):
    require(sha(tar) == series["sha256"], "changed CPU source")
    groups, native = {}, {}
    with tarfile.open(tar, "r|gz") as stream:
        for entry in stream:
            n = entry.name
            if n == "evidence/run.json":
                roster = json.loads(stream.extractfile(entry).read())["processes"]
            if n.startswith("evidence/block-"):
                doc = json.loads(stream.extractfile(entry).read())
                w = doc["measurement"]
                g = dict(clock_start_mono_ns=w["clock"]["start_mono_ns"], window_end_ns=w["window_end_ns"],
                         drain_end_ns=w["phase"]["elapsed_ns"],
                         clock_bridge=clock_bridge(w["clock"], unique(w["releases"], "id")))
                groups[doc["index"]] = g, w["resources"]
                del w, doc
            if n.startswith("evidence/cpu-block-") and n.endswith("-measurement.json"):
                witness = json.loads(stream.extractfile(entry).read())
                native[witness["block_index"]] = witness
    require(len(groups) == len(series["blocks"]) and set(groups) == set(native), "missing CPU block")
    return [resources.native(*groups[i], native[i], roster) for i in range(len(groups))]


def cpu_data(series, cpu, history):
    for block, g in zip(series["blocks"], cpu, strict=True):
        i = block["index"]
        require(not g["missing"], "missing CPU thread")
        if series["tag"].startswith("t12"):
            for name in ("scheduler", "process", "native_cpu_passed"):
                require(g[name] == history[i][name], "T12 CPU reference mismatch")
        for thread, witness in sorted(g["scheduler"].items()):
            for phase in ("issue", "drain"):
                q = phase == "drain"
                elapsed = (block["elapsed"]-block["end"]) if q else block["end"]
                left, right = witness["offsets_ns"][int(q):int(q)+2]
                yield dict(run=series["tag"][:3].upper(), block=i, arm=block["arm"], phase=phase,
                           thread=thread, elapsed_ns=elapsed, **witness[phase],
                           start_lo=left[0], start_hi=left[1], end_lo=right[0], end_hi=right[1],
                           native_passed=g["native_cpu_passed"])


def busy_islands(timeline):
    demand = []
    for left, right in timeline.gaps:
        if demand and demand[-1][1] == left:
            demand[-1] = (demand[-1][0], right)
        else:
            demand.append((left, right))
    return demand


def service_gap(model, spans):
    """Longest no-completion stretch within guaranteed demand on the server clock."""
    best = None
    stamps = model.busy.y
    exposure = 0
    for a, b in spans:
        if b <= a:
            continue
        exposure += b-a
        left = a
        points = stamps[bisect_right(stamps, a):bisect_right(stamps,b-1)]
        for right in points + [b]:
            if best is None or right-left > best[0]:
                best = (right-left, left, right, left == a, right == b)
            left = right
    if best is None:
        return dict(guaranteed_ns=0)
    duration, left, right, start_edge, end_edge = best
    return dict(guaranteed_ns=exposure, no_done_ns=duration, gap_left_server=left, gap_right_server=right,
                gap_left_client_lo=left-model.hi, gap_left_client_hi=left-model.lo,
                gap_left_cut=start_edge, gap_right_cut=end_edge,
                gap_service=model.busy.in_window(left, right), gap_read=model.read.in_window(left, right))


def local_control(row, model, records):
    # A previous dispatch counts here only if the entire call ended before the current dispatch.
    c = row
    auth = model.mapping[c["id"]]
    result = {}
    for start in ("start", "request"):
        if start not in c:
            continue
        left = c[start] + model.hi
        right = auth["dispatch"]
        prior = [r for r in records if r["done"] > left and r["done"] <= right]
        service = [r["done"]-max(left, r["dispatch"]) for r in prior]
        read_time = sum(max(0, r["read_state"]-max(left, r["begin"])) for r in prior)
        require(sum(service) == model.busy.in_window(left, right) and
                read_time == model.read.in_window(left, right), "wrong clipped predecessor time")
        result.update({start+"_"+key: val for key, val in
                       [("pre_min", right-left), ("previous",len(prior)),
                        ("service_min",sum(service)), ("read_min",read_time),
                        ("largest_overlap",max(service,default=0))]})
    result.update(service_gap(model, [(c.get("request",c["start"])+model.hi,auth["dispatch"])]))
    return result


def subgroups(data, results):
    archived = pins(163)
    require(sha(Path(resources.__file__)) == archived["reader_hashes"]["resources.py"] and
            sha(KIT/"od7-local-163/resources.json") == archived["outputs"]["resources.json"],
            "resource reader or witness changed")
    old, = [v for v in read(KIT/"od7-local-163/resources.json") if v["tag"].startswith("t12")]
    history = {p["index"]:p for p in old["phases"] if p["phase"]=="measurement"}
    cpu, inner, overlaps = [], [], []
    for num in range(5,13):
        label = f"t{num:02d}"
        series = read(data/(label+".json"))
        cpu.extend(cpu_data(series, processor(RUNS/(series["tag"]+".tar.gz"), series), history))
        for b in series["blocks"]:
            if not b["marked"]:
                continue
            index = b["index"]
            file = data/f"{label}-{index}.jsonl.gz"
            require(sha(file)==b["sha256"], "incorrect input")
            with gzip.open(file, "rb") as f:
                calls = [json.loads(next(f)) for _ in range(b["success"])]
                records = [json.loads(line) for line in f]
            slow = sorted((c for c in calls if c["schedule"] < NS),
                          key=lambda c: (c["reply"]-c["schedule"], c["id"]))[1728:]
            for slot in range(3):
                ss = [v for v in records if v["slot"] == slot]
                cc = [c for c in calls if c["slot"] == slot]
                m = Slot(cc, ss, bool(b["identities"]))
                meta = dict(run=label.upper(),block=index,slot=slot)
                if m.mapping:
                    for rank, c in enumerate(slow, 1729):
                        if c["slot"] == slot:
                            overlaps.append(dict(**meta, rank=rank, id=c["id"], **local_control(c, m, ss)))
                demand = busy_islands(m.timeline)
                summaries = [stages(v) for v in ss]
                for kind, a, end in windows(b["end"], b["elapsed"], b["stopped"]):
                    low = bisect_right(m.busy.y, a+m.hi)
                    high = bisect_right(m.busy.y, end+m.lo)
                    cohort = summaries[low:high]
                    # Cohort selected by definite completion, rather than fractional attribution.
                    # Its first dispatch may have begun before the left boundary.
                    row = dict(**meta, kind=kind, a_ns=a, b_ns=end, n=len(cohort))
                    for metric in ("dispatch_to_done", "begin_to_read_state", "done_to_poll",
                                   "begin_to_request_tx", "request_step_to_response_tx",
                                   "paired_unattributed","selected_heartbeat_round",
                                   "request_step_lock","request_step_work","request_step_ready"):
                        vals = [v[metric] for v in cohort if metric in v]
                        row[metric+"_n"] = len(vals)
                        row[metric+"_sum_ns"] = sum(vals)
                    row.update(service_gap(m, ((max(a,beg)+m.hi,min(end,stop)+m.lo)
                                               for beg,stop in demand if beg < end and stop > a)))
                    inner.append(row)
        print(label, "validated clock joins and CPU", flush=True)
    require(len(overlaps)==558 and len(cpu)==504, "control coverage")
    table(results, "cpu.csv", cpu)
    table(results, "predecessors.csv", sorted(overlaps,key=lambda r:(r["run"],r["block"],r["rank"])))
    table(results, "completed.csv", inner)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    subgroups(args.folder, args.output)
