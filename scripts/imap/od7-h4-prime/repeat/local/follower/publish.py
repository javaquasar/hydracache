"""Format descriptive counts and the static, self-contained view of the offline results."""
import argparse
from collections import Counter
import csv
import json
from pathlib import Path
from anchor import emit, read, require


def convert(value):
    if not value:
        return None
    if value in ("True", "False"):
        return value == "True"
    return int(value) if value.lstrip("-").isdigit() else value


def rows(folder, name):
    with (folder/(name+".csv")).open(encoding="utf-8", newline="") as f:
        return [{k: convert(v) for k,v in row.items()} for row in csv.DictReader(f)]


def label(r):
    return r["run"]+"/"+str(r["block"])


def key(r):
    return label(r), r["slot"], r["kind"], r["a_ns"]


def mean(data):
    return data["sum_ns"]/data["present"]


def render(folder):
    blocks, ranks, windows, stages, completed, pred, cpu = [
        rows(folder,n) for n in ("blocks","ranks","windows","stages","completed","predecessors","cpu")]
    require(len(blocks)==63 and len({label(r) for r in blocks})==63 and len(ranks)==1134
            and len(pred)==558 and len(cpu)==504 and read(folder/"comparison.json")["failed"]==0, "inputs")
    pairs = {key(r): r for r in completed}
    require(len(pairs)==len(completed)==len([w for w in windows if w["arm"]=="B"]), "window coverage")
    for w in windows:
        if w["arm"] == "B":
            obs = pairs[key(w)]
            require(obs["n"]==w["done_min"] and obs["guaranteed_ns"]<=w["busy_ns"], "completion mismatch")
    pc = {(label(v),v["rank"]):v for v in pred}
    for v in ranks:
        if v["pre_min"] is not None:
            old = pc[label(v),v["rank"]]
            require(old["start_pre_min"]==v["pre_min"] and old["start_service_min"]==v["previous_service_min"]
                    and old["start_read_min"]==v["previous_read_min"], "prior work mismatch")
    profiles = []
    for group in sorted({b["run"] for b in blocks}):
        rows1 = [b for b in blocks if b["run"]==group]
        part = dict(run=group, mode=rows1[0]["mode"], mask=rows1[0]["mask"])
        for arm in "AB":
            rows2 = [b for b in rows1 if b["arm"]==arm]
            part[arm] = dict(blocks=len(rows2), stopped=sum(b["stopped"] for b in rows2),
                             max_first_p99_ns=max(b["p99_ns"] for b in rows2),
                             max_peak=max(b["peak"] for b in rows2),
                             robust=sum(w["robust1"] for w in windows if w["run"]==group and
                                        w["arm"]==arm and w["kind"]=="full"))
        profiles.append(part)
    cuts = {}
    for cutoff in (0,10,20,50):
        high = {label(b) for b in blocks if b["p99_ns"]>=cutoff*10**6}
        tails = [v for v in ranks if label(v) in high and v["pre_min"] is not None]
        p99 = [r for r in tails if r["rank"]==1729]
        cuts[str(cutoff)] = dict(blocks=len(high), bound_blocks=len(p99), bound_calls=len(tails),
                                 p99_previous_majority=sum(2*r["previous_service_min"]>=r["sdk_ns"] for r in p99),
                                 min_previous_share=min(r["previous_service_min"]/r["sdk_ns"] for r in tails),
                                 min_previous_read_share=min(r["previous_read_min"]/r["sdk_ns"] for r in tails),
                                 max_post_ns=max(r["post_max"] for r in tails))
    main = [v for v in stages if v["cohort"]=="metrics"]
    def counts(name):
        taken = [v for v in main if v["metric"]==name]
        return dict(n=sum(v["present"] for v in taken), negative=sum(v["negative"] for v in taken))
    prefix = {(v["block"],v["slot"],v["metric"]):mean(v) for v in stages
              if v["run"]=="T12" and v["cohort"]=="prefix_4059"}
    changes = []
    for s in range(3):
        diff = {k:val-prefix[5,s,k] for (i,j,k),val in prefix.items() if i==6 and j==s and (5,s,k) in prefix}
        wait = diff["begin_to_read_state"]
        parts = ("begin_to_request_tx","request_step_to_response_tx","paired_unattributed")
        shares = [diff[x]/wait for x in parts] if s<2 else []
        require(not shares or abs(1-sum(shares))<1e-10,"unbalanced ReadIndex growth")
        changes.append(dict(slot=s,read_fraction_of_service_growth=wait/diff["dispatch_to_done"],
                            read_growth_ns=wait,shares=dict(zip(parts,shares))))
    full = [w for w in windows if w["kind"]=="full"]
    robust = [w for w in full if w["robust1"] and w["arm"]=="B"]
    summary = dict(offline=True,qualification=False,profiles=profiles,first_second_p99_cut_ms=cuts,
                   blocks=len(blocks),successful=sum(b["success"] for b in blocks),
                   warmup=sum(b["warmup"] for b in blocks),
                   service_calls=sum(b["success"] for b in blocks if b["arm"]=="B"),
                   bindings=sum(b["identities"] for b in blocks),
                   unused_origins=sum(b["extra_origins"] or 0 for b in blocks),
                   adjacent_correlation_inversions=sum(b["out_of_order"] or 0 for b in blocks),
                   sessions_by_event={n:counts(n) for n in ("state_to_response_step","paired_unattributed",
                                       "request_tx_to_send_cancelled","first_ack_to_response","first_ack_to_local_state")},
                   t12_changes=changes,full_slot_windows=len(full),robust_in_B=dict(
                       n=len(robust), by_slot=dict(Counter(w["slot"] for w in robust)),
                       by_block=dict(Counter(label(w) for w in robust)),
                       starts=sum(w["starts"] for w in robust),replies=sum(w["replies"] for w in robust),
                       done_min=sum(w["done_min"] for w in robust),done_max=sum(w["done_max"] for w in robust),
                       max_abs_difference=max(max(abs(w[f]-w["replies"]) for f in ("done_min","done_max"))
                                              for w in robust),
                       min_dispatch_ns=min(w["dispatch_min"] for w in robust),
                       min_read_ns=min(w["read_min"] for w in robust)))
    emit(folder/"summary.json",summary)
    data = {}
    for row in blocks:
        name = label(row)
        rank, = [v for v in ranks if label(v)==name and v["rank"]==1729]
        parts = {k:rank[k] for k in ("pre_min","pre_max","post_min","post_max","previous_service_min",
                                      "previous_read_min","dispatch_to_done","begin_to_read_state","done_to_poll",
                                      "before_sdk","sdk_ns","id","slot")}
        times = []
        for w in windows:
            if label(w)!=name or w["kind"] not in ("short","full","partial","drain","release_last_half"):
                continue
            c = pairs.get(key(w),{})
            times.append([w[q] for q in ("slot","kind","a_ns","b_ns","starts","replies","pending_R","peak",
                                          "done_min","done_max","dispatch_min","read_min","robust1")]+[c.get("no_done_ns")])
        data[name] = dict(meta=row,rank=parts,windows=times)
    template = Path(__file__).with_name("viewer.html").read_text(encoding="utf-8")
    payload = json.dumps(data,ensure_ascii=True,separators=(",",":"),sort_keys=True)
    require("<" not in payload and template.count("/*INPUT*/")==1, "viewer data")
    with (folder/"overview.html").open("x", encoding="utf-8",newline="\n") as f:
        f.write(template.replace("/*INPUT*/",payload))
    print("summary and 63-block view ready")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    render(parser.parse_args().folder)
