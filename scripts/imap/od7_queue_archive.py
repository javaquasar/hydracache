"""Reproduce OD-7 M1/M4 from authenticated archive inputs and size M2 from paired A/A."""

import argparse
import csv
import hashlib
import itertools
import json
import math
import random
import statistics
import struct
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from pathlib import Path


WINDOW = 100_000_000
CLIENT_LIMIT = 40
SERVER_LIMIT = 10
TARGET = 12_288
EVENT = "od7-eventfd-causal-20261201"
# Only these manifests and the named input files are read. Exploratory and
# validation clusters are distinct. Pinned stock is a separate sensitivity.
SOURCES = [
    ("od7-owner-queue-aa-20261130", "SHA256SUMS", "e0905bdd8ef55ab5373a67a061a45439ca6257d9d82dd3fdeb9e9513f9682ea6", "cluster", "stock", (1, 2)),
    ("od7-scheduler-states-20261201", "CONTROL-SHA256SUMS", "21535b23e3bd8ce7ff83ef7f230c681bb7ff33ae8fd42dc65e1661e9a097230e", "control", "stock", (1, 2)),
    ("od7-waker-notify-20261201", "CONTROL-SHA256SUMS", "a0082983fe2da47b18a00d711d20e9e3317fc8ead7a8f4b0169e08e5b6498df9", "control", "stock", (1, 2)),
    (EVENT, "STOCK-SHA256SUMS", "e81158baacd392394c7d47bcb142f800be5441a6d35a1bfca1b4bc6827791b9c", "stock/control", "stock", (1, 2)),
    (EVENT, "PINNED-SHA256SUMS", "1ace967b21e76dc3bed2f665eeaeae43c25756b538786bbeaf49a0e504a3794b", "pinned/control", "pinned", (1, 2)),
    ("od7-server-transport-ready-20261130", "SHA256SUMS", "849ac23755a32dda2939fa509baff137c83397853d36fc7c8026604decd42fc1", "cluster", "development", (1, 2)),
    ("od7-readindex-queue-rate-20261130", "SHA256SUMS", "d558d857b4bea4b16da2a230e975b69bff07b2e2463b9ab58514f0e112cd2902", "cluster", "validation", (1, 2)),
    (EVENT, "APP-SHA256SUMS", "8b4eae7b8cddd0c6ad823ba3df543a924a18d5942e6749cbe64277719d5a4763", "app/diag", "validation", (1, 2)),
    (EVENT, "PERF-SHA256SUMS", "405239386383b988aa9dd358cc3527cffb19cf8458ffa8b0e3cab446124703d0", "perf/diag", "validation", (1, 2)),
    (EVENT, "REPEAT-PERF-SHA256SUMS", "32289313888c49e020bda18edfc48249ab36843728edcda35e41bd3c5852fadb", "repeat-perf/diag", "validation", (2,)),
]


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def dump(path, values):
    path.write_text(json.dumps(values, indent=2, allow_nan=False) + "\n")


def percentile(values, p=99):
    data = sorted(values)
    return data[(p * len(data) + 99) // 100 - 1] if data else None


def histogram(times, n):
    bins = [0] * n
    for t in times:
        if not 0 <= t < n * WINDOW:
            raise ValueError(f"timestamp outside block: {t}")
        bins[t // WINDOW] += 1
    return bins


def queue_depth(arrivals, departures, n):
    incoming, outgoing = histogram(arrivals, n), histogram(departures, n)
    values = list(itertools.accumulate(a - d for a, d in zip(incoming, outgoing)))
    if values[-1] or min(values) < 0:
        raise ValueError("unbalanced occupancy")
    return values, incoming, outgoing


def episodes(depth, threshold, end_ns):
    """Runs of above-threshold window endpoints; drain is from first peak to zero."""
    starts = [i for i, d in enumerate(depth) if d >= threshold and (i == 0 or depth[i-1] < threshold)]
    zeros = [i for i, d in enumerate(depth) if d == 0]
    result = []
    for start in starts:
        stop = start + 1
        while stop < len(depth) and depth[stop] >= threshold:
            stop += 1
        peak = max(depth[start:stop])
        at = depth.index(peak, start, stop)
        following = bisect_right(zeros, at)
        zero = zeros[following] if following < len(zeros) else None
        edge = lambda i: min((i + 1) * WINDOW, end_ns)
        result.append(dict(start=start, stop=stop, peak=peak, peak_bin=at,
                           duration_ns=min(stop * WINDOW, end_ns) - start * WINDOW,
                           zero_bin=zero, drain_ns=edge(zero)-edge(at) if zero is not None else None))
    return result


def overlaps(observed, inferred):
    """One-to-one matches. Split/merged episodes remain visible as unmatched intervals."""
    choices = []
    for i, a in enumerate(observed):
        for j, b in enumerate(inferred):
            common = min(a["stop"], b["stop"]) - max(a["start"], b["start"])
            if common > 0:
                choices.append((-common, i, j))
    used_a, used_b, pairs = set(), set(), []
    for _, i, j in sorted(choices):
        if i not in used_a and j not in used_b:
            pairs.append((i, j))
            used_a.add(i)
            used_b.add(j)
    return pairs


def trace_rows(path):
    marks = defaultdict(dict)
    for stamp, gen, corr, stage in struct.iter_unpack("<QQQQ", path.read_bytes()):
        record = marks[gen, corr]
        if stage in record or stage not in range(3, 9):
            raise ValueError("unexpected or duplicate server stage")
        record[stage] = stamp
    return marks


def arrivals(known, scheduled, tick):
    """Use actual h2 readiness when present. Interpolate missing ranks on the ordered stream."""
    indices = sorted(known)
    if not indices or any(known[j] < known[i] for i, j in zip(indices, indices[1:])):
        raise ValueError("missing or nonmonotone frame readiness")
    result = []
    for i in range(len(scheduled)):
        if i in known:
            result.append(known[i])
            continue
        k = bisect_left(indices, i)
        if k == 0:
            result.append(max(0, known[indices[0]] - (indices[0] - i) * tick))
        elif k == len(indices):
            result.append(known[indices[-1]] + (i - indices[-1]) * tick)
        else:
            a, b = indices[k-1], indices[k]
            result.append(known[a] + (known[b] - known[a]) * (i-a) // (b-a))
    return result


def replay(ready, costs, gap):
    free = 0
    starts = []
    for arrived, cost in zip(ready, costs, strict=True):
        begin = max(arrived, free)
        starts.append(begin)
        free = begin + cost + gap
    return starts


class Tables:
    def __init__(self, path):
        self.path = path
        self.files = {}
        self.writers = {}

    def row(self, table, **values):
        if table not in self.writers:
            f = (self.path / (table + ".csv")).open("x", newline="")
            self.files[table] = f
            self.writers[table] = csv.DictWriter(f, fieldnames=values)
            self.writers[table].writeheader()
        self.writers[table].writerow(values)

    def close(self):
        for f in self.files.values():
            f.close()


def read_sources(root):
    inventory = {}
    runs = []
    for folder, manifest, sha, stem, group, trials in SOURCES:
        directory = root / folder
        index = directory / manifest
        if digest(index) != sha:
            raise ValueError(f"manifest changed: {index}")
        inventory[str(index.relative_to(root))] = sha
        hashes = dict(line.split(maxsplit=1)[::-1] for line in index.read_text().splitlines())
        for trial in trials:
            run = directory / f"{stem}-{trial}"
            stock = group in ("stock", "pinned")
            receipt = run / ("owner-queue-aa.jsonl" if stock else "transport-ready.jsonl")
            paths = [receipt]
            verified = digest(receipt)
            if verified != hashes[str(receipt.relative_to(directory))]:
                raise ValueError(f"raw input changed: {receipt}")
            inventory[str(receipt.relative_to(root))] = verified
            if not stock:
                with receipt.open() as f:
                    members = json.loads(next(f))["status_poll_order"]
                if len(set(members))!=3 or any(Path(node).name!=node or node in ("",".","..") for node in members):
                    raise ValueError("invalid archived member roster")
                paths.extend(run / "cluster" / node / "od7-queue.bin" for node in members)
            for path in paths[1:]:
                h = digest(path)
                if h != hashes[str(path.relative_to(directory))]:
                    raise ValueError(f"raw input changed: {path}")
                inventory[str(path.relative_to(root))] = h
            runs.append((str(run.relative_to(root)), group, trial, paths))
    return runs, inventory


def extract_marks(rows, binary, gen, origin):
    # Concurrent producers can acquire correlations in a different order from
    # wire emission. Replay conditions on the observed serial service order.
    rows.sort(key=lambda r: binary.get((gen, r["correlation"]), {}).get(4, 0))
    marks = [binary.get((gen, r["correlation"]), {}) for r in rows]
    relative = lambda t: t - origin
    known = {i: relative(m[8]) for i, m in enumerate(marks) if 8 in m and 4 in m}
    complete = bool(known) and all({4, 5, 6} <= m.keys() for m in marks)
    if complete:
        dispatch = [relative(m[4]) for m in marks]
        begin = [relative(m[5]) for m in marks]
        finish = [relative(m[6]) for m in marks]
        if any(not a <= b <= c for a,b,c in zip(dispatch, begin, finish)) or any(
                b > a for b,a in zip(finish, dispatch[1:])) or any(known[i] > dispatch[i] for i in known):
            raise ValueError("serial owner timestamps inconsistent")
        return known, dispatch, begin, finish
    return None


def train(runs):
    gaps, tails = defaultdict(list), defaultdict(list)
    for _, group, _, paths in runs:
        if group != "development":
            continue
        owners = [trace_rows(path) for path in paths[1:]]
        with paths[0].open() as f:
            h = json.loads(next(f))
            for line in f:
                block = json.loads(line)
                for slot, owner in enumerate(owners):
                    rows = sorted(block["samples"][slot::3], key=lambda r:r["correlation"])
                    data = extract_marks(rows, owner, h["generation_start"]+slot, block["origin_ns"])
                    if not data:
                        continue
                    known, dispatch, begin, finish = data
                    role = "leader" if h["status_poll_order"][slot] == block["stable_authority"]["node_id"] else "follower"
                    for j in known:
                        if j and known[j] <= finish[j-1]:
                            gaps[role].append(dispatch[j]-dispatch[j-1]-(finish[j-1]-begin[j-1]))
                    tails[role].extend(r["completed_ns"]-z+b-a for r,z,b,a in zip(rows,finish,begin,dispatch))
    return {role: dict(gap_ns=round(statistics.median(vals)), tail_ns=round(statistics.median(tails[role])),
                       busy_transitions=len(vals), tail_samples=len(tails[role])) for role,vals in gaps.items()}


def match_metrics(actual, pred, end_ns, reference_limit, candidate_limit):
    a = episodes(actual, reference_limit, end_ns)
    b = episodes(pred, candidate_limit, end_ns)
    matches = overlaps(a, b)
    n = max(len(actual), len(pred))
    truth = {i for i in range(n) if i < len(actual) and actual[i] >= reference_limit}
    proxy = {i for i in range(n) if i < len(pred) and pred[i] >= candidate_limit}
    return dict(tp=len(truth & proxy), fp=len(proxy-truth), fn=len(truth-proxy),
                tn=n-len(truth | proxy), observed=len(a), predicted=len(b), matches=len(matches),
                missed=len(a)-len(matches), extra=len(b)-len(matches),
                exact_start=sum(a[i]["start"] == b[j]["start"] for i,j in matches),
                exact_stop=sum(a[i]["stop"] == b[j]["stop"] for i,j in matches),
                start_offsets=[b[j]["start"]-a[i]["start"] for i,j in matches],
                stop_offsets=[b[j]["stop"]-a[i]["stop"] for i,j in matches],
                drain_errors_ms=[(b[j]["drain_ns"]-a[i]["drain_ns"])/1e6 for i,j in matches
                                 if a[i]["drain_ns"] is not None and b[j]["drain_ns"] is not None])


def model_owner(tables, ident, rows, data, config, rate, actual_depth, end_ns):
    known, dispatch, begin, finish = data
    scheduled = [r["scheduled_ns"] for r in rows]
    measured = [r["completed_ns"]-s for r,s in zip(rows,scheduled)]
    tick = round(3e9/rate)
    ready = arrivals(known, scheduled, tick)
    subset = sorted(known)[::2]
    cross = arrivals({j:known[j] for j in subset}, scheduled, tick)
    interpolation = [abs(cross[j]-known[j]) for j in sorted(known)[1::2]]
    by_variant = {}
    for variant, gap in (("readindex_only", 0), ("calibrated", config["gap_ns"])):
        costs = [z-b for z,b in zip(finish,begin)]
        starts = replay(ready, costs, gap)
        latency = [max(0,a+c+config["tail_ns"]-s) for a,c,s in zip(starts,costs,scheduled)]
        by_variant[variant] = latency
        n = max(len(actual_depth), max(starts)//WINDOW+1)
        model, _, _ = queue_depth(known.values(), [starts[j] for j in known], n)
        actual = actual_depth + [0]*(n-len(actual_depth))
        compared = match_metrics(actual, model, max(end_ns,max(starts)+1),SERVER_LIMIT,SERVER_LIMIT)
        tables.row("models", **ident, variant=variant, marked=len(known), total=len(rows),
                   correlation_inversions=sum(a["correlation"]>b["correlation"] for a,b in zip(rows,rows[1:])),
                   interpolation_p99_us=percentile(interpolation)/1000,
                   actual_p99_ms=percentile(measured)/1e6, model_p99_ms=percentile(latency)/1e6,
                   peak_actual=max(actual), peak_model=max(model),
                   depth_mae=sum(abs(a-b) for a,b in zip(actual,model))/n,
                   **{k:json.dumps(v) if isinstance(v,list) else v for k,v in compared.items()})
    return by_variant


def rising_windows(depth, marked_in, server_done, client_in):
    """Three 100-ms windows ending at each crossing, as in the ReadIndex study."""
    for stop, level in enumerate(depth,1):
        if level<SERVER_LIMIT or (stop>=2 and depth[stop-2]>=SERVER_LIMIT):
            continue
        start=stop-3
        if start<0:
            continue
        previous=depth[start-1] if start else 0
        if level-previous<8:
            continue
        span=(stop-start)*WINDOW/1e9
        frame_rate=4*sum(marked_in[start:stop])/span
        read_rate=sum(server_done[start:stop])/span
        yield dict(start=start,stop=stop,initial_sampled=previous,final_sampled=level,
                   sdk_input_qps=sum(client_in[start:stop])/span,
                   estimated_frame_qps=frame_rate,readindex_qps=read_rate,
                   break_even_gain_pct=100*(frame_rate/read_rate-1) if read_rate else None,
                   clear_in_300ms_qps=frame_rate+4*level/0.3)


def run_analysis(root, output):
    runs, inputs = read_sources(root)
    config = train(runs)
    dump(output/"inputs.json", inputs)
    dump(output/"model-calibration.json", config)
    tables = Tables(output)
    history = []
    try:
        for name, group, trial, paths in runs:
            binary = [trace_rows(path) for path in paths[1:]]
            stock = not binary
            with paths[0].open() as f:
                h = json.loads(next(f))
                count = 0
                for index,line in enumerate(f):
                    b = json.loads(line)
                    count += 1
                    assigned = b["assigned"] if stock else h["calls"]
                    rate = b["rate"] if stock else h["rate"]
                    samples = b["samples"]
                    if not samples:
                        raise ValueError(f"empty block requires explicit observation bounds: {name}/{index}")
                    if [s["sequence"] for s in samples] != list(range(len(samples))):
                        raise ValueError("invalid issuance order")
                    end = max(r["completed_ns"] for r in samples)+1
                    last_release = max(r["released_ns"] for r in samples)
                    n = (end-1)//WINDOW+1
                    phys = dict(run=name, group=group, block=index)
                    outcome = Counter(r["outcome"]["kind"] for r in samples)
                    stable = bool(b["stable_authority"] and b["before"] == b["after"] == [b["stable_authority"]]*3)
                    valid = len(samples)==assigned and outcome["confirmed"]==assigned and stable
                    per_owner = []
                    predictions = defaultdict(list)
                    for slot in range(3):
                        rows = samples[slot::3]
                        leader = (b["stable_authority"] or {}).get("node_id")
                        role = ("leader" if h["status_poll_order"][slot]==leader else "follower") if leader else "unknown"
                        ident = dict(**phys,slot=slot,role=role)
                        depth, first, done = queue_depth([r["first_poll_ns"] for r in rows],
                                                         [r["completed_ns"] for r in rows],n)
                        expected = b["owners"][slot]["windows_100ms"]
                        if depth != [w["outstanding_at_end"] for w in expected] or done != [w["completions"] for w in expected]:
                            raise ValueError("archived owner timeline mismatch")
                        planned = histogram((r["scheduled_ns"] for r in rows),n)
                        server = None
                        marked_in = [None]*n
                        served = [None]*n
                        data = None
                        if binary:
                            rows = sorted(rows,key=lambda r:r["correlation"])
                            gen = h["generation_start"]+slot
                            owner_marks = binary[slot]
                            records = [owner_marks.get((gen,r["correlation"]),{}) for r in rows]
                            seen = sum({4,8}<=m.keys() for m in records)
                            services = sum({4,5,6}<=m.keys() for m in records)
                            data = extract_marks(rows,owner_marks,gen,b["origin_ns"])
                            eligible = valid and bool(data) and seen*4==len(rows)
                            tables.row("trace_coverage",**ident,total=len(rows),frame_dispatch=seen,
                                       full_service=services,valid_block=valid,eligible=eligible)
                        if data:
                            known, dispatch, begin, finish = data
                            server, marked_in, _ = queue_depth(known.values(),[dispatch[j] for j in known],n)
                            served = histogram(finish,n)
                            if eligible:
                                for growth in rising_windows(server,marked_in,served,first):
                                    tables.row("growth",**ident,**growth)
                                for threshold in (32,CLIENT_LIMIT,48):
                                    m = match_metrics(server,depth,end,SERVER_LIMIT,threshold)
                                    tables.row("alignment", **ident,client_threshold=threshold,
                                               **{k:json.dumps(v) if isinstance(v,list) else v for k,v in m.items()})
                                modeled = model_owner(tables,ident,rows,data,config[role],rate,server,end)
                                for variant, values in modeled.items():
                                    predictions[variant].extend(values)
                        for k in range(n):
                            tables.row("windows",**ident,window=k,span_ns=min(WINDOW,end-k*WINDOW),
                                       target_qps=rate/3,scheduled=planned[k],first_poll=first[k],completed=done[k],
                                       sdk_depth=depth[k],sampled_server_depth=server[k] if server is not None else None,
                                       sampled_frame_arrivals=marked_in[k],readindex_completed=served[k])
                        for source,series,threshold in (("sdk",depth,CLIENT_LIMIT),("server",server,SERVER_LIMIT)):
                            if series is None:
                                continue
                            for ep in episodes(series,threshold,end):
                                lo,hi=ep["start"],ep["stop"]
                                length=ep["duration_ns"]/1e9
                                arrivals_rate=sum(first[lo:hi])/length
                                service_rate=sum(served[lo:hi])/length if data else None
                                frame_rate=4*sum(marked_in[lo:hi])/length if data else None
                                tables.row("episodes",**ident,source=source,**ep,
                                           drain_after_issuance=ep["zero_bin"] is not None and min(end,(ep["zero_bin"]+1)*WINDOW)>last_release,
                                           admitted_qps=arrivals_rate,
                                           sampled_frame_qps=sum(marked_in[lo:hi])/length if data else None,
                                           readindex_qps=service_rate,
                                           estimated_frame_qps=frame_rate,
                                           required_gain_pct=100*(frame_rate/service_rate-1) if service_rate else None,
                                           clear_peak_in_300ms_qps=frame_rate+4*ep["peak"]/0.3 if source=="server" else None,
                                           rate_deficit_qps=arrivals_rate-service_rate if data else None)
                        per_owner.append(depth)
                    # A common cluster pause counts once per physical time window.
                    combined = list(map(max,zip(*per_owner)))
                    eps = episodes(combined,CLIENT_LIMIT,end)
                    for ep in eps:
                        tables.row("physical_episodes",**phys,**ep)
                    durations = [r["completed_ns"]-r["scheduled_ns"] for r in samples]
                    for variant, values in predictions.items():
                        if len(values)==len(samples):
                            tables.row("physical_models",**phys,variant=variant,actual_p99_ms=percentile(durations)/1e6,
                                       model_p99_ms=percentile(values)/1e6,reads=len(values))
                    quiet = [d for r,d in zip(samples,durations) if combined[r["scheduled_ns"]//WINDOW]<CLIENT_LIMIT]
                    exposure = sum(e["duration_ns"] for e in eps)
                    arm = b["block"] if stock else {}
                    desc = dict(**phys,trial=trial,percent=b.get("percent",50),rate=rate,
                                arm=arm.get("arm"),control=arm.get("control"),repeat=arm.get("repeat"),
                                trace=b.get("trace"),assigned=assigned,issued=len(samples),
                                confirmed=outcome["confirmed"],outcomes=json.dumps(outcome,sort_keys=True),
                                stable=stable,valid=valid,leader=leader,authority=json.dumps(b["stable_authority"],sort_keys=True),
                                exposure_ns=end,episode_ns=exposure,fraction=exposure/end,
                                episodes=len(eps),peak=max(combined),p99_ms=percentile(durations)/1e6,
                                quiet_n=len(quiet),quiet_p99_ms=percentile(quiet)/1e6 if quiet else None)
                    tables.row("blocks",**desc)
                    if stock:
                        history.append(desc)
                tables.row("runs",run=name,group=group,recorded=count,expected=60 if stock else 8)
    finally:
        tables.close()
    return history


def load_table(path):
    with path.open(newline="") as stream:
        return list(csv.DictReader(stream))


def describe(values):
    values=list(values)
    if not values:
        return {"n":0}
    return dict(n=len(values),median=statistics.median(values),p90=percentile(values,90),
                mean=statistics.mean(values),minimum=min(values),maximum=max(values))


def summarize(output):
    def rows(name):
        return load_table(output/(name+".csv"))

    blocks=rows("blocks")
    aligned=rows("alignment")
    models=rows("models")
    physical=rows("physical_models")
    rising=rows("growth") if (output/"growth.csv").exists() else []
    result=dict(runs=len(rows("runs")),blocks=len(blocks),windows=len(rows("windows")),
                issued=sum(int(r["issued"]) for r in blocks),invalid=[r for r in blocks if r["valid"]!="True"],
                truncated=[r for r in rows("runs") if r["recorded"]!=r["expected"]])
    for group in ("development","validation"):
        proxy={}
        for limit in (32,40,48):
            part=[r for r in aligned if r["group"]==group and int(r["client_threshold"])==limit]
            totals={k:sum(int(r[k]) for r in part) for k in ("tp","fp","fn","tn","observed","predicted","matches","missed","extra","exact_start","exact_stop")}
            for k in ("start_offsets","stop_offsets"):
                totals[k]=describe(v for r in part for v in json.loads(r[k]))
            proxy[limit]=totals
        variants={}
        for variant in ("readindex_only","calibrated"):
            part=[r for r in models if r["group"]==group and r["variant"]==variant]
            real=[r for r in physical if r["group"]==group and r["variant"]==variant]
            errors=[100*(float(r["model_p99_ms"])/float(r["actual_p99_ms"])-1) for r in real]
            variants[variant]=dict(physical_p99_error_pct=describe(errors),p99_within5=sum(abs(e)<=5 for e in errors),
                                   depth_mae=describe(float(r["depth_mae"]) for r in part),
                                   abs_peak_error=describe(abs(int(r["peak_actual"])-int(r["peak_model"])) for r in part),
                                   observed=sum(int(r["observed"]) for r in part),predicted=sum(int(r["predicted"]) for r in part),
                                   matches=sum(int(r["matches"]) for r in part),
                                   absolute_drain_error_ms=describe(abs(e) for r in part for e in json.loads(r["drain_errors_ms"])),
                                   interpolation_p99_us=describe(float(r["interpolation_p99_us"]) for r in part))
        grow=[r for r in rising if r["group"]==group and r["role"]=="follower"]
        result[group]=dict(alignment=proxy,models=variants,
                           follower_growth={k:describe(float(r[k]) for r in grow if r[k]) for k in
                                            ("sdk_input_qps","estimated_frame_qps","readindex_qps","break_even_gain_pct","clear_in_300ms_qps")})
    for group in ("stock","pinned"):
        part=[r for r in blocks if r["group"]==group and r["valid"]=="True" and r["percent"]=="50" and r["control"]=="same_connections"]
        result[group]={}
        for label,subset in (("fast",[r for r in part if float(r["p99_ms"])<=10]),
                             ("slow",[r for r in part if float(r["p99_ms"])>=100])):
            result[group][label]=dict(blocks=len(subset),with_episode=sum(int(r["episodes"])>0 for r in subset),
                                      episode_fraction=describe(float(r["fraction"]) for r in subset))
    dump(output/"summary.json",result)


def wilson(success, n):
    z = 1.959963984540054
    proportion = success/n
    center = proportion + z*z/(2*n)
    radius = z*math.sqrt(proportion*(1-proportion)/n+z*z/(4*n*n))
    denom = 1+z*z/n
    return [max(0,(center-radius)/denom),min(1,(center+radius)/denom)]


def control_vectors(blocks, extended):
    """Keep the original two clusters together, including zero/zero pairs."""
    clusters = defaultdict(list)
    for r in blocks:
        if r["group"]=="stock" and r["percent"]=="50" and r["control"]=="same_connections":
            clusters[r["run"]].append(r)
    campaigns = defaultdict(dict)
    for run, rows in clusters.items():
        long_pair = [r for r in rows if r["assigned"]=="10000"]
        if len(long_pair)!=2 or len(rows)!=10 or any(r["valid"]!="True" for r in rows):
            raise ValueError(f"incomplete primary controls: {run}")
        if {r["arm"] for r in long_pair}!={"0","1"} or len({r["authority"] for r in rows})!=1:
            raise ValueError(f"unmatched primary controls: {run}")
        values = []
        for r in long_pair:  # Chronological order within original cluster.
            shorts = [s for s in rows if s["arm"]==r["arm"] and s["assigned"]=="1024"]
            ns=int(r["episode_ns"])
            exposure=int(r["exposure_ns"])
            if extended:
                # Model extra exposure at the same arm's empirical short-block
                # incidence. This is not a continuous measured 12,288-GET block.
                factor=(TARGET-10000)/sum(int(s["issued"]) for s in shorts)
                ns+=factor*sum(int(s["episode_ns"]) for s in shorts)
                exposure+=factor*sum(int(s["exposure_ns"]) for s in shorts)
            values.append(ns/exposure)
        campaigns[run.rsplit("-",1)[0]][int(rows[0]["trial"])]=values
    return [[c[1],c[2]] for c in campaigns.values()]


def contrast_options(campaign, effect):
    options=[]
    for first in (0,1):
        controls=[lane[first ^ i] for i,lane in enumerate(campaign)]
        treated=[lane[1 ^ first ^ i] for i,lane in enumerate(campaign)]
        # A shared shock across the two treated blocks is the conservative
        # intermittent alternative. Under both alternatives E[B] = E[A]/2.
        factors={"null":[1],"duration":[0.5],"intermittent":[0,1]}[effect]
        options.extend(round((sum(controls)-factor*sum(treated))/2,12) for factor in factors)
    return options


def reject_by_randomization(diffs, rng, draws=199):
    observed=sum(diffs)
    if observed<=0:
        return False
    groups=Counter(abs(d) for d in diffs if d)
    # Ties count against rejection. Swapping the order of the mirrored pair
    # changes the sign of its entire two-cluster contrast.
    if len(diffs)<=8:
        exceed=sum(sum(v*s for v,s in zip(diffs,signs))>=observed-1e-10
                   for signs in itertools.product((-1,1),repeat=len(diffs)))
        return 20*exceed<=2**len(diffs)
    exceed=1
    for _ in range(draws):
        perm=sum(magnitude*(2*rng.getrandbits(n).bit_count()-n) for magnitude,n in groups.items())
        if perm>=observed-1e-10:
            exceed+=1
            if 20*exceed>draws+1:
                return False
    return 20*exceed<=draws+1


def simulate(campaigns, pairs, effect, persistent, simulations, seed):
    rng=random.Random(seed)
    options=[contrast_options(c,effect) for c in campaigns]
    pooled=[v for row in options for v in row]
    success=0
    for _ in range(simulations):
        source=rng.choice(options) if persistent else pooled
        diffs=rng.choices(source,k=pairs)
        success+=reject_by_randomization(diffs,rng)
    return dict(pairs_per_cluster=pairs,blocks_per_arm_both_clusters=2*pairs,
                effect=effect,persistent=persistent,trials=simulations,rejections=success,
                probability=success/simulations,interval=wilson(success,simulations),seed=seed)


def size_power(output):
    blocks=load_table(output/"blocks.csv")
    vectors=control_vectors(blocks,True)
    long=control_vectors(blocks,False)
    results=[]
    selected=None
    for pairs in (12,16,24,32,48,64,96,128,192,256):
        group=[simulate(vectors,pairs,e,False,1200,75007+31*pairs+i)
               for i,e in enumerate(("duration","intermittent"))]
        results.extend(group)
        if min(x["interval"][0] for x in group)>=.8:
            checks=[simulate(vectors,pairs,e,False,4000,751007+31*pairs+i)
                    for i,e in enumerate(("duration","intermittent"))]
            results.extend(checks)
            if min(x["interval"][0] for x in checks)>=.8:
                selected=pairs
                break
    chosen=selected or 256
    sensitivities=[]
    for label,source in (("extended",vectors),("long_only",long)):
        for persistent in (False,True):
            for i,effect in enumerate(("null","duration","intermittent")):
                s=simulate(source,chosen,effect,persistent,2000,90210+31*chosen+i)
                sensitivities.append(dict(s,exposure=label))
    # Keep the original estimate. For the actual reservation also require the
    # lower confidence bound to pass using the observed long pairs *without*
    # extrapolating short-block incidence to the extra 2,288 reads.
    reservation=None
    robust=[]
    for pairs in (12,16,24,32,48,64,96,128,192,256):
        if pairs<chosen:
            continue
        checks=[]
        for label,source in (("extended",vectors),("long_only",long)):
            for i,effect in enumerate(("duration","intermittent")):
                checks.append(dict(simulate(source,pairs,effect,False,3000,350007+31*pairs+i),
                                   exposure=label))
        robust.extend(checks)
        if min(x["interval"][0] for x in checks)>=.8:
            reservation=pairs
            break
    at_reservation=[]
    if reservation is not None:
        for label,source in (("extended",vectors),("long_only",long)):
            for i,(effect,persistent) in enumerate((("null",False),("duration",True),("intermittent",True))):
                at_reservation.append(dict(simulate(source,reservation,effect,persistent,3000,950007+31*reservation+i),
                                           exposure=label))
    dump(output/"power.json",dict(extended=vectors,long_only=long,grid=results,
                                  selected_pairs_per_cluster=selected,sensitivity=sensitivities,
                                  reservation_pairs_per_cluster=reservation,robust_grid=robust,
                                  reservation_sensitivity=at_reservation))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archives",type=Path,required=True)
    parser.add_argument("--output",type=Path,required=True)
    parser.add_argument("--stage",choices=("all","extract","power"),default="all")
    args=parser.parse_args()
    if args.stage in ("all","extract"):
        args.output.mkdir(parents=True,exist_ok=False)
        run_analysis(args.archives,args.output)
        summarize(args.output)
    if args.stage in ("all","power"):
        size_power(args.output)


if __name__=="__main__":
    main()
