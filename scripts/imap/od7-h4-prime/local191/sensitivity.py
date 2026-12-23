"""Descriptive timing sensitivity. Keep every observation in the official diagnostic ranks."""
from pathlib import Path
import sys
import json
from role import p99, grid, verify_manifest, NSEC


def describe(section):
    report=[]
    for arm in grid.read(section/'results.json')['arms']:
        sc = arm['scheduler']
        if not sc['observed']:
            continue
        name=arm['name']
        root=section/'unpacked'/name
        verify_manifest(root,section/f'attempt-{name}.sha256')
        phase=grid.read(root/'c1-off/phase.json')['measurement']
        zero=phase['clock']['start_mono_ns']
        obs=grid.read(root/'threads.json')
        worst=max([s for s in obs if zero+2*NSEC<s['begin']<s['end']<zero+32*NSEC],
                  key=lambda s:s['end']-s['begin'])
        start,end=worst['begin']-zero,worst['end']-zero
        rows=[(r['primary']['reply_ns']-r['scheduled_ns'], r['id'], r['owner_slot'],
               r['primary']['start_ns'],r['primary']['reply_ns'])
              for r in phase['ledger']['attempts'] if 2*NSEC<=r['done_ns']<32*NSEC]
        outside=[r[0] for r in rows if r[4]<=start or r[3]>=end]
        inside=[r for r in rows if r[4]>start and r[3]<end]
        report.append(dict(name=name, longest_poll_ns=end-start, poll_start=start, poll_end=end,
                           peak=max(rows), top_during=max(inside,default=None), overlap=len(inside),
                           overlapping_tail=sum(r[0]>=arm['all']['p99'] for r in inside),
                           p99_all=p99([r[0] for r in rows]), p99_outside=p99(outside),
                           raw_grid_wait_ns=sum(sc['all'][s]['wait_ns'] for s in '012'),
                           grid_invol=sum(sc['all'][s]['invol'] for s in '012'),
                           cpu_changes=sum(sc['all'][s]['cpu_changes'] for s in '012')))
    return report


if __name__ == '__main__':
    print(json.dumps(describe(Path(sys.argv[1])),indent=2))
