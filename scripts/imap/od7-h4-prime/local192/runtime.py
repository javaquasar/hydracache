"""Cross-check common seconds against existing Linux samples, with no interpolation."""
import json
from pathlib import Path
import statistics
import sys
import hashlib

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'local190'))
from replay import verify_manifest, need
D=Path('target/od7-pipeline-075/section-192')
OLD=D.with_name('section-191')
S=1000000000


def join(a, samples, origin, control):
    need(origin==a['phase_origin_ns'], 'different origins')
    top=next(w for w in a['widths'] if w['width_ns']==S)
    shared=set(top['sdk_p50']['bins'])
    need(len(top['bins'])==30 and 0<len(shared)<=6,'seconds')
    need(control['leader']==a['leader'] and control['variant'] in 'BCD','profile')
    def tasks(s):
        return {r[1]:r for r in s['tasks']}
    def label(r):
        return 'client' if r[0]==3 else 'grid' if r[2]=='hydracache-grid' else 'other'
    records=[]
    for i,window in enumerate(top['bins']):
        begin=origin+(2+i)*S
        block=[s for s in samples if begin<=s['begin']<=s['end']<begin+S]
        need(len(block)>=7, 'insufficient observations')
        elapsed=block[-1]['end']-block[0]['end']
        need(0.65*S<=elapsed<S, 'insufficient duration')
        counters={name:dict(cpu=0,invol=0,raw_wait=0) for name in ['grid','client','other']}
        for first,last in zip(block,block[1:]):
            x,y=tasks(first),tasks(last)
            need(first['end']<=last['begin'] and last['end']-first['end']<=250000000,'gap')
            for tid in x.keys()&y.keys():
                need(x[tid][:3]==y[tid][:3],'task mismatch')
                group=counters[label(x[tid])]
                for key,index in [('cpu',5),('raw_wait',6),('invol',9)]:
                    delta=y[tid][index]-x[tid][index]
                    need(delta>=0,'counter backwards')
                    group[key]+=delta
        row=dict(second=i,shared=i in shared,get_s=sum(r['count'] for r in window),
                 coverage_ns=elapsed,max_scan_ns=max(s['end']-s['begin'] for s in block))
        for group,v in counters.items():
            row[group+'_running_ms_s']=1000*v['cpu']/elapsed
            row[group+'_invol_s']=S*v['invol']/elapsed
            row[group+'_wait_counter_ms_s']=1000*v['raw_wait']/elapsed
        records.append(row)
    def medians(yes):
        items=[r for r in records if r['shared']==yes]
        return {k:statistics.median(r[k] for r in items) for k in records[0] if k not in ('second','shared')}
    return dict(name=a['attempt'],variant=control['variant'],shared=sorted(shared),slow=medians(True),
                rest=medians(False),seconds=records)


def analyze():
    path=D/'c1/timeline-01.json'
    need(hashlib.sha256(path.read_bytes()).hexdigest()=='2eafd249f311f29020114235b38baa32cbf1b4b3455bb969136f75851464ff82','timeline input')
    arms={a['attempt']:a for a in json.loads(path.read_bytes())['attempts']}
    out=[]
    for n in ('10','11','12','13','14','17'):
        root=OLD/'unpacked'/n
        verify_manifest(root,OLD/f'attempt-{n}.sha256')
        z=json.loads((root/'c1-off/phase.json').read_bytes())['measurement']['clock']['start_mono_ns']
        obs=json.loads((root/'threads.json').read_bytes())
        out.append(join(arms[n],obs,z,json.loads((root/'placement.json').read_bytes())))
    return out


if __name__=='__main__':
    print(json.dumps(analyze(),indent=2,allow_nan=False))
