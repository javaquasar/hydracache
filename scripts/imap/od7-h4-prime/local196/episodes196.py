"""Offline §196. Recheck §191 and §195 before comparing distributions."""
import argparse
import hashlib
import json
import subprocess
import sys
import tarfile
from pathlib import Path
from statistics import median

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent / s) for s in ("local193", "local192")]
import c1_prefix as prefix
import c1_timeline as timeline
from c1_prefix import require

ROOT = prefix.ROOT
OLD = ROOT / "section-191"
NEW = ROOT / "section-195"
RUN = NEW / "attempt-01"
EV = RUN / "evidence"
KIT = Path("docs/testing/imap/0.75/od7-local-195/verification.json")
PIN = "5fc503465ddf0479b13ab65f3ca6c89180c638db0afc2dc7c59d6e87f0d1c8e3"
NS = 1_000_000_000
STAGES = ("prior_reap", "decision", "release", "permit", "worker", "key", "enter", "call")


def sha(p):
    with p.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def read(p):
    return json.loads(p.read_bytes())


def save(p, data):
    with p.open("x", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")


def replay(out):
    require(sha(KIT) == PIN and sha(NEW/"replay.py") ==
            "ac1e38c2641d77b39e98cc506026129532f5fcdf727cbebe6a7607c1113ff180", "§195 pin")
    doc = read(KIT)
    reg = read(RUN/"registration.json")
    require(sha(RUN/"registration.json") == doc["after"]["registration_sha256"]
            and sha(RUN/"source.json") == doc["export"]["source_sha256"]
            and read(RUN/"source.json")["series_sha256"] == doc["gate"]["series_sha256"],
            "external registration and transfer pins")
    for p in (HERE.parent/"local194/reader.py", HERE.parent/"local195/audit.py",
              HERE.parent/"local193/c1_prefix.py", HERE.parent/"local193/h6_prefix.py",
              HERE.parents[1]/"od7-h56/h6/replay.py", HERE.parents[1]/"od7-h56/h6/capture.py"):
        require(sha(p) == reg["inputs"]["inputs"][p.relative_to(Path.cwd()).as_posix()], "changed reader")
    dest = out/"repeat"
    code = subprocess.run([sys.executable, "-B", NEW/"replay.py", RUN, dest]).returncode
    require(code == 2 and read(dest/"match.json") == doc["gate"] and doc["gate"]["integrity"]
            and not doc["gate"]["passed"] and doc["gate"]["pairs_ok"] == 1, "negative gate replay")
    for name in ("match", "reader", "audit"):
        path = f"{name}.json"
        require(sha(dest/path) == sha(NEW/"replay-01"/path), "different replay")
    return reg, doc


def historical(reg, doc):
    data = ROOT / "section-192/c1/timeline-01.json"
    require(sha(data) == prefix.TIMELINE, "timeline")
    idx = read(data)
    pins = {row["manifest"]:row for row in idx["inputs"]}
    result = {}
    for ref in idx["attempts"]:
        i = ref["attempt"]
        name = f"attempt-{i}"
        files = prefix.read_attempt(pins[name+".sha256"])
        checks = prefix.inspect(files, ref)
        # read_attempt checks the whole tar stream including these auxiliary records.
        members = ["placement.json", "build.txt", "machine.txt", "net-start.txt"]
        with tarfile.open(OLD/(name+".tar.gz"), "r:gz") as archive:
            aux = {k:archive.extractfile("./"+k).read() for k in members}
        placement = json.loads(aux["placement.json"])
        grid = json.loads(files["grid.json"])
        variant = placement["variant"]
        record = dict(checks, variant=variant, use="other placement or role")
        require(i not in result, "duplicate attempt")
        result[i] = record
        if not checks["closed"]:
            require(i == "15" and variant == "B" and checks["short_ns"] == 13020, "early close")
            record["use"] = "rejected"
            continue
        if variant != "C":
            continue
        require(placement["leader"] == grid["leader_slot"] == 2 and placement["pin"]
                and grid["map_sha256"] == reg["R11"] and checks["plan_sha256"] == doc["plan_sha256"]
                and all(m["quickack_variant"] == "E" for m in grid["members"]), "C registration")
        tasks = [t for t in placement["before"]["tasks"] if t[2] == "hydracache-grid"]
        require({t[0] for t in tasks} == {0,1,2} and all(t[4]==[2+t[0]] for t in tasks),
                "C grid placement")
        fixture, server = [line.split()[0] for line in aux["build.txt"].decode().splitlines()]
        machine, boot = [line.split()[0] for line in aux["machine.txt"].decode().splitlines()]
        require(server == grid["build_sha256"] == doc["after"]["builds"]["hydracache-server"]
                and machine == reg["machine"] and prefix.digest(aux["net-start.txt"]) ==
                sha(EV/"net-start.txt"), "C build or configuration")
        phase = json.loads(files["c1-off/phase.json"])
        rows, *_ = timeline.collect(phase, json.loads(files["c1-off/plan.json"]))
        summary = timeline.stats(rows)
        require(summary == ref["overall"], "historical ranks")
        bins = next(w for w in ref["widths"] if w["width_ns"] == NS)
        overlap = timeline.coincidence([[s["sdk"]["p50"] for s in b] for b in bins["bins"]], 2)
        require(overlap["bins"] == bins["sdk_p50"]["bins"], "historical overlap")
        record.update(use="primary historical C" if ref["status"]=="repeat_position" else "GET only",
                      boot_equal=boot==reg["boot"], fixture=fixture, server=server,
                      tick_ns=placement["tick_ns"], registration=grid["registration_sha256"],
                      metrics=summary, common_seconds=[j+1 for j in overlap["bins"]])
    require(set(result) == {f"{i:02}" for i in range(1,19) if i!=16}
            and [i for i,v in result.items() if v["variant"]=="C"] == ["03","06","11","14"],
            "attempt set")
    return result


def percentile(values, p):
    require(len(values)>0 and 1<=p<=100, "rank")
    return sorted(values)[(len(values)*p+99)//100-1]


def rank(values):
    return {"count":len(values), "mean":sum(values)/len(values), "median":median(values),
            **{f"p{p}":percentile(values,p) for p in (75,90,95,99)}, "max":max(values)}


def parts(row, previous_reap, decision):
    t = [row["scheduled_ns"],previous_reap,decision,row["released_ns"],row["permit_ns"],
         row["worker_start_ns"],row["key_ready_ns"],row["primary"]["start_ns"],
         row["primary"]["reply_ns"]]
    require(t == sorted(t), "stage order")
    return tuple(b-a for a,b in zip(t,t[1:]))


def block(i, proof):
    phase = read(EV/f"block-{i:03}/c1-off/phase.json")
    m = phase["measurement"]
    rows = m["ledger"]["attempts"]
    reaps = m["dispatch"]["reaps"]
    releases = m["dispatch"]["releases"]
    data = {}
    stalls = []
    bins = [[] for _ in range(30)]
    reserve = [int(line.split(",")[0]) for name in ("reserve.csv","reserve-diag.csv")
               for line in (EV/name).read_text().splitlines()]
    origin = m["clock"]["start_mono_ns"]
    for j,row in enumerate(rows):
        if not 2*NS <= row["done_ns"] < 32*NS:
            continue
        require(j == row["id"] and j>0 and row["scheduled_ns"] == rows[j-1]["done_ns"]
                and reaps[j-1]["id"]==j-1 and releases[j]["id"]==j, "prior ID")
        v = parts(row,reaps[j-1]["reaped_ns"],releases[j]["decision_ns"])
        total = sum(v)
        sec = row["done_ns"]//NS - 2
        data[j] = v
        bins[sec].append((row["owner_slot"],v))
        if total > 5_000_000:
            distance = min(max(origin+row["scheduled_ns"]-t,t-origin-row["done_ns"],0) for t in reserve)
            stalls.append(dict(nearest_reserve_stamp_ns=distance,id=j,sec=sec+1,slot=row["owner_slot"],start_ns=row["scheduled_ns"]-2*NS,
                               end_ns=row["done_ns"]-2*NS,total=total,stages=dict(zip(STAGES,v))))
    totals = [sum(v) for v in data.values()]
    require(len(data)==proof["scored"] and percentile(totals,99)==proof["stats"]["all"]["p99_ns"],
            "local scored prefix")
    def describe(chunk):
        return dict(n=len(chunk),total=rank([sum(v) for v in chunk]),
                    pre=rank([sum(v[:-1]) for v in chunk]),
                    stages={k:rank([v[j] for v in chunk]) for j,k in enumerate(STAGES)})
    sec_stats = []
    for j,b in enumerate(bins,1):
        values = [v for _,v in b]
        long = [sum(v) for v in values if sum(v)>5_000_000]
        sec_stats.append(dict(second=j,**describe(values),over5_ns=sum(long),over5=len(long),
                              over2=sum(sum(v)>2_000_000 for v in values),
                              slot_call_medians=[median(v[-1] for slot,v in b if slot==s) for s in range(3)]))
    coincidence = timeline.coincidence([z["slot_call_medians"] for z in sec_stats],2)
    return dict(block=i,**describe(list(data.values())),pauses=stalls,seconds=sec_stats,
                common_seconds=[j+1 for j in coincidence["bins"]],over5_ns=sum(p["total"] for p in stalls),
                over2=sum(v>2_000_000 for v in totals)),data


def paired(a,b):
    ids = sorted(a.keys() & b.keys())
    # Restrict both arms to the same IDs for every sensitivity calculation.
    kept = [i for i in ids if max(sum(a[i]),sum(b[i]))<=5_000_000]
    def side(rows,selection):
        return rank([sum(rows[i]) for i in selection])
    def delta(x,y):
        return 100*(y-x)/x
    def changes(selection):
        x,y = side(a,selection),side(b,selection)
        return dict(first=x,second=y,delta_pct={k:delta(x[k],y[k]) for k in x if k!="count"})
    # Signed changes in summed times on exactly the same GETs are additive.
    def difference(selection):
        sums = {name:sum(b[i][j]-a[i][j] for i in selection) for j,name in enumerate(STAGES)}
        return dict(ids=len(selection),net_ns=sum(sums.values()),stage_ns=sums)
    return dict(common=changes(ids),without_over5=changes(kept),all_delta=difference(ids),
                trimmed_delta=difference(kept))


def main(out):
    out.mkdir(parents=True)
    reg, doc = replay(out)
    hist = historical(reg, doc)
    save(out/"historical.json",hist)
    blocks=[]
    pairs=[]
    for i,proof in enumerate(doc["blocks"],1):
        result,data = block(i,proof)
        blocks.append(result)
        if i%2:
            first = data
        else:
            p = paired(first,data)
            require(p["common"]["first"]["count"]==doc["pairs"][i//2-1]["common_ids"],"common IDs")
            pairs.append(p)
    save(out/"episodes.json",dict(blocks=blocks,pairs=pairs,release_eligible=False))


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out",type=Path)
    main(parser.parse_args().out)
