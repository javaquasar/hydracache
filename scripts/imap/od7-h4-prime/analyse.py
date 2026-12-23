"""Describe the registered attempts, keeping timing, observer overhead and eligibility separate."""

from collections import Counter
import math
from pathlib import Path
import sys

import campaign as c


def quantile(values, q):
    return sorted(values)[math.ceil(len(values)*q)-1]


def fit(rows):
    points = [(k,ns/1000) for ns,k,*_ in rows if k is not None]
    result = dict(total=len(rows), finite=len(points), terminal=len(rows)-len(points))
    if len(set(k for k,y in points)) < 2:
        return dict(result, slope_us=None, within_half_period=False)
    n = len(points)
    mx = math.fsum(k for k,y in points)/n
    my = math.fsum(y for k,y in points)/n
    xx = math.fsum((k-mx)**2 for k,y in points)
    yy = math.fsum((y-my)**2 for k,y in points)
    xy = math.fsum((k-mx)*(y-my) for k,y in points)
    slope = xy/xx
    return dict(result, slope_us=slope, intercept_us=my-slope*mx,
                r2=xy**2/(xx*yy) if yy else None, rmse_us=math.sqrt(max(0,(yy-slope*xy)/n)),
                within_half_period=abs(slope) <= 500000/c.check.RATE)


def placement(plan):
    previous = {}
    gaps = {}
    for i,slot in reversed(list(enumerate(plan))):
        assert slot["id"] == i and slot["owner"] == slot["endpoint"]
        owner = slot["owner"]
        gaps[i] = previous[owner]-i if owner in previous else None
        previous[owner] = i
    return gaps


def summarize(attempt, spec):
    report = c.read(attempt/"analysis.json")
    archive = attempt/"archive"
    raw = archive/"data/evidence"
    result = dict(id=spec["attempt_id"], policy=spec.get("quickack_variant"), stage=spec["stage"],
                  mode=spec["arm_a"]["generator"], profile=spec["profile"], status=report["status"],
                  analysis_sha256=c.file_sha(attempt/"analysis.json"),
                  archive_sha256=c.file_sha(archive/"evidence.tar.gz"), storage=report["storage"],
                  manifest_sha256=report["manifest_sha256"], measured=sum(b["n"] for b in report["prime_blocks"]))
    assert result["archive_sha256"] == c.read(archive/"verified-transfer.json")["archive_sha256"]
    assert c.read(attempt/"journal/journal-disposal.json")["journal_removed"]
    result["rates"] = [q["issued_per_second"] for q in report["prime_blocks"]]
    if spec["kind"] == "noop":
        return result
    assert report["traffic"]["filters"] == 6 and report["traffic"]["one_way_ns"] == 99968
    result.update(warmup=len(spec["order"])*spec["warmup_operations"],
                  live_network_reads=len(report["traffic"]["samples"]),cpu_windows=len(report["cpu_windows"]),
                  reference_sha256=spec["reference_sha256"])
    assert result["cpu_windows"] == 2*len(spec["order"])
    plan = c.read(raw/"plan.json")["slots"]
    gaps = placement(plan)
    arms = {}
    for label in "AB":
        rows = []
        calls = Counter()
        ticks = []
        offsets = []
        idle = []
        drains = []
        active = []
        reordered = []
        coverage = Counter()
        for i,k in enumerate(spec["order"]):
            if k != label:
                continue
            block = c.read(raw/f"block-{i:03}.json")
            window = block["measurement"]
            attempts = window["phase"]["attempts"]
            assert len(attempts) == spec["operations_per_block"] and block["passed"]
            for j,r in enumerate(attempts):
                assert r["id"] == j and r["endpoint_slot"] == plan[j]["endpoint"] == r["owner_slot"]
                assert r["primary"]["issue"] is None and r["issue"] is None
                rows.append((r["primary"]["reply_ns"]-r["scheduled_ns"],gaps[j],i,j,r["owner_slot"]))
                offsets.append(r["released_ns"]-r["scheduled_ns"])
            name = f"block-{i:03}-measurement"
            for counts in report["fixed_owners"]["windows"][name]["quickack"].values():
                for trigger,vals in counts.items():
                    for counter,n in vals.items():
                        calls[trigger+"_"+counter] += n
            if block["marked"]:
                order = c.read(raw/f"owners-{name}-poll-successors.json")
                assert len(order["rows"]) == len(plan) and order["passed"]
                reordered.append(sum(r["successor_id"] != (r["id"]+gaps[r["id"]] if gaps[r["id"]] else None)
                                     for r in order["rows"]))
            process = report["blocks"][i]["measurement"]
            assert process["passed"] and process["terminal_failures"] == 0
            drains.append(process["drain_ns"])
            active.append(window["phase"]["peak_active"])
            cpus = process["cpu"]["combined"]
            assert len(cpus) == 4 and all(e["cpu_clock_ticks_per_sec"] == 100 for e in cpus)
            ticks.append(sum(e["user_ticks"]+e["system_ticks"] for e in cpus))
            for e in cpus:
                coverage.update(e["context_switches"])
            delta = next(x for x in report["cpu_windows"] if x["phase"] == "measurement" and x["block"] == i)
            idle.extend(r["delay_ns"] for r in delta["to_window_end"][:3])
        latency = [r[0] for r in rows]
        ordered = sorted(rows,key=lambda a:(a[0], a[2], a[3]))
        cutoff = math.ceil(.99*len(rows))
        tail = ordered[cutoff:]
        p99 = ordered[cutoff-1][0]
        assert report["comparison"]["p99"]["all"]["reply_from_schedule"][label.lower()+"_p99_ns"] == p99
        arms[label] = dict(count=len(rows),p99_ns=p99,p999_ns=quantile(latency,.999),p9999_ns=quantile(latency,.9999),
                           over_40ms=sum(x>40_000_000 for x in latency),at_least_25ms=sum(x>=25_000_000 for x in latency),
                           peak_active=max(active),max_drain_ns=max(drains),release_lag_p99_ns=quantile(offsets,.99),
                           cpu_ticks=sum(ticks),cpu_ticks_by_block=ticks,cpu_ns_per_get=sum(ticks)*1e7/len(rows),
                           context_switch_coverage=coverage,max_reactor_wait_window_ns=max(idle),
                           quickack=calls,changed_poll_successors=sum(reordered) if reordered else None,
                           p99_ties=sum(t==p99 for t in latency),ties_across_cut=bool(tail and tail[0][0]==p99),
                           k_all=fit(rows) if result["mode"]=="linux" else None,
                           k_tail=fit(tail) if result["mode"]=="linux" else None)
    tests = report["comparison"]["p99"]
    flags = [t["a_p99_ns"] > 0 and 20*abs(t["b_p99_ns"]-t["a_p99_ns"]) <= t["a_p99_ns"]
             for pair in tests.values() for t in pair.values()]
    assert len(flags)==6
    a,b = (arms[key]["cpu_ticks"] for key in "AB")
    result.update(arms=arms, six=tests,within_five=sum(flags), cpu_growth_pct=(b-a)*100/a if a else None,
                  cpu_within_limit=a>0 and 5*b<=6*a, markers_gate=None if spec["stage"]!="observation"
                  else all(flags) and a>0 and 5*b<=6*a)
    return result


def summarize_series(folder):
    reg = c.read(folder/"registration.json")
    rows = []
    for spec in reg["attempts"]:
        attempt = folder/"attempts"/spec["attempt_id"]
        if not (attempt/"analysis.json").exists() or not (attempt/"journal/journal-disposal.json").exists():
            rows.append(dict(id=spec["attempt_id"],status="incomplete" if attempt.is_dir() else "unissued"))
            continue
        rows.append(summarize(attempt,spec))
    return dict(scope=folder.name, protocol_sha256=reg["protocol_sha256"],
                registration_sha256=c.file_sha(folder/"registration.json"), rows=rows)


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("run without -O")
    report = summarize_series(Path(sys.argv[1]))
    c.save(Path(sys.argv[2]),report)
    for r in report["rows"]:
        print(r["id"],r["status"],r.get("within_five"),[round(a["p99_ns"]/1e6,4) for a in r.get("arms",{}).values()])
