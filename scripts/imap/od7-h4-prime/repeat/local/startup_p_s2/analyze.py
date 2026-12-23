"""Reduce the §175a archives without reusing the tester's interpretation of the event stream."""
import argparse
import collections
import csv
from datetime import datetime
import hashlib
import json
from pathlib import Path
import tarfile

import experiment as ex


def rows_csv(path, rows):
    fields = list(dict.fromkeys(k for row in rows for k in row))
    with path.open('x',encoding='utf8',newline='') as stream:
        writer=csv.DictWriter(stream,fieldnames=fields,lineterminator='\n')
        writer.writeheader()
        writer.writerows(rows)


def one(events, name, point=None, required=True):
    matches=[r for r in events if r['event']==name and
             (point is None or r['data']['point']==point)]
    ex.need(len(matches)==1 or (not required and not matches), f'ambiguous {name} {point}')
    return matches[0] if matches else None


def extract(path):
    with tarfile.open(path) as raw:
        items={m.name:raw.extractfile(m).read() for m in raw}
    return items


def timeline(tag, spec, files, people, tick_rows, ballots, changes):
    """Use only the first 16 successful real tick calls. Resolve vote edges by complete identity."""
    journals={i:[json.loads(line) for line in files[key].splitlines()]
              for i in range(3) if (key:=f'startup/member-{i}.jsonl') in files}
    ex.need(set(journals)==set(range(3))-{spec['omit_member']},'participant set')
    recorded=spec['record']
    mode=spec['position']
    for slot,events in journals.items():
        ex.need(all((row['seq'],row['slot'],row['pid'])==(i,slot,events[0]['pid'])
                    for i,row in enumerate(events)) and
                all(x['ns']<=y['ns'] for x,y in zip(events,events[1:])), 'journal identity or sequence')
    if spec['omit_member'] is not None:
        controls=[]
        for slot,events in journals.items():
            timeouts=[r['data']['point'] for r in events if r['event']=='barrier_timeout']
            ex.need(timeouts and not any(r['event'] in ('vote_send_submit','campaign_begin',
                    'tick_call','timer_origin','barrier_release') for r in events),'omitted member')
            controls.append(dict(slot=slot,timeouts=timeouts,closed=events[-1]['event']=='closed'))
        return dict(missing_member=spec['omit_member'],timeouts=controls)
    ids={}
    for slot,events in journals.items():
        local_ids={e['data']['local_id'] for e in events if e['event']=='state'}
        ex.need(len(local_ids)==1 and events[-1]['event']=='closed','incomplete state trace')
        ids[local_ids.pop()]=slot
    ex.need(len(ids)==3, 'raft identities')
    ranks={ids[number]:i for i,number in enumerate(sorted(ids))}
    ready={i:one(v,'serve_polled_pending')['ns'] for i,v in journals.items()}
    bind={i:one(v,'bind_begin')['ns'] for i,v in journals.items()}
    edge=max(ready.values())
    start=one(journals[2],'campaign_begin')['ns']
    sent,returned,delivered=(collections.defaultdict(list) for _ in range(3))
    offsets=[]
    for slot,events in journals.items():
        def stamp(name):
            return one(events,name)['ns']-edge
        origin=one(events,'timer_origin')['data']
        release=one(events,'barrier_release','tick',required=(mode=='s2'))
        released=release['ns'] if release else None
        ex.need((released is None and mode=='p') or
                (released is not None and edge<=released<=origin['before_ns']), 'timer gate')
        calls=[e for e in events if e['event']=='tick_call']
        returns=[e for e in events if e['event']=='tick_return']
        ex.need(len(calls)==len(returns)==16 and origin['period_ns']==50000000, 'incomplete timer trace')
        due_before_t=late_at_release=uncertain=0
        for i,(c,r) in enumerate(zip(calls,returns,strict=True)):
            delta=c['data']['due_offset_ns']
            ex.need(delta==i*50000000 and c['data']['index']==r['data']['index']==i
                    and r['data']['succeeded'] and c['ns']<=r['ns'], 'tick witness')
            low,high=origin['before_ns']+delta,origin['after_ns']+delta
            due_before_t+=int(i>0 and high<=edge)
            if released is not None and i>0:
                late_at_release+=int(high<=released)
                uncertain+=int(low<=released<high)
            tick_rows.append(dict(tag=tag,slot=slot,index=i,due_lower_rel_ns=low-edge,due_upper_rel_ns=high-edge,
                                call_rel_ns=c['ns']-edge,return_rel_ns=r['ns']-edge,
                                before_ready=c['ns']<edge,before_campaign=c['ns']<start))
        indexes=[i['ns'] for i in calls]
        threshold=5+2*ranks[slot]
        offsets.append(dict(tag=tag,slot=slot,mode=mode,minimum_election_ticks=threshold,
                  delay_ms=spec['delays_ms'][slot],bind_rel_ns=bind[slot]-edge,bind_ok_rel_ns=stamp('bind_ok'),
                  ready_rel_ns=ready[slot]-edge,origin_lower_rel_ns=origin['before_ns']-edge,
                  origin_upper_rel_ns=origin['after_ns']-edge,
                  release_rel_ns=released-edge if released is not None else None,
                  first_tick_rel_ns=indexes[0]-edge,pre_ready_calls=sum(t<edge for t in indexes),
                  pre_campaign_calls=sum(t<start for t in indexes),nonzero_due_by_ready=due_before_t,
                  late_by_release=late_at_release if released is not None else None,
                  uncertain_at_release=uncertain if released is not None else None,
                  compressed_gaps=sum(b-a<25000000 for a,b in zip(indexes,indexes[1:])),
                  first_tick_witness=one(events,'first_tick',required=False) is not None,
                  closed_rel_ns=events[-1]['ns']-edge))
        for event in events:
            t=event['ns']
            kind=event['event']
            item=event['data']
            if kind=='state':
                changes.append(dict(tag=tag,slot=slot,relative_ns=t-edge,point=item['point'],term=item['term'],
                                   role=item['role'],leader=ids.get(item.get('leader'))))
            if kind not in ('vote_send_submit','vote_send_return','vote_step_begin'):
                continue
            vote=item['vote'] if kind=='vote_send_return' else item
            key=(vote['type'],ids[vote['from']],ids[vote['to']],vote['term'],vote['reject'])
            ex.need((key[2] if kind=='vote_step_begin' else key[1])==slot,'wrong vote participant')
            group={'vote_send_submit':sent,'vote_send_return':returned,'vote_step_begin':delivered}[kind]
            group[key].append(event)
    people.extend(offsets)
    requests=[]
    for key,submissions in sent.items():
        typ,source,target,term,reject=key
        unique=len(submissions)==len(returned[key])==1
        back=returned[key][0] if unique else None
        for submit in submissions:
            t=submit['ns']
            early=bool(unique and t<=back['ns']<bind[target] and back['data']['connect_error']
                     and back['data']['http_status'] is None and not any(r['ns']<bind[target] for r in delivered[key]))
            request=typ in ('MsgRequestPreVote','MsgRequestVote')
            ballot=dict(tag=tag,source=source,target=target,kind=typ,term=term,reject=reject,
                  sent_rel_ns=t-edge,from_campaign_ns=t-start,
                  sent_before_ready=t<edge,sent_before_target_bind=t<bind[target],
                  sent_before_target_ready=t<ready[target],sent_before_campaign=t<start,
                  before_bind_error=early,unique=unique,
                  returned_rel_ns=back['ns']-edge if unique else None,
                  connect_error=back['data']['connect_error'] if unique else None,
                  http=back['data']['http_status'] if unique else None,
                  step_count=len(delivered[key]),
                  source_ticks_before_send=sum(e['event']=='tick_call' and e['ns']<t for e in journals[source]))
            ballots.append(ballot)
            if request:
                requests.append(ballot)
    return dict(campaign_rel_ns=start-edge,campaign_return_rel_ns=one(journals[2],'campaign_return')['ns']-edge,
          pre_ready_calls=sum(p['pre_ready_calls'] for p in offsets),
          pre_ready_requests=sum(b['sent_before_ready'] for b in requests),
          pre_campaign_requests=sum(b['sent_before_campaign'] for b in requests),
          requests_before_target_bind=sum(b['sent_before_target_bind'] for b in requests),
          requests_before_target_ready=sum(b['sent_before_target_ready'] for b in requests),
          proven_prebind_errors=sum(b['before_bind_error'] for b in requests),
          pre_campaign_prevote=sum(b['sent_before_campaign'] and b['kind']=='MsgRequestPreVote' for b in requests),
          pre_campaign_vote=sum(b['sent_before_campaign'] and b['kind']=='MsgRequestVote' for b in requests),
          nonzero_due_by_ready=sum(p['nonzero_due_by_ready'] for p in offsets),
          overdue_at_release=sum(p['late_by_release'] for p in offsets) if mode=='s2' else None,
          ambiguous_at_release=sum(p['uncertain_at_release'] for p in offsets) if mode=='s2' else None)

def replay(d, out):
    reg=ex.read(d/'registration.json')
    receipt=ex.read(d/'complete.json')
    digest=ex.sha(d/'registration.json')
    ex.need(digest==receipt['registration_sha256']==ex.read(d/'seal.json')['registration_sha256']
            and not reg['qualification'] and not reg['workload'] and not reg['replacement']
            and reg['protocol_sha256']==ex.PIN and reg['runner_sha256']==ex.sha(ex.HERE/'runner.py'),
            'registration changed')
    variant=reg['startup_cases'][0]['build']
    ex.need(reg['startup_cases']==ex.cases(ex.read(d/(variant+'-build.json')))
            and reg['pins']==ex.pins(d,variant),'case order or pins')
    expected=ex.read(d.parent/'section-175/clean-175-aa/references/aa-b-c1-2.json')
    reports,people,ticks,votes,states=[],[],[],[],[]
    last=datetime.fromisoformat(reg['registered'])
    for spec,stored in zip(reg['startup_cases'],receipt['starts'],strict=True):
        tag=spec['tag']
        proof=ex.inspect(d,spec,reg)
        ex.need(proof==stored==ex.read(d/'dispatch'/(tag+'.json')) and
                last<=datetime.fromisoformat(proof['started'])<datetime.fromisoformat(proof['finished']),
                'changed receipt or overlapping intervals')
        last=datetime.fromisoformat(proof['finished'])
        files=extract(d/'runs'/(tag+'.tar.gz'))
        ref=json.loads(files['reference.json'])
        ex.need(all(ref[n]==expected[n] for n in ('leader_slot','owners','roster','map_sha256')),
                'map mismatch')
        result=json.loads(files.get('evidence/verdict.json',b'{"passed":false}'))
        phase=json.loads(files['startup/plan.json'])
        ex.need(phase['order']==[2,0,1] and phase['only'] and phase['record']==spec['record']
                and phase['barrier']==(spec['position']=='s2') and phase['delays_ms']==spec['delays_ms'],
                'wrong startup plan')
        snapshots={}
        for name in ('initial','stable','stable-after-initial-refusal','startup-final'):
            key='evidence/owners-'+name+'.json'
            if key not in files:
                continue
            doc=json.loads(files[key])
            obs=doc['observation']['Ok']
            ex.need(obs['owners']==ref['owners'] and len(obs['owners'])==271,'role assignment changed')
            snapshots[name]=dict(leader=obs['leader_slot'],term=obs['placement']['leader']['term'],
                                 accepted=doc['passed'],map_matches=doc['map_sha256']==ex.MAP)
        admitted=result['passed']
        if admitted:
            checks=json.loads(files['evidence/owner-controls-162.json'])
            ex.need(all(s['leader']==2 and s['term']==1 and s['map_matches'] and s['accepted']
                        for s in snapshots.values()) and len(snapshots)==3 and
                    checks['changed_term_rejected'] and checks['restored_accepted']
                    and checks['alternate_leaders_rejected']==[0,1] and
                    checks['role_swaps_rejected']==list(range(271)), 'incorrect acceptance')
        label='accepted'
        if not admitted:
            if spec['omit_member'] is not None:
                label='missing_member'
            elif spec['omit_tick'] is not None:
                label='missing_first_tick'
            elif snapshots.get('initial',{}).get('leader')!=2:
                label='initial_leader'
            elif any(s['term']!=1 for s in snapshots.values()):
                label='term'
            else:
                label='other_refusal'
        timing=None
        if spec['record']:
            timing=timeline(tag,spec,files,people,ticks,votes,states)
        else:
            ex.need(not any(n.startswith('startup/') and n.endswith('.jsonl') for n in files),'recorded OFF')
        row=dict(tag=tag,pair=spec['pair'],mode=spec['position'],record=spec['record'],
                 delayed_slot=next((i for i,n in enumerate(spec['delays_ms']) if n),None),
                 outcome=label,admitted=admitted,native_exit=proof['native_exit'],
                 archive_sha256=proof['sha256'],snapshots=snapshots,trace=timing)
        reports.append(row)
        print(tag,label, (timing or {}).get('pre_ready_calls'),(timing or {}).get('pre_campaign_vote'))
    ex.need(len(reports)==len({r['archive_sha256'] for r in reports})==22,'incomplete matrix')
    out.mkdir(parents=True,exist_ok=False)
    ex.save(out/'outcomes.json',dict(registration_sha256=digest,qualification=False,rows=reports))
    summary=[]
    for row in reports:
        record={k:v for k,v in row.items() if k not in ('snapshots','trace')}
        for point,values in row['snapshots'].items():
            record[point+'_slot']=values['leader']
            record[point+'_term']=values['term']
        record.update({k:v for k,v in (row['trace'] or {}).items() if k!='timeouts'})
        summary.append(record)
    by_time=lambda v: (v['tag'],v.get('relative_ns',v.get('sent_rel_ns')))
    rows_csv(out/'starts.csv',summary)
    rows_csv(out/'members.csv',people)
    rows_csv(out/'ticks.csv',ticks)
    rows_csv(out/'ballots.csv',sorted(votes,key=by_time))
    rows_csv(out/'states.csv',sorted(states,key=by_time))


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('work',type=Path)
    parser.add_argument('out',type=Path)
    args=parser.parse_args()
    replay(args.work.resolve(),args.out)
