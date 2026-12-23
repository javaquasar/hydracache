"""Reconstruct D1 backlog and recovery from immutable §191 rows."""
import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "local189"))
from d1_verify import duration_rows, order_stat

WINDOWS = (1, 4, 16)
SECOND = 10**9


def need(condition, reason):
    if not condition:
        raise ValueError(reason)


def verify_manifest(root, manifest, expected):
    seen = set()
    for line in manifest.read_text(encoding="utf-8").splitlines():
        need(re.fullmatch(r"[a-f0-9]{64}  [^\\:\x00]+", line), "malformed SHA256 record")
        digest, name = line.split("  ", 1)
        path = root / name
        need(not Path(name).is_absolute() and ".." not in Path(name).parts
             and path.resolve().is_relative_to(root.resolve()) and name not in seen,
             "unsafe or duplicate SHA256 record")
        need(sha256(path.read_bytes()).hexdigest() == digest, f"SHA256 mismatch for {name}")
        seen.add(name)
    need(len(seen) == expected, "manifest entry count")
    return seen


def quantiles(numbers):
    numbers = sorted(numbers)
    if not numbers:
        return None
    return dict(p50=numbers[(len(numbers) - 1) // 2],
                p99=numbers[(99 * len(numbers) + 99) // 100 - 1],
                maximum=numbers[-1])


def episodes(rows, lag, debt, fresh, tail, threshold):
    """Contiguous measurement rows with lag at least threshold."""
    index = 0
    out = []
    while index < len(rows):
        if lag[index] < threshold:
            index += 1
            continue
        first = index
        index += 1
        while index < len(rows) and lag[index] >= threshold:
            index += 1
        peak = max(range(first, index), key=lag.__getitem__)
        # A fresh threshold-size residual inside a run is a further observed
        # excess over both the deadline and previous terminal. It is not a
        # scheduler attribution. The terminal boundary may itself stall.
        rebounds = sum(fresh[i] >= threshold for i in range(first + 1, index))
        service_hits = sum(rows[i][3] - rows[i][1] >= threshold
                           for i in range(max(first - 1, 0), index - 1))
        out.append(dict(first=first, peak=peak, last=index - 1,
                        lag_peak_ns=lag[peak], length=index-first,
                        observed_recovery=index < len(rows),
                        recovery_rows=index-peak if index < len(rows) else None,
                        recovery_ns=rows[index][1]-rows[peak][1] if index < len(rows) else None,
                        lag_drop_after_peak=sum(lag[i]<lag[i-1] for i in range(peak+1,index)),
                        onset_fresh_ns=fresh[first], onset_debt_ns=debt[first],
                        trailing_threshold_residuals=rebounds,
                        above_threshold_terminal_spans=service_hits,
                        tail_count=sum(i in tail for i in range(first,index)),
                        coerced_by_prior_terminal=sum(debt[i] >= threshold for i in range(first,index))))
    return out


def reconstruct(rows, rate, spans):
    # Stable nearest-rank suffix as in §191, including the p99-ranked row.
    tails = set(sorted(range(len(rows)), key=spans.__getitem__)[(len(rows)*99+99)//100-1:])
    dispatch = [row[2]-row[1] for row in rows]
    gaps = [rows[i][1]-rows[i-1][3] for i in range(1,len(rows))]
    stats = dict(count=len(rows), tail=len(tails), dispatch_ns=quantiles(dispatch),
                 between_calls_ns=quantiles(gaps), p99_ns=order_stat(spans,99))
    if not rate:
        stats['gap_context'] = {
            str(k): dict(gap_over=k, gaps=sum(g>=k for g in gaps),
                         ranked_tail_preceded_by_gap=sum(i in tails and gaps[i-1]>=k for i in range(1,len(rows))),
                         non_tail_preceded_by_gap=sum(i not in tails and gaps[i-1]>=k for i in range(1,len(rows))))
            for k in (5000,10000,50000)
        }
        clusters = episodes(rows,[int(i in tails) for i in range(len(rows))],
                            [0]*len(rows),[0]*len(rows),tails,1)
        worst = max(range(len(rows)), key=spans.__getitem__)
        peak = next(c for c in clusters if c['first'] <= worst <= c['last'])
        edge = peak['last']+1
        stats['dispatch_clusters'] = dict(adjacent_tail=sum(i-1 in tails for i in tails),
                                          singleton=sum(i-1 not in tails and i+1 not in tails for i in tails),
                                          count=len(clusters), maximum_rows=max(c['length'] for c in clusters),
                                          peak_index=worst, peak_episode_rows=peak['length'],
                                          peak_ns=spans[worst],
                                          following_rows=edge-worst if edge<len(rows) else None,
                                          following_start_delta_ns=rows[edge][1]-rows[worst][1] if edge<len(rows) else None,
                                          after_peak_completion_gap_ns=gaps[worst] if worst<len(gaps) else None)
        return stats
    lag = [r[1]-r[0] for r in rows]
    debt = [0] + [max(0,rows[i-1][3]-rows[i][0]) for i in range(1,len(rows))]
    fresh = [x-y for x,y in zip(lag,debt)]
    need(min(fresh)>=0, "negative residual after previous terminal")
    step = (SECOND + rate - 1) // rate
    stats.update(step_ns=step, lag_ns=quantiles(lag), fresh_ns=quantiles(fresh),
                 inherited_ns=quantiles(debt),
                 ranked_tail_lag_majority=sum(lag[i]>dispatch[i] for i in tails),
                 ranked_tail_inherited_majority=sum(2*debt[i]>spans[i] for i in tails),
                 ranked_tail_fresh_majority=sum(2*fresh[i]>spans[i] for i in tails),
                 ranked_tail_only_fresh_lag=sum(debt[i]==0 and lag[i]>dispatch[i] for i in tails),
                 sensitivity={})
    for k in WINDOWS:
        bound = step * k
        runs = episodes(rows, lag, debt, fresh, tails, bound)
        distinct = [r for r in runs if r['tail_count']]
        event = max(runs,key=lambda r:r['lag_peak_ns'],default=None)
        stats['sensitivity'][str(k)] = dict(
            episodes=len(runs), tail_episodes=len(distinct),
            censored=sum(not r['observed_recovery'] for r in runs),
            single_row=sum(r['length']==1 for r in runs),
            tail_in_single_row=sum(r['tail_count'] for r in distinct if r['length']==1),
            max_episode_length=max((r['length'] for r in runs),default=0),
            tail_in_episodes=sum(r['tail_count'] for r in distinct),
            tail_in_recovery_without_further_threshold_residual=sum(r['tail_count'] for r in distinct
                if r['onset_fresh_ns'] >= bound and not r['trailing_threshold_residuals']
                and not r['above_threshold_terminal_spans'] and r['length']>1),
            tail_with_inherited_at_threshold=sum(debt[i]>=bound for i in tails),
            peak_episode=event,
            top_three_tail_episode_count=sum(sorted((r['tail_count'] for r in distinct),reverse=True)[:3]))
    return stats


def arm(root, path, seen, group):
    rel = path.relative_to(root).as_posix()
    need(rel in seen and path.with_name("rows.json").relative_to(root).as_posix() in seen,
         "unmanifested receipt or rows")
    receipt = json.loads(path.read_bytes())
    blob = path.with_name("rows.json").read_bytes()
    need(sha256(blob).hexdigest()==receipt['rows_sha256'], "rows disagree with receipt")
    raw = json.loads(blob)
    rate = receipt["offered_ops_per_sec"]
    spans = duration_rows(raw, receipt["payload_bytes"], rate, receipt["samples"], receipt["warmup"])
    result = reconstruct(raw['rows'],rate,spans)
    need(raw['pid']==receipt['pid'] and result['p99_ns']==receipt['p99_ns'], "PID or rank mismatch")
    result.update(path=rel, group=group, pid=raw['pid'], payload=receipt["payload_bytes"],
                  rate=rate, role=receipt['role'], cpu=receipt['cpu'],
                  start_unix_ns=receipt['start_unix_ns'], end_unix_ns=receipt['end_unix_ns'])
    return result


def inventories(workspace):
    base = workspace / "target/od7-pipeline-075/section-191"
    main = base / "d1/attempt-03"
    supplement = base / "d1-supp/attempt-01"
    paths = (base/"d1/D1-CONTENTS.sha256",base/"d1-supp/D1-SUPP-CONTENTS.sha256")
    pinned = [verify_manifest(workspace,p,n) for p,n in zip(paths,(1059,122))]
    for root, group, expected, seen in (
        (main/"local-d1-repeat","principal",150,pinned[0]),
        (main/"controls","ABBA",48,pinned[0]),
        (supplement/"controls","BAAB",24,pinned[1]),
    ):
        receipts=sorted(root.rglob("receipt.json"))
        need(len(receipts)==expected,"unexpected arm inventory")
        yield paths, [(p,group if group!="principal" else
                       ("calibration" if "calibration" in p.parts else p.parent.parent.parent.name),
                       seen) for p in receipts]


def aggregate(arms):
    grouped = defaultdict(list)
    for a in arms:
        key=(a['group'],a['payload'],a['rate'],a['role'])
        grouped[key].append(a)
    results = []
    for (group,payload,rate,role), samples in sorted(grouped.items()):
        results.append(dict(group=group,payload=payload,rate=rate,role=role,
                            arms=len(samples), rows=sum(r['count'] for r in samples),
                            tail=sum(r['tail'] for r in samples),
                            inherited=sum(r.get('ranked_tail_inherited_majority',0) for r in samples),
                            fresh=sum(r.get('ranked_tail_fresh_majority',0) for r in samples)))
    return results


def main(workspace):
    arms=[]
    for manifests, inventory in inventories(workspace):
        arms.extend(arm(workspace,p,s,g) for p,g,s in inventory)
    ordered=sorted(arms,key=lambda a:a['start_unix_ns'])
    need(len({r['pid'] for r in ordered})==222, "repeated process")
    need(all(r['start_unix_ns']<r['end_unix_ns'] for r in ordered)
         and all(a['end_unix_ns']<=b['start_unix_ns'] for a,b in zip(ordered,ordered[1:])), "overlap")
    for group, expected in (("AA",72),("AB",72),("calibration",6),("ABBA",48),("BAAB",24)):
        need(sum(a["group"].upper()==group.upper() for a in arms)==expected,"group count: "+group)
    return dict(arms=arms, aggregate=aggregate(arms), manifests={p.name:sha256(p.read_bytes()).hexdigest()
                                                               for p in manifests},
                release_eligible=False)


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace",default=Path("."),type=Path)
    opt=parser.parse_args()
    print(json.dumps(main(opt.workspace.resolve()),indent=2,allow_nan=False))

