"""Independently replay four sequential 128 B owner GET A/A pairs."""
import argparse
import json
from pathlib import Path
import math
from replay import reserve_check, verify_manifest, grid, load, Evidence, need, same_fields, ordered, digest


def evaluate(arms):
    need(len(arms)==8, 'expected eight arms')
    pairs=[]
    for i in range(0,8,2):
        a,b=arms[i:i+2]
        x,y=a['p99_ns'],b['p99_ns']
        need(type(x) is int and type(y) is int and min(x,y)>0,'invalid p99')
        pairs.append(dict(pair=i//2+1,a_ns=x,b_ns=y,delta_pct=(y-x)*100/x,
                          passed=(abs(y-x)*100<=5*x)))
    return pairs


def check(root,design):
    reg=grid.read(root/'grid.json')
    registration,_=grid.grid_identity(root)
    need(registration==reg['registration_sha256'],'registration')
    need(not (root/'stop').exists() and not list((root/'commands').iterdir()) and
         not list((root/'results').glob('[0-9]*')),'unexpected cancellation or probe')
    names=[f'pair-{i}-{arm}' for i in range(1,5) for arm in ('a','b')]
    same_fields(design,dict(sequence=names,measure_s=30,warmup_s=2,seed=75007,slot_cap=100000),'AA design')
    need(sorted(p.name for p in root.glob('pair-*'))==names,'pair membership')
    profile=load._profile(reg,128)
    arms=[]
    last=0
    before_plans=set()
    prior_index=None
    for name in names:
        arm=root/name
        ev=Evidence(arm)
        label='c1-off'
        phase=load._observations(ev,label,profile,'read',1)
        plan=ev.read('c1-off/plan.json')
        before_plans.add(ev.files['c1-off/plan.json'])
        need(len(before_plans)==1,'key plan mismatch')
        before,after=(ev.read(f'c1-off/state-{which}.json') for which in ['before','after'])
        need(before['keys']==after['keys'] and len(before['keys'])==271,'readback differs')
        for p,row in enumerate(before['keys']):
            same_fields(row,dict(partition=p,owner=profile['placement']['primary'][p],
                                  key=digest(plan['keys'][p][0].encode()),has_expiry=False,
                                  value=phase.rows[0]['observed_value_sha256']),'state identity')
        status=[ev.read('c1-off/'+key+'.json') for key in ['before','after','after-readback']]
        times=[load._placement_receipt(ev,label,edge,profile) for edge in ['before','after','after-readback']]
        ordered([last+1,before['started_ns'],before['finish_ns'],*times[0],phase.origin,
                 phase.origin+phase.elapsed,*times[1],after['started_ns'],after['finish_ns'],*times[2]],'arm timeline')
        last=times[2][-1]
        index=status[0]['status'][0]['commit']
        need(type(index) is int and all(r['dashboard']['commit_index']==r['dashboard']['applied_index']
             ==r['commit']==r['applied']==index for snap in status for r in snap['status']),'index movement')
        need(prior_index is None or index==prior_index+271,'unexpected mutations between arms')
        prior_index=index
        report=load._window(phase.rows,None,closed=True)
        need(not report['problems'] and phase.peak==1,'failed closed control')
        full=report['full']
        need(math.isclose(ev.read('rate.json')['actual_ops_per_sec'],full['actual_ops_per_sec'],rel_tol=1e-14),
             'completion rate')
        arms.append(dict(name=name,commit=index,planned_limit=100000,issued=len(phase.rows),
                         completed=full['completed'],p99_ns=full['p99_ns'],ops_per_sec=full['actual_ops_per_sec'],
                         drain=report['drain'],files=ev.files))
    reserve_check(root,grid.read(root/names[0]/'c1-off/state-before.json')['started_ns'],last)
    need((root/'exit').read_text().strip()=='0','process failure')
    pairs=evaluate(arms)
    return dict(registration_sha256=registration,arms=arms,pairs=pairs,passed=all(p['passed'] for p in pairs),
                release_eligible=False)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root',type=Path)
    parser.add_argument('design',type=Path)
    args=parser.parse_args()
    manifest=args.root.parent.parent/f"attempt-{args.root.name}.sha256"
    verify_manifest(args.root,manifest)
    result=check(args.root,grid.read(args.design))
    verify_manifest(args.root,manifest)
    print(json.dumps(result,indent=2,allow_nan=False))
