"""Identify the dominant measured interval per ID, not by adding marginal quantiles."""
import argparse
import json
from pathlib import Path
from collections import Counter
import replay
from i5_common import need, rank

INTERVALS=('pre_http_ns','request_to_handler_ns','handler_ns','return_to_headers_ns',
           'headers_to_done_ns','done_to_probe_ns')


def summarize(root):
    trace,rcpt,records=replay.pair(root,replay.grid.read(root/'grid.json'),False)
    need(all(r['hold_ns']==0 and sum(r[k] for k in INTERVALS)==r['rtt_ns'] for r in records),
         'duration decomposition')
    label=replay.grid.read(root/'index-2.json')['label']
    phase=replay.grid.read(root/label/'phase.json')['measurement']
    origin=phase['clock']['start_mono_ns']
    events=[]
    for r in phase['ledger']['attempts']:
        events.extend([(origin+r['primary']['start_ns'],1,r['endpoint_slot']),
                       (origin+r['primary']['reply_ns'],-1,r['endpoint_slot'])])
    events.sort()
    active=[0,0,0]
    index=0
    for row in sorted(records,key=lambda r:r['sent_ns']):
        while index<len(events) and events[index][0]<=row['sent_ns']:
            _,delta,slot=events[index]
            active[slot]+=delta
            index+=1
        row['open_at_send']=list(active)
        row['dominant']=max(INTERVALS,key=row.get)
    def group(rows):
        ordered=sorted(rows,key=lambda r:(r['rtt_ns'],r['id']))
        n,p99=rank([r['rtt_ns'] for r in rows])
        tail=ordered[n-1:]
        return dict(n=len(rows),rank=n,p99_ns=p99,tail_n=len(tail),
                    tail_largest=Counter(r['dominant'] for r in tail),
                    tail_request_majority=sum(r['request_to_handler_ns']*2>r['rtt_ns'] for r in tail),
                    tail_request_80pct=sum(r['request_to_handler_ns']*5>=4*r['rtt_ns'] for r in tail),
                    tail_handler_majority=sum(r['handler_ns']*2>r['rtt_ns'] for r in tail),
                    max_handler_ns=max(r['handler_ns'] for r in rows),
                    closest=min(rows,key=lambda r:-r['late_ns']),peak=ordered[-1])
    by_edge={f'{a}-{b}':group([r for r in records if r['from']==a and r['to']==b])
             for a,b in replay.grid.EDGES}
    return dict(all=group(records),by_edge=by_edge,
                top=sorted(records,key=lambda r:(-r['rtt_ns'],-r['id']))[:101])


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('run',type=Path)
    args=parser.parse_args()
    print(json.dumps(summarize(args.run),indent=2))
