"""Replay §191 C1 controls and the local scheduler observation independently."""
import bisect
import json
import math
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'local190'))
from replay import (grid, load, need, Evidence, same_fields, ordered, digest, rank,
                    reserve_check, verify_manifest)

ORDER = "ABCDDCBA"
NSEC = 1_000_000_000
ALL = list(range(8))


def p99(rows):
    return rank(rows)[1]


def inspect(root, variant, *, historical=False):
    leader = 0 if variant == 'D' else 2
    reg = grid.read(root/'grid.json')
    registration, _ = grid.grid_identity(root, diagnostic_leader=leader)
    need((root/'exit').read_text().strip() == '0' and (root/'placed').exists()
         and not (root/'stop').exists() and not list((root/'commands').iterdir())
         and not list((root/'results').glob('[0-9]*')), 'unexpected failure or probe')
    ev = Evidence(root)
    label = 'c1-off'
    profile = load._profile(reg, 128)
    phase = load._observations(ev, label, profile, 'read', 1)
    plan = ev.read('c1-off/plan.json')
    need(len(plan['slots']) == 100000 and plan['seed'] == 75007, 'plan')
    before, after = (ev.read(f'c1-off/state-{which}.json') for which in ['before','after'])
    need(before['keys'] == after['keys'] and len(before['keys']) == 271, 'readback differs')
    for p, row in enumerate(before['keys']):
        same_fields(row, dict(partition=p, owner=profile['placement']['primary'][p],
                     key=digest(plan['keys'][p][0].encode()), has_expiry=False,
                     value=phase.rows[0]['observed_value_sha256']), 'state identity')
    edges = ['before','after','after-readback']
    times = [load._placement_receipt(ev, label, edge, profile) for edge in edges]
    ordered([before['started_ns'], before['finish_ns'], *times[0], phase.origin,
             phase.origin + phase.elapsed, *times[1], after['started_ns'], after['finish_ns'],
             *times[2]], 'timeline')
    snaps = [ev.read('c1-off/'+key+'.json') for key in edges] + [ev.read('final.json')]
    index = snaps[0]['status'][0]['commit']
    need(type(index) is int and all(len(s['status']) == 3 and s['placement'] == profile['placement']
         and s['journals'] == snaps[0]['journals'] for s in snaps), 'snapshot change')
    for snap in snaps:
        for r in snap['status']:
            need(r['dashboard']['commit_index'] == r['dashboard']['applied_index']
                 == r['commit'] == r['applied'] == index and r['leader'] == reg['members'][leader]['node_id']
                 and r['term'] == 1 and r['epoch'] == reg['epoch'] and r['quorum'] is True, 'authority')
    reserve_check(root, before['started_ns'], times[-1][-1])
    report = load._window(phase.rows, None, closed=True)
    full = report['full']
    need(not report['problems'] and phase.peak == 1, 'closed C1')
    need(math.isclose(ev.read('rate.json')['actual_ops_per_sec'], full['actual_ops_per_sec'],
                      rel_tol=1e-14), 'completion rate')
    plan['placement']['leader'].pop('node_id')
    invariant = digest(json.dumps(plan, sort_keys=True, separators=(',', ':')).encode())
    rows = [(r['id'], r['owner_slot'], r['done_ns'], r['primary']['reply_ns']-r['scheduled_ns'],
             r['primary']['reply_ns']-r['primary']['start_ns'], r['primary']['start_ns'],
             r['primary']['reply_ns']) for r in phase.rows if 2*NSEC <= r['done_ns'] < 32*NSEC]
    need(len(rows) == full['completed'] and p99([r[3] for r in rows]) == full['p99_ns'], 'rank')
    need(all(a[0]+1 == b[0] and a[2] <= b[5] for a,b in zip(rows, rows[1:])), 'C1 overlap')
    meta = grid.read(root/'placement.json')
    need(meta['variant'] == variant and meta['leader'] == leader and
         meta['pids'] == [r['pid'] for r in reg['members']] + [int((root/'controller.pid').read_text())],
         'observer binding')
    obs = scheduler(meta, grid.read(root/'threads.json'), phase.origin, rows, historical=historical)
    return dict(name=root.name, variant=variant, leader=leader, registration=registration,
                plan_without_leader=invariant, commit=index, issued=len(phase.rows),
                completed=len(rows), drain=report['drain'], rate=full['actual_ops_per_sec'],
                all=describe(rows), slots=slots(rows), scheduler=obs), rows


def describe(rows):
    return dict(n=len(rows), p50=rank50([r[3] for r in rows]),
                p99=p99([r[3] for r in rows]), sdk99=p99([r[4] for r in rows]))


def rank50(values):
    return sorted(values)[(len(values)-1)//2]


def slots(rows):
    return [describe([r for r in rows if r[1] == s]) for s in range(3)]


def compare(first, second):
    a, b = first[1], second[1]
    lo = max(a[0][0], b[0][0])
    hi = min(a[-1][0], b[-1][0])
    left, right = ([r for r in arr if lo <= r[0] <= hi] for arr in (a, b))
    need(hi > lo and [(r[0],r[1]) for r in left] == [(r[0],r[1]) for r in right], 'IDs')
    def ratios(x, y):
        return {k:100*(y[k]/x[k]-1) for k in ('p50','p99','sdk99')}
    shifts = [ratios(x,y) for x,y in zip(slots(left),slots(right))]
    return dict(pair=first[0]['variant']+second[0]['variant'], arms=[first[0]['name'],second[0]['name']],
                rate_pct=100*(second[0]['rate']/first[0]['rate']-1),
                whole_pct=ratios(first[0]['all'],second[0]['all']),
                matched_range=[lo,hi], matched_pct=ratios(describe(left),describe(right)),
                slot_pct=shifts, relative_to_1=[{k:100*((100+s[k])/(100+shifts[1][k])-1)
                for k in s} for s in shifts])

def scheduler(meta, samples, origin, rows, *, historical=False):
    pin = meta['variant'] in ('C','D')
    periodic = meta['variant'] != 'A'
    need(meta['pin'] == pin and meta['observer_cpu'] == [7] and meta['tick_ns']==100000000,
         'wrong placement profile')
    def tasks(snapshot, placed):
        seen = set()
        out = {}
        for slot, tid, comm, cpu, mask, runtime, wait, turns, vol, invol in snapshot['tasks']:
            need(tid not in out and slot in range(4) and cpu in ALL, 'task identity')
            grid_task = slot < 3 and comm == 'hydracache-grid'
            if grid_task:
                seen.add(slot)
            expected = [slot + 2] if placed and pin and grid_task else ALL
            need(mask == expected, 'affinity differs')
            group = str(slot) if grid_task else ('client' if slot == 3 else 'other')
            out[tid] = (group, runtime, wait, turns, vol, invol, cpu)
        need(seen == {0,1,2} and any(r[0]=='client' for r in out.values()), 'grid or client missing')
        return out
    tasks(meta['start'], False)
    start = tasks(meta['before'], True)
    need(meta['start']['end'] <= meta['before']['begin'] <= meta['before']['end'] < origin, 'placement time')
    info = dict(inventory=[sum(r[0]==str(i) for r in start.values()) for i in range(3)],
                observed=len(samples), schedstats=meta['schedstats'], pin=pin)
    if not periodic:
        need(len(samples)<=1, 'unexpected A sampling')
        return info
    lower, upper = origin + 2*NSEC, origin + 32*NSEC
    # Retain the failed first series only as an explicitly labelled description.
    info['unobserved_tail_ns'] = max(0, upper - samples[-1]['end'])
    need(samples[0]['begin'] < lower and (historical or samples[-1]['end'] >= upper), 'coverage')
    limit = p99([r[3] for r in rows])
    slow = sorted(origin + r[6] for r in rows if r[3] >= limit)
    starts = sorted(origin + r[5] for r in rows if r[3] >= limit)
    previous = None
    periods = []
    stable = {t for t,v in start.items() if v[0] in ('0','1','2')}
    max_gap = 0
    for sample in samples:
        cur = tasks(sample, True)
        stamp = sample['end']
        stable.intersection_update(cur)
        if previous is not None:
            need(last <= sample['begin'] <= stamp and stamp > last, 'unordered samples')
            max_gap = max(max_gap, stamp - last)
            if last >= lower and stamp <= upper:
                delta = {k:[0]*6 for k in ('0','1','2','client','other')}
                for t in cur.keys() & previous.keys():
                    x, y = previous[t],cur[t]
                    need(x[0]==y[0] and all(a<=b for a,b in zip(x[1:6],y[1:6])), 'counter regression')
                    v = delta[x[0]]
                    for j in range(5):
                        v[j] += y[j+1]-x[j+1]
                    v[5] += int(y[6]!=x[6])
                count = bisect.bisect_right(slow, stamp)-bisect.bisect_right(slow, last)
                overlap = bisect.bisect_left(starts, stamp)-bisect.bisect_right(slow, last)
                periods.append([last-origin,stamp-origin,count,delta,overlap])
        previous, last = cur, stamp
    need({start[t][0] for t in stable}=={'0','1','2'} and max_gap <= 250000000, 'sampling gap')
    need(periods and sum(p[2] for p in periods)>0, 'no tail data')
    def group(periods):
        total = sum(p[1]-p[0] for p in periods)
        need(total>0, 'empty group')
        result = dict(bins=len(periods), slow=sum(p[2] for p in periods), ns=total)
        for key in periods[0][3]:
            vals = [sum(p[3][key][j] for p in periods) for j in range(6)]
            result[key] = dict(zip(['runtime_ns','wait_ns','turns','vol','invol','cpu_changes'], vals))
            result[key]['invol_per_s'] = vals[4]*NSEC/total
        return result
    info.update(max_gap=max_gap, all=group(periods), slow=group([p for p in periods if p[2]]),
                rest=group([p for p in periods if not p[2]]), periods=periods,
                overlap=group([p for p in periods if p[4]]),
                no_overlap=group([p for p in periods if not p[4]]),
                wait_available=meta['schedstats']=='1' and any(sum(v[1] for v in p[3].values())>0 for p in periods))
    return info


def net(root):
    import re
    before, after = [(root / ('net-'+side+'.txt')).read_text() for side in ('start','end')]
    for text in [before,after]:
        need('netem 30:' in text and re.search(r'delay (99|100)us',text)
             and re.findall(r'dropped (\d+)',text) == ['0','0'], 'netem delay or packet loss')
    need(int(re.findall(r'Sent (\d+) bytes', after)[1])>0, 'netem traffic')


def verify(section, names, *, historical=False, supplement=False):
    registered = grid.read(section/('registered.json' if historical else 'registered-v2.json'))
    if supplement:
        extra = grid.read(section/'registered-supplement.json')
        need(not historical and registered['files']==extra['files'] and extra['failed']=='15'
             and extra['names']==registered['names'][:6]+['17','18']
             and extra['supplement']==['17','18'], 'separate control registration')
        failed = section/'unpacked/15'
        verify_manifest(failed,section/'attempt-15.sha256')
        q = grid.read(failed/'c1-off/phase.json')['measurement']['ledger']
        need((failed/'exit').read_text().strip()=='1' and q['first_failure_id'] is None
             and q['peak_active']==1 and q['elapsed_ns']>=32*NSEC and
             q['attempts'][-1]['done_ns']==32*NSEC-13020, 'wrong failure boundary')
        registered = extra
    required = [f'{n:02}' for n in range(1,9)] if historical else registered['names']
    need(names==required and registered['order']==ORDER, 'registration order')
    for k, sha in registered['files'].items():
        source = section/'coordinator/observer-01.py' if historical and k.endswith('/observe.py') else Path(k)
        need(digest(source.read_bytes())==sha, 'registration files')
    need(set(registered['files']) >= {(section/'design.md').as_posix(), *(
        f.as_posix() for f in (section/'bin').iterdir())}, 'registration inventory')
    binaries={p.name:digest(p.read_bytes()) for p in (section/'bin').iterdir()}
    need(len(binaries)==2 and 'hydracache-server' in binaries, 'binaries')
    need(len(names)==len(ORDER) and len(set(names))==len(names), 'incomplete order')
    result=[]
    prev_end=0
    for n, variant in zip(names,ORDER):
        root=section/'unpacked'/n
        manifest=section/f'attempt-{n}.sha256'
        verify_manifest(root, manifest)
        begin,end=map(int,(root/'wall.txt').read_text().splitlines())
        need(prev_end < begin < end, 'campaign overlap')
        prev_end=end
        need((root/'build.txt').read_bytes()==(section/'unpacked'/names[0]/'build.txt').read_bytes()
             and (root/'machine.txt').read_bytes()==(section/'unpacked'/names[0]/'machine.txt').read_bytes(),
             'different binary or boot')
        net(root)
        lines=(root/'build.txt').read_text().splitlines()
        need(len(lines)==2 and {Path(l[66:]).name:l[:64] for l in lines}==binaries, 'build')
        arm, rows=inspect(root,variant,historical=historical)
        verify_manifest(root,manifest)
        result.append((arm,rows))
    arms=[r[0] for r in result]
    need(len({a['plan_without_leader'] for a in arms})==1 and
         len({a['registration'] for a in arms})==8, 'registration or plan')
    contrasts=[compare(result[i],result[j]) for i,j in [(0,1),(7,6),(1,2),(6,5),(2,3),(5,4)]]
    return dict(arms=arms, contrasts=contrasts, release_eligible=False, historical=historical,
                placement_coverage=not historical, supplement=supplement, full_series_accepted=False)


if __name__ == '__main__':
    historical = sys.argv[2] == '--historical'
    supplement = sys.argv[2] == '--supplement'
    print(json.dumps(verify(Path(sys.argv[1]),sys.argv[3 if historical or supplement else 2:] ,
                            historical=historical, supplement=supplement), indent=2, allow_nan=False))
