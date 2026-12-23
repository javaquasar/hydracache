"""Audit CPU windows, separate drain and summarize the optional Linux samples."""
import hashlib
import json
from pathlib import Path
import re
import tarfile

from blocks import require


BOUND = ("before", "window_end", "after")
ROLES = ("generator", "f0", "f1", "leader")
NATIVE = re.compile(r"evidence/(?:block-\d{3}|cpu-block-\d{3}-(?:measurement|warmup))\.json")


def load(path, pin):
    """Call after blocks.audit_run has validated the complete inner file inventory."""
    with path.open("rb") as stream:
        require(hashlib.file_digest(stream, "sha256").hexdigest() == pin, "unbound resource data")
    result = {}
    with tarfile.open(path, "r|gz") as archive:
        for name in archive:
            if NATIVE.fullmatch(name.name) or name.name in ("control/scheduler-163.json", "evidence/run.json"):
                with archive.extractfile(name) as f:
                    val = json.load(f)
                if name.name.startswith("evidence/block-"):
                    val = {period: val[period]["resources"] for period in ("warmup", "measurement")
                           if val.get(period) and val[period].get("phase")}
                result[name.name] = val
    return result


def differences(a, b, keys):
    result = {key: b[key]-a[key] for key in keys}
    require(min(result.values()) >= 0, "counter regression")
    return result


def intervals(points, keys):
    return {period: differences(points[i], points[j], keys)
            for i, j, period in ((0, 1, "issue"), (1, 2, "drain"), (0, 2, "total"))}


def bounds(series, g):
    start = g["clock_start_mono_ns"]
    edges = [start, start+g["window_end_ns"], start+g["drain_end_ns"]]
    reads = [(x["read_begin_mono_ns"], x["read_end_mono_ns"]) for x in series]
    left = g.get("clock_bridge", {}).get("origin_left_ns", 0)
    right = g.get("clock_bridge", {}).get("origin_right_ns", 0)
    require(all(b <= e for b, e in reads) and reads[0][1] <= edges[0]+left and
            reads[1][0] >= edges[1]+right and reads[2][0] >= edges[2]+right and
            reads[1][1] <= reads[2][0], "resource boundary")
    return [[a-t, b-t] for (a, b), t in zip(reads, edges, strict=True)]


def native(g, resources, witness, roster):
    result = dict(process={}, scheduler={}, missing=[])
    for i, role in enumerate(ROLES):
        rows = [resources[boundary][i] for boundary in BOUND]
        require(all(row["process"] == roster[i] for row in rows), "PID or role changed")
        points = [row["usage"]["Ok"] for row in rows]
        require(len({x["start_ticks"] for x in points}) == 1, "new process at boundary")
        result["process"][role] = dict(pid=roster[i]["pid"], start_ticks=points[0]["start_ticks"],
                                         offsets_ns=bounds(rows, g),
                                         **intervals(points, ("user_ticks", "system_ticks")))
    if not witness:
        result["missing"].append("no native thread receipt")
        return result
    require((witness["clock"]["start_mono_ns"], witness["window_end_ns"], witness["elapsed_ns"]) ==
            (g["clock_start_mono_ns"], g["window_end_ns"], g["drain_end_ns"]), "wrong native clock")
    for i, key in enumerate(("grid0", "grid1", "grid2", "timer")):
        records = [witness["boundaries"][edge] for edge in BOUND]
        entries = [r["timer"] if i == 3 else r["reactors"][i] for r in records]
        if any("Ok" not in entry for entry in entries):
            result["missing"].append(f"unavailable native {key}")
            continue
        rows = [entry["Ok"] for entry in entries]
        require(len({(r["pid"], r["tid"], r["start_ticks"]) for r in rows}) == 1 and
                all(r["pid"] == roster[(i+1) % 4]["pid"] and r["affinity"] == str(i+1)
                    for r in rows), "identity or affinity")
        points = [dict(migrations=r["nr_migrations"], **r["schedstat"]) for r in rows]
        result["scheduler"][key] = dict(tid=rows[0]["tid"], start_ticks=rows[0]["start_ticks"],
                                       offsets_ns=bounds(rows, g),
                                       **intervals(points, ("runtime_ns", "delay_ns",
                                                            "intervals", "migrations")))
    result["native_cpu_passed"] = witness["passed"]
    return result


def tasks(process):
    indexed = {(r["tid"], r["start_ticks"]): r for r in process["tasks"]}
    require(len(indexed) == len(process["tasks"]), "duplicate thread")
    return indexed


def slice_delta(a, b, identities, origin):
    require(a["end_ns"] <= b["begin_ns"], "sample overlap")
    row = dict(begin_ns=a["begin_ns"]-origin, end_ns=b["end_ns"]-origin,
               observer_ns=b["observer_ns"]-a["observer_ns"], processes={},
               cpu_pressure_some_us=b["pressure_us"]["some"]-a["pressure_us"]["some"])
    for role, left, right in zip(ROLES, a["processes"], b["processes"], strict=True):
        expected = identities[role]
        require(all((p["pid"], p["process"]["start_ticks"]) ==
                    (expected["pid"], expected["start_ticks"]) and not p.get("ended")
                    for p in (left, right)), "sample incarnation")
        old, new = tasks(left), tasks(right)
        kept = old.keys() & new.keys()
        deltas = [differences(old[k], new[k], ("runtime_ns", "delay_ns", "intervals")) for k in kept]
        require(kept, "no identifiable threads")
        wait, tid = max((new[k]["delay_ns"]-old[k]["delay_ns"], k[0]) for k in kept)
        row["processes"][role] = dict(threads=len(kept), unmatched=len(old.keys() ^ new.keys()),
                                     missed=len(left["missing"])+len(right["missing"]),
                                     max_thread_wait_ns=wait, worst_tid=tid,
                                     summed_wait_ns=sum(x["delay_ns"] for x in deltas),
                                     runtime_ns=sum(x["runtime_ns"] for x in deltas),
                                     **differences(left["process"], right["process"],
                                                   ("user_ticks", "system_ticks")))
    return row


def probe_slice(g, probe, identities):
    start = g["clock_start_mono_ns"]
    end = start+g["window_end_ns"]
    left = g.get("clock_bridge", {}).get("origin_left_ns", 0)
    right = g.get("clock_bridge", {}).get("origin_right_ns", 0)
    rows = [r for r in probe["samples"] if start+right <= r["begin_ns"] and r["end_ns"] <= end+left]
    if len(rows) < 2:
        return dict(samples=len(rows), unavailable="fewer than two whole snapshots")
    slices = [slice_delta(a, b, identities, start) for a, b in zip(rows, rows[1:])]
    return dict(samples=len(rows), left_ns=rows[0]["begin_ns"]-start,
                right_ns=end-rows[-1]["end_ns"], slices=slices,
                sampled_thread_cpu_ns=rows[-1]["observer_ns"]-rows[0]["observer_ns"],
                max_gap_ns=max(b["begin_ns"]-a["begin_ns"] for a, b in zip(rows, rows[1:])),
                min_gap_ns=min(b["begin_ns"]-a["begin_ns"] for a, b in zip(rows, rows[1:])),
                roles={role: dict(worst_single_wait_ns=max(s["processes"][role]["max_thread_wait_ns"]
                                                          for s in slices),
                                  sampled_runtime_ns=sum(s["processes"][role]["runtime_ns"] for s in slices),
                                  sampled_wait_ns=sum(s["processes"][role]["summed_wait_ns"] for s in slices),
                                  unmatched=sum(s["processes"][role]["unmatched"] for s in slices),
                                  missed_endpoints=sum(s["processes"][role]["missed"] for s in slices))
                       for role in ROLES})


def analyze(path, block_run):
    data = load(path, block_run["archive_sha256"])
    run = data["evidence/run.json"]
    roster = run["processes"]
    require(run["clk_tck"] == 100 and [(r["role"], r["slot"]) for r in roster] ==
            [("generator", None), ("member", 0), ("member", 1), ("member", 2)], "CPU roles")
    probe = data.get("control/scheduler-163.json")
    out = dict(tag=block_run["tag"], phases=[], probe=None)
    require((probe is not None) == ("-probe-" in block_run["tag"]), "observer selection")
    if probe:
        require(probe["period_ns"] == 100_000_000 and probe["clock"] == "CLOCK_MONOTONIC"
                and probe["affinity"] == [0] and probe["hz"] == 100 and not probe.get("error"),
                "bad probe")
        samples = probe["samples"]
        require(all(x["target_ns"] <= x["begin_ns"] <= x["end_ns"] for x in samples)
                and all(a["target_ns"] < b["target_ns"] and a["end_ns"] <= b["begin_ns"]
                        for a, b in zip(samples, samples[1:])), "bad sample timing")
        out["probe"] = dict(sha256=probe["probe_sha256"], samples=len(samples), skipped=probe["skipped"],
                            cpu_ns=probe["thread_cpu_ns"], span_ns=samples[-1]["end_ns"]-samples[0]["begin_ns"],
                            max_snapshot_ns=max(x["end_ns"]-x["begin_ns"] for x in samples),
                            max_late_ns=max(x["begin_ns"]-x["target_ns"] for x in samples))
    for block in block_run["blocks"]:
        i = block["index"]
        for period, g in block["phases"].items():
            counter = data[f"evidence/block-{i:03d}.json"][period]
            witness = data.get(f"evidence/cpu-block-{i:03d}-{period}.json")
            if witness:
                require(witness["block_index"] == i and witness["phase"] == period, "CPU phase mismatch")
            row = native(g, counter, witness, roster)
            row.update(index=i, arm=block["arm"], phase=period, start_mono_ns=g["clock_start_mono_ns"],
                       window_end_ns=g["window_end_ns"], drain_end_ns=g["drain_end_ns"])
            row["clock_bridge"] = g["clock_bridge"]
            if probe:
                row["sampled"] = probe_slice(g, probe, row["process"])
            out["phases"].append(row)
    return out
