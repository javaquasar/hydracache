"""Prespecified marginal shifts. Never sum or normalize individual medians."""
from collections import defaultdict
import csv
import gzip
import json
from statistics import median

from h6_tail import D, PARTS, need, rank


def analyze():
    keys=['schedule','owner_wait',*PARTS]
    with gzip.open(D/'run-03/rows.csv.gz','rt') as f:
        rows=[{k:int(r[k]) for k in ['block','id','slot',*keys]} for r in csv.DictReader(f)]
    need(len({(r['block'],r['id']) for r in rows})==len(rows)==49152,'identity')
    cut=rank([r['schedule'] for r in rows],99)
    controls=defaultdict(list)
    for r in rows:
        need(sum(r[k] for k in PARTS)==r['schedule'],'mismatched GET')
        if r['schedule']<=cut:
            controls[r['block'],r['slot']].append(r)
    need(len(controls)==12,'strata')
    refs={s:{k:median(r[k] for r in group) for k in keys} for s,group in controls.items()}
    out={}
    for role,slots in [('follower',(0,1)),('leader',(2,))]:
        for keep in [True,False]:
            cases=[r for r in rows if r['schedule']>cut and r['slot'] in slots and
                   (keep or r['schedule']<=30000000)]
            out[role+('_all' if keep else '_under30')]=dict(n=len(cases),median_shift_ns={
                k:median(r[k]-refs[r['block'],r['slot']][k] for r in cases) for k in keys})
    return out


if __name__=='__main__':
    print(json.dumps(analyze(),indent=2))
