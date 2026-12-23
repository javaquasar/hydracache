"""Cross-check local R9 timestamps and IMap receipts. No budget writer."""
import argparse
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'local189'))
import read_grid as grid
import read_load as load
from i5_common import need, same_fields, Evidence, rank

def ordered(stamps, label):
    need(all(type(t) is int and t > 0 for t in stamps)
         and all(a <= b for a,b in zip(stamps, stamps[1:])), label)

def digest(data):
    return hashlib.sha256(data).hexdigest()

def pair(root, registry, stopped):
    server, client, traces, receipts = {}, {}, [], []
    probes = {}
    for slot in range(3):
        trace = grid.read(root / f'trace-{slot}.json')
        receipt = grid.read(root / f'results/2-{slot}.json')
        same_fields(trace['identity'], dict(slot=slot, pid=registry['members'][slot]['pid'],
                    registration_sha256=registry['registration_sha256']), 'trace identity')
        same_fields(trace, dict(sequence=2,finish_ns=receipt['finish_ns']), 'trace sequence')
        batch = trace['batch']
        same_fields(batch, dict(dropped=0,active=0), 'trace loss or incomplete drain')
        for side, field, rows in [(server, 'to', batch['rows']), (client, 'from', batch['client_rows'])]:
            for r in rows:
                key = r['run'],r['id']
                need(key not in side and r[field]==slot, 'duplicate or misdirected trace')
                side[key]=r
        for seq in range(3):
            source=grid.read(root/f'results/{seq}-{slot}.json')
            for probe in source['series']['samples']:
                key=(seq+1,probe['id'])
                need(key not in probes and probe['issue'] is None, 'duplicate or failed probe')
                probes[key]=(probe,source)
        traces.append(trace)
        receipts.append(receipt)
    need(server.keys()==client.keys()==probes.keys(),'incomplete trace coverage')
    need(min(t['snapshot_ns'] for t in traces) >= max(t['finish_ns'] for t in traces),
         'snapshot before sender barrier')
    records=[]
    for key in sorted(probes):
        row,rec=probes[key]
        s,c=server[key],client[key]
        identity=dict(run=key[0],id=key[1],loaded=True,to=row['to'], **{'from':row['from']})
        same_fields(s,identity,'server')
        same_fields(c,dict(identity,verified=True),'client')
        at=rec['start_ns']
        sent,end=at+row['sent_ns'],at+row['received_ns']
        uncertainty=(rec['bridge_after_ns']-rec['bridge_before_ns']+1)//2
        ss=[s[k] for k in ('entered_ns','body_ready_ns','admitted_ns','reply_ready_ns','handler_return_ns')]
        times=[c['http_start_ns'],*ss,c['headers_ns'],c['body_done_ns'],c['finished_ns']]
        ordered(times,'transport order')
        need(sent-uncertainty<=times[0] and times[-1]<=end+uncertainty,'clock containment')
        hold=0
        if s['hold_start_ns'] is not None or s['hold_end_ns'] is not None:
            ordered([ss[2],s['hold_start_ns'],s['hold_end_ns'],ss[3]],'hold timing')
            hold=s['hold_end_ns']-s['hold_start_ns']
            need(hold>=22_000_000,'short hold')
        if key[0]!=3:
            need(hold==0,'fault in excluded rounds')
            continue
        records.append(dict(identity, planned_ns=at+row['planned_ns'],sent_ns=sent,end_ns=end,
                            lag_ns=row['sent_ns']-row['planned_ns'],bridge_ns=uncertainty,
                            rtt_ns=end-sent,hold_ns=hold,
                            pre_http_ns=times[0]-sent,request_to_handler_ns=ss[0]-times[0],
                            handler_ns=ss[-1]-ss[0],return_to_headers_ns=c['headers_ns']-ss[-1],
                            headers_to_done_ns=times[-1]-c['headers_ns'],done_to_probe_ns=end-times[-1],
                            late_ns=row['received_ns']-row['planned_ns']-15_000_000))
    need(bool(records) and (len(records)<10002 if stopped else len(records)==10002),'prefix length')
    return traces,receipts,records

def cancellation(root, mode, traces, receipts, records, phase):
    observed=grid.read(root/'imap-stop.json')
    ordered([observed['observed_ns'],observed['flag_ns']],'controller flag')
    winners=[i for i,t in enumerate(traces) if t['detector'] and t['detector']['created']]
    stops=[r['series']['stopped'] for r in receipts]
    holds=[r for r in records if r['hold_ns']]
    if mode=='disk':
        same_fields(observed,dict(source='reserve_monitor',injected=True),'disk origin')
        need(not winners and not holds and stops==['disabled']*3,'disk cancellation')
        marker=observed['publication']
        ordered([observed['flag_ns'],marker['before_ns'],marker['after_ns']],'disk marker')
        winner=None
    else:
        same_fields(observed,dict(source='r9_marker',injected=False,publication=None),'R9 origin')
        need(len(winners)==1,'unique publisher')
        winner=winners[0]
        marker=traces[winner]['detector']
        need(stops[winner]==marker['reason']=='direction_busy','publisher stop reason')
        ordered([marker['detected_ns'],marker['before_ns'],marker['after_ns'],traces[winner]['finish_ns']],
                'publisher timeline')
        need(marker['before_ns']<=observed['observed_ns'],'controller before marker')
        if mode=='hold':
            need(len(holds)==1 and holds[0]['id']==161 and winner==2,'wrong held ID or sender')
            h=holds[0]
            need(h['late_ns']>0 and h['planned_ns']+15_000_000 <= marker['detected_ns']
                 and marker['after_ns'] < h['end_ns']-h['bridge_ns']
                 and max(x['id'] for x in records if x['from']==2)==166,'missing early busy stop at 167')
        else:
            need(not holds,'unexpected injected delay')
    same_fields(marker,dict(created=True,error=None),'publication')
    workers=[]
    for slot,t in enumerate(traces):
        detection=t['detector']
        if detection:
            need(detection['error'] is None and detection['reason']==stops[slot],'worker stop cause')
            seen=detection['detected_ns']
        else:
            seen=t['observed_ns']
            need(stops[slot]=='disabled' and seen>=marker['before_ns'],'peer observation')
        issued=[r for r in records if r['from']==slot]
        need(max(r['sent_ns']+r['bridge_ns'] for r in issued)<=seen<=t['finish_ns'],'issuance after stop')
        workers.append(dict(slot=slot,reason=stops[slot],observed_ns=seen,
                       observed_file_ns=t['observed_ns'],drained_ns=t['finish_ns'],
                       count=len(issued),last_sent_ns=max(r['sent_ns'] for r in issued)))
    last=phase.origin+max(r['permit_ns'] for r in phase.rows)
    drained=phase.origin+max(r['done_ns'] for r in phase.rows)
    need(last<=observed['flag_ns'] and drained<=phase.origin+phase.elapsed,'IMap admission or drain')
    return dict(publisher=winner,publication=marker,workers=workers,
                imap=observed,last_permit_ns=last,last_done_ns=drained,
                imap_drain_end_ns=phase.origin+phase.elapsed,
                rpc_after_publication=sum(r['sent_ns']-r['bridge_ns']>marker['after_ns'] for r in records),
                imap_after_publication=sum(phase.origin+r['permit_ns']>marker['after_ns'] for r in phase.rows))

def reserve_check(root,first,last):
    samples=[tuple(map(int,row.split(','))) for row in (root/'reserve.csv').read_text().splitlines()]
    need(len(samples)>=2 and samples[0][0]<=first<last<=samples[-1][0]+2_000_000_000 and
         all(0<b[0]-a[0]<=2_000_000_000 for a,b in zip(samples,samples[1:])), 'reserve gap')
    need(min(b for _,b in samples)>=64*1024*1024,'disk reserve')
    return min(b for _,b in samples)


def verify_manifest(root,manifest):
    actual={p.relative_to(root).as_posix():digest(p.read_bytes()) for p in root.rglob('*') if p.is_file()}
    rows=manifest.read_text().splitlines()
    need(len(rows)==len(actual) and all(line[64:68]=='  ./' for line in rows)
         and {line[68:]:line[:64] for line in rows}==actual,'primary manifest mismatch')


def check_progress(states,completed):
    need(len(states)==2 and all(len(snapshot)==3 and len(set(snapshot))==1 and
         all(c==a for c,a in snapshot) for snapshot in states)
         and states[1][0][0]-states[0][0][0]==completed,'write progress')


def analyze(root,mode):
    root=Path(root)
    registry=grid.read(root/'grid.json')
    r9=grid.read_grid(root,partial=True)
    stopped=not r9['complete']
    need(stopped==(mode in ('hold','disk')),'unexpected stage result')
    label='write-on' if mode=='write' else 'control'
    need(grid.read(root/'index-2.json')['label']==label,'wrong run')
    trace,rcpt,records=pair(root,registry,stopped)
    ev=Evidence(root)
    write=mode=='write'
    rate=load._write_saturation(ev,registry)*0.5 if write else 300
    phase=load._observations(ev,label,load._profile(registry,128),'write' if write else 'read',
                             1024,rate,interrupted=stopped)
    need(phase.origin+2_000_000_000==rcpt[0]['start_ns'],'origin mismatch')
    states=[]
    for edge in ['before','after']+([] if write else ['after-readback']):
        snap=ev.read(label+'/'+edge+'.json')
        load._placement_receipt(ev,label,edge,load._profile(registry,128))
        states.append([(r['commit'],r['applied']) for r in snap['status']])
        for r in snap['status']:
            need(r['dashboard']['commit_index']==r['commit'] and r['dashboard']['applied_index']==r['applied']
                 and type(r['applied']) is int and r['applied']<=r['commit'],'dashboard')
    if not write:
        before=ev.read('control/state-before.json')
        after=ev.read('control/state-after.json')
        ordered([before['started_ns'],before['finish_ns'],phase.origin,phase.origin+phase.elapsed,
                 after['started_ns'],after['finish_ns']],'state timeline')
        plan=ev.read('control/plan.json')
        need(before['keys']==after['keys'] and len(before['keys'])==271,'state mismatch')
        for p,row in enumerate(before['keys']):
            same_fields(row,dict(partition=p,owner=registry['owners'][p]['primary'],
                              key=digest(plan['keys'][p][0].encode()),has_expiry=False,
                              value=phase.rows[0]['observed_value_sha256']),'readback identity')
        need(all(c==a==states[0][0][0] for snap in states for c,a in snap),'unexpected state progress')
    else:
        check_progress(states,len(phase.rows))
    stop=None
    if stopped:
        stop=cancellation(root,mode,trace,rcpt,records,phase)
        need(phase.stopped is not None and not r9['windows'],'stop not recorded')
    else:
        need(len(r9['windows'])==1 and not (root/'stop').exists() and not (root/'imap-stop.json').exists()
             and not any(r['hold_ns'] for r in records),'unclean control')
        report=load._window(phase.rows,rate,load._r9_span(r9['windows'],label,phase.origin)[0])
        load._accounting(ev,label,phase.rows,report)
        need(not report['problems'],'background rejected')
    components=['lag_ns','rtt_ns','pre_http_ns','request_to_handler_ns','handler_ns',
                'return_to_headers_ns','headers_to_done_ns','done_to_probe_ns']
    first=min(s['at_ns'] for p in root.glob('*/before.json') for s in grid.read(p)['status'])
    last=max(s['at_ns'] for p in root.glob('*/after*.json') for s in grid.read(p)['status'])
    reserve=reserve_check(root,first,last)
    late=[r for r in records if r['late_ns']>0]
    need(stopped or not late,'late predecessor in full window')
    return dict(mode=mode,local_control_accepted=True,canonical_write_complete=write and not stopped,registration=r9['registration_sha256'],r9_count=len(records),
                all_traces=len(records)+18,imap_count=len(phase.rows),ops_per_sec=rate,
                matched_keys=271 if not write else None,states=states,free_min=reserve,
                stop=stop,late=late,peak=max(records,key=lambda r:r['rtt_ns']),
                observed_p99_ns={k:rank([r[k] for r in records])[1] for k in components},
                full_r9_p99_ns=None if stopped else r9['windows'][label]['p99_ns'],
                readback_sha256=ev.files,release_eligible=False)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root',type=Path)
    parser.add_argument('mode',choices=('hold','disk','baseline','write'))
    args=parser.parse_args()
    manifest=args.root.parent.parent/f"attempt-{args.root.name}.sha256"
    verify_manifest(args.root,manifest)
    result=analyze(args.root,args.mode)
    verify_manifest(args.root,manifest)
    print(json.dumps(result,indent=2,allow_nan=False))
