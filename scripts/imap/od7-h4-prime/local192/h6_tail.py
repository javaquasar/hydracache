"""OD-7 §192. Recompute GET-tail attribution from the pinned H6 C1 B paths."""
from collections import defaultdict, Counter
import csv
import gzip
import json
from pathlib import Path
import statistics
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'repeat/local/message_progress'))
import common
from common import need, rank, sha
import stages

D=Path('target/od7-pipeline-075/section-192/h6')
H=common.INPUT.parent
PARTS=['http_pair','ack_phase','release_to_resume','other_wait','outside_wait']
KEYS=['schedule','owner_wait',*PARTS,'forward_http_lo','forward_http_hi',
      'response_poll_to_decode_lo','response_poll_to_decode_hi','response_http_lo','response_http_hi','both_ready_to_submit','both_envelope_to_step']


def reconstruct(r, fixture, ref):
    b,i,s = r['block'],r['id'],r['slot']
    need(r['fixture_run_sha256']==fixture and (b,r['epoch']) in [(1,2),(2,4),(4,7),(7,11)]
         and 0<=i<12288 and s in range(3) and r['term']==1
         and (s==2)==(r['role']=='leader'), 'profile or role')
    v=stages.split(r)
    need(dict(block=b,id=i,slot=s,**v)==ref,'independent stage CSV mismatch')
    v['other_wait']=v['other_local']+v.get('both_ready_to_submit',0)+v.get('both_envelope_to_step',0)
    need(min(v.get(k,0) for k in PARTS)>=0 and sum(v.get(k,0) for k in PARTS)==v['schedule'],
         'GET decomposition')
    health=r['health_probe_overlap_with_wait']
    need(set(health)==({'owner','leader'} if s!=2 else {'owner'}),'health scope')
    need(all(0<item['overlap_ns']<=v['owner_wait'] for item in health['owner'])
         and all(0<=item['lo_ns']<=item['hi_ns'] and item['hi_ns']>0 and item['lo_ns']<=v['owner_wait']
                 for item in health.get('leader',[])),
         'impossible health overlap')
    out=dict(block=b,id=i,slot=s,role=r['role'],health=any(health.values()),
             definite=bool(health['owner']) or any(h['lo_ns']>0 for h in health.get('leader',[])),owner_health=bool(health['owner']),leader_health=bool(health.get('leader')),
             later_context=v['later_context'])
    out.update({k:v.get(k,0) for k in KEYS})
    return out


def describe(rows):
    if not rows:
        return {'n':0}
    out=dict(n=len(rows),health=sum(a['health'] for a in rows),
             definite=sum(a['definite'] for a in rows),owner_health=sum(a['owner_health'] for a in rows),leader_health=sum(a['leader_health'] for a in rows),later_context=sum(a['later_context'] for a in rows),
             first=sum(a['id']==0 for a in rows),
             blocks=dict(Counter(a['block'] for a in rows)))
    for k in KEYS:
        v=[a[k] for a in rows]
        out[k]=dict(mean_ns=statistics.mean(v),p50_ns=rank(v,50),p99_ns=rank(v,99),
                    majority=sum(a[k]*2>a['schedule'] for a in rows))
    out['largest']=dict(Counter(max(PARTS,key=a.get) for a in rows))
    return out


def matched(tail, donors, near):
    # Every row is compared against the mean of actual controls. Do not add component medians.
    by_slot=defaultdict(list)
    for r in donors:
        by_slot[r['block'],r['slot']].append(r)
    sums=Counter()
    for r in tail:
        group=by_slot[r['block'],r['slot']]
        if near:
            group=sorted(group,key=lambda a:(abs(a['id']-r['id']),a['id']))[:5]
        need(len(group)>=5,'insufficient controls')
        for k in ['schedule','owner_wait',*PARTS]:
            sums[k]+=r[k]-sum(a[k] for a in group)/len(group)
    need(abs(sum(sums[k] for k in PARTS)-sums['schedule'])<0.01,'sum of excess')
    return dict(n=len(tail),mean_excess_ns={k:v/len(tail) for k,v in sums.items()},
                share_of_excess_pct={k:100*v/sums['schedule'] for k,v in sums.items()})


def analyze(rows):
    cut=rank([a['schedule'] for a in rows],99)
    tail=[a for a in rows if a['schedule']>cut]
    base=[a for a in rows if a['schedule']<=cut]
    clean=[a for a in rows if not a['health'] and a['id']!=0]
    report=dict(p99_ns=cut, inclusive_n=sum(a['schedule']>=cut for a in rows),
                strict=describe(tail),all=describe(rows),without_health_or_first=describe(clean))
    for role in ['leader','follower']:
        group=[a for a in rows if a['role']==role]
        t=[a for a in tail if a['role']==role]
        w=rank([a['owner_wait'] for a in group],99)
        subset=[a for a in t if not a['health'] and a['id']!=0]
        donors=[a for a in base if not a['health'] and a['id']!=0]
        report[role]=dict(all=describe(group),strict=describe(t),owner_wait_cut=w,
             above_wait=sum(a['owner_wait']>w for a in group),both=sum(a['owner_wait']>w for a in t),
             without_health_or_first=describe(subset),matched=matched(t,base,False),
             nearest=matched(t,base,True),clean_matched=matched(subset,donors,False))
    # Retrospective sensitivity at a fixed 5/10/20/30 ms, no change to the original rank.
    report['long_counts']={str(ms):sum(a['schedule']>ms*1000000 for a in rows) for ms in [5,10,20,30]}
    long=[a for a in tail if a['schedule']>30000000]
    report['long']=describe(long)
    report['long']['min_decode_lo_ns']=min(a['response_poll_to_decode_lo'] for a in long)
    report['long']['min_ns']=min(a['schedule'] for a in long)
    report['long']['decode_at_least_90pct']=sum(a['response_poll_to_decode_lo']*10>=9*a['schedule'] for a in long)
    report['long']['ids']=[[a[k] for k in ('block','id','slot')] for a in long]
    for role in ['leader','follower']:
        short=[a for a in tail if a['role']==role and a['schedule']<=30000000]
        report[role]['non_extreme']=describe(short)
        report[role]['non_extreme_matched']=matched(short,base,False)
        report[role]['non_extreme_nearest']=matched(short,base,True)
    return report


def run():
    registered=json.loads((D/'inputs.json').read_bytes())
    for k,v in registered['inputs'].items():
        need(sha(Path(k))==v,'input '+k)
    m=next(r for r in common.inputs()['runs'] if r['label']=='C1')
    refs={}
    for role in ('leader','follower'):
        with gzip.open(H/f'stages-02/C1-{role}.csv.gz','rt') as f:
            for a in csv.DictReader(f):
                key=int(a['block']),int(a['id'])
                need(key not in refs,'duplicate stage row')
                refs[key]={k:int(v) for k,v in a.items()}
    rows=[];ctx=set();acks=set();members=set()
    for r in common.stream(common.checked(m['ledger'])):
        ref=refs.pop((r['block'],r['id']))
        rows.append(reconstruct(r,m['fixture'],ref))
        ctx.add((r['epoch'],r['context']))
        members.add((r['slot'],r['owner_pid']))
        acks.add((r['epoch'],r['leader_pid'],r['decisive_ack']['id']))
    need(len(ctx)==len(acks)==len(rows)==49152 and not refs and len(members)==3,'coverage')
    report=analyze(rows)
    check=json.loads((H/'stages-02/C1.json').read_bytes())
    need(report['p99_ns']==check['p99_ns'] and report['strict']['n']==check['strict'],'old rank')
    return report, rows


if __name__=='__main__':
    report,rows=run()
    out=Path(sys.argv[1])
    out.mkdir(exist_ok=False)
    common.emit(out/'rows.csv.gz',rows)
    common.save(out/'report.json',report)
    for role in ['leader','follower']:
        r=report[role]
        print(role, r['all']['n'],r['strict']['n'],r['strict']['health'],r['both'])
        print(r['matched'])
