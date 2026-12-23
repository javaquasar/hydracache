"""Summarize admitted, like-for-like arms without pooling percentiles or reusing A/A measurements."""
import csv
import json
from pathlib import Path
import sys


def require(ok, message):
    if not ok:
        raise ValueError(message)


def table(out, file, rows):
    if not rows:
        return
    with (out/file).open('x',encoding='utf8',newline='') as stream:
        writer=csv.DictWriter(stream,fieldnames=rows[0].keys(),lineterminator='\n')
        writer.writeheader()
        writer.writerows(rows)


def summarize(out):
    def read(name):
        with (out/(name+'.csv')).open(encoding='utf8') as stream:
            return list(csv.DictReader(stream))

    decision=json.loads((out/'decision.json').read_bytes())
    arms=read('arms')
    positions=read('positions')
    gates=[]
    for r in positions:
        if r['phase']!='aa':
            continue
        tests=[m for m in read('aa') if m['name']==r['name']]
        require(len(tests)==6 and len({m['metric'] for m in tests})==6,'six distinct ranks required')
        worst=max(tests,key=lambda x:abs(float(x['relative_pct'])))
        failed=[m['metric'] for m in tests if m['accepted']!='True']
        require((len(failed)==0)==(r['status']=='passed'),'inconsistent decision')
        gates.append(dict(name=r['name'],mode=r['mode'],policy=r['policy'],round=r['round'],
                           passed=6-len(failed),status=r['status'],max_abs_pct=abs(float(worst['relative_pct'])),
                           metric=worst['metric'],delta_pct=worst['relative_pct'],failed=' '.join(failed)))
    table(out,'pairs.csv',gates)
    costs=[]
    advantages=[]
    for effect in decision['effects']:
        mode=effect['mode']
        require(all(decision['aa'][policy+'-'+mode]==dict(passed=4,failed=False) for policy in 'BE'),
                'comparison without policy admission')
        for arm in 'AB':
            pairs={}
            for policy in 'BE':
                row,=[r for r in arms if r['name']==effect['attempts'][policy] and r['arm']==arm]
                require(row['phase']=='policy_comparison' and row['policy']==policy and
                        row['order']==effect['order'] and row['mode']==mode,'mixed policy pair')
                pairs[policy]=row
            b,e=pairs['B'],pairs['E']
            require(all(b[k]==e[k] for k in ('n','n_f0','n_f1','n_leader','hz')),'different denominators')
            common=dict(mode=mode,order=effect['order'],process_order=''.join(effect['process_order']),
                        round=effect['replicate'],arm=arm,n_each=int(b['n']))
            for metric,delta in effect['p99'][arm].items():
                name=metric.replace('/','_')+'_ns'
                base,alt=int(b[name]),int(e[name])
                require(delta==dict(baseline_ns=base,candidate_ns=alt,delta_ns=alt-base),'effect mismatch')
            for quantity in ('cpu_ns_per_get','generator_cpu_ns_per_get','member_slot_0_cpu_ns_per_get',
                             'member_slot_1_cpu_ns_per_get','member_slot_2_cpu_ns_per_get','completed_per_s',
                             'peak_active','completed_in_drain','max_drain_ns')+(
                             ('sdk_ge_25_ms','sdk_ge_40_ms','sdk_p9999_ns') if mode=='c1' else ()):
                base,alt=float(b[quantity]),float(e[quantity])
                costs.append(dict(**common,quantity=quantity,b=base,e=alt,e_minus_b=alt-base,
                                  relative_pct=(100*(alt-base)/base if base else None)))
            advantages.append(dict(**common,
                b_schedule_ns=int(b['all_reply_from_schedule_ns']),e_schedule_ns=int(e['all_reply_from_schedule_ns']),
                b_sdk_ns=int(b['all_reply_from_sdk_ns']),e_sdk_ns=int(e['all_reply_from_sdk_ns']),
                b_cpu_us=float(b['cpu_ns_per_get'])/1000,e_cpu_us=float(e['cpu_ns_per_get'])/1000,
                b_get_s=b['completed_per_s'],e_get_s=e['completed_per_s']))
    table(out,'paired-costs.csv',costs)
    table(out,'comparison.csv',advantages)
    counts=[]
    for phase in ('calibration','aa','policy_comparison'):
        for mode in ('linux','c1'):
            for policy in 'BE':
                selected=[a for a in arms if a['phase']==phase and a['mode']==mode and a['policy']==policy]
                if not selected:
                    continue
                count=sum(int(a['n']) for a in selected)
                ticks=sum(int(a['combined_ticks']) for a in selected)
                hz,={int(a['hz']) for a in selected}
                pause=phase!='calibration' and mode=='c1'
                require(not pause or all(a['sdk_n']==a['n'] for a in selected),'pause counts do not cover every ID')
                counts.append(dict(phase=phase,mode=mode,policy=policy,arms=len(selected),measured=count,
                     aggregate_cpu_us_per_get=ticks*1e6/hz/count,
                     min_p99_schedule_ns=min(int(a['all_reply_from_schedule_ns']) for a in selected),
                     max_p99_schedule_ns=max(int(a['all_reply_from_schedule_ns']) for a in selected),
                     min_p99_sdk_ns=min(int(a['all_reply_from_sdk_ns']) for a in selected),
                     max_p99_sdk_ns=max(int(a['all_reply_from_sdk_ns']) for a in selected),
                     min_get_s=min(float(a['completed_per_s']) for a in selected),
                     max_get_s=max(float(a['completed_per_s']) for a in selected),
                     ge25_ms=sum(int(a['sdk_ge_25_ms']) for a in selected) if pause else None,
                     ge40_ms=sum(int(a['sdk_ge_40_ms']) for a in selected) if pause else None,
                     min_p9999_ns=min(int(a['sdk_p9999_ns']) for a in selected) if pause else None,
                     max_p9999_ns=max(int(a['sdk_p9999_ns']) for a in selected) if pause else None))
    table(out,'by-phase.csv',counts)
    print('pairs',len(gates),'paired arms',len(advantages),'groups',len(counts))


if __name__=='__main__':
    summarize(Path(sys.argv[1]))
