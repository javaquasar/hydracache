"""Replay §190 C1 without changing its scored windows or source files."""
import argparse
from bisect import bisect_right
from collections import Counter
import hashlib
import json
from pathlib import Path

SECOND = 1_000_000_000
WARM = 2 * SECOND
END = 32 * SECOND


def read(path):
    return json.loads(path.read_bytes())


def identity(root, manifest):
    expected = {}
    for line in manifest.read_text().splitlines():
        digest, rel = line.split('  ./', 1)
        if rel in expected or '..' in Path(rel).parts or Path(rel).is_absolute():
            raise ValueError(f'unsafe manifest entry {rel}')
        expected[rel] = digest
    actual = {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
              for p in root.rglob('*') if p.is_file()}
    if expected != actual:
        raise ValueError('primary manifest mismatch')
    return len(actual)


def percentile(values, numerator=99, denominator=100):
    ordered = sorted(values)
    rank = (len(ordered) * numerator + denominator - 1) // denominator
    return ordered[rank - 1] if rank else None


def weighted_p99(source, population, field):
    """Use source conditional distributions and the population's exact slot weights."""
    counts = [sum(row['slot'] == slot for row in population) for slot in range(3)]
    groups = [sorted(row[field] for row in source if row['slot'] == slot) for slot in range(3)]
    total = len(population)
    product = len(groups[0]) * len(groups[1]) * len(groups[2])
    if not product or not total:
        raise ValueError('missing slot')
    factors = [count * (product // len(group)) for count, group in zip(counts, groups)]
    domain = sorted(set(v for group in groups for v in group))
    low, high = 0, len(domain) - 1
    while low < high:
        mid = (low + high) // 2
        if 100 * sum(bisect_right(g, domain[mid]) * f for g, f in zip(groups, factors)) >= 99 * total * product:
            high = mid
        else:
            low = mid + 1
    return domain[low]


def metrics(rows, duration, cut):
    if not rows:
        raise ValueError('empty group')
    out = {'completed': len(rows), 'tail': sum(row['total'] >= cut for row in rows)}
    if duration:
        out['ops_per_s'] = len(rows) / duration
    for field in ('total', 'sdk', 'pre_sdk', 'post_reply', 'cycle'):
        out[field] = {'p50_ns': percentile([r[field] for r in rows], 1, 2),
                      'p99_ns': percentile([r[field] for r in rows])}
    return out


def load_arm(root, name, grid, shared_plan):
    arm = root / name / 'c1-off'
    plan = (arm / 'plan.json').read_bytes()
    if plan != shared_plan:
        raise ValueError('plans differ')
    plan_hash = hashlib.sha256(plan).hexdigest()
    phase = read(arm / 'phase.json')
    if phase['in_flight_limit'] != 1 or phase['plan_sha256'] != plan_hash:
        raise ValueError('phase identity')
    leader = grid['leader_slot']
    place = json.loads(plan)['placement']
    slots = json.loads(plan)['slots']
    for edge in ('before', 'after', 'after-readback'):
        receipt = read(arm / (edge + '.json'))
        if (receipt['placement'] != place or
            any(r['term'] != grid['term'] or r['leader'] != place['leader']['node_id'] or
                not r['quorum'] for r in receipt['status'])):
            raise ValueError('unstable term, role or placement')
    if place['members'][leader]['node_id'] != place['leader']['node_id']:
        raise ValueError('leader identity')
    result = []
    preceding_done = 0
    same_slot = same_role = 0
    last_slot = last_role = None
    for i, row in enumerate(phase['measurement']['ledger']['attempts']):
        primary = row['primary']
        planned = slots[i]
        slot = row['owner_slot']
        if (row['id'] != i or planned['id'] != i or slot != planned['owner'] or
            slot != row['endpoint_slot'] or slot != planned['endpoint'] or
            slot != grid['owners'][planned['partitions'][0]]['primary'] or
            planned['operation'] != 'get' or row['issue'] is not None or
            primary['issue'] is not None or row['restore'] is not None):
            raise ValueError('GET identity')
        sched, start, reply, done = (row['scheduled_ns'], primary['start_ns'],
                                      primary['reply_ns'], row['done_ns'])
        if sched != preceding_done or not sched <= start <= reply <= done:
            raise ValueError('closed SDK order')
        role = 'leader' if slot == leader else 'follower'
        same_slot = same_slot + 1 if last_slot == slot else 1
        same_role = same_role + 1 if last_role == role else 1
        last_slot, last_role, preceding_done = slot, role, done
        result.append(dict(id=i, slot=slot, role=role, total=reply-sched, sdk=reply-start,
                           pre_sdk=start-sched, post_reply=done-reply, cycle=done-sched,
                           start=start, reply=reply, done=done,
                           same_slot=min(same_slot, 4), same_role=min(same_role, 4)))
    return result


def breakdown(rows, cut):
    parts = []
    for i in range(5):
        lo, hi = WARM + 6*i*SECOND, WARM + 6*(i+1)*SECOND
        sample = [r for r in rows if lo <= r['done'] < hi]
        summary = metrics(sample, 6, cut)
        summary['sdk_busy_ns'] = sum(max(0, min(hi,r['reply']) - max(lo,r['start'])) for r in rows)
        summary['by_slot'] = {str(s):metrics([r for r in sample if r['slot']==s], 6, cut) for s in range(3)}
        parts.append(summary)
    return parts


def compare(a, b):
    common = set(r['id'] for r in a) & set(r['id'] for r in b)
    aa, bb = ([r for r in rows if r['id'] in common] for rows in (a,b))
    if [r['slot'] for r in aa] != [r['slot'] for r in bb]:
        raise ValueError('paired owner mismatch')
    paired = {}
    for field in ('total','sdk','pre_sdk','cycle'):
        paired[field] = {
            'a_p99_ns': percentile([r[field] for r in aa]),
            'b_p99_ns': percentile([r[field] for r in bb]),
            'b_minus_a_p50_ns': percentile([y[field]-x[field] for x,y in zip(aa,bb)], 1,2),
        }
    return dict(first=min(common), last=max(common), n=len(common), paired=paired,
                mixture_a_at_b_weights_ns=weighted_p99(a,b,'total'),
                mixture_b_at_a_weights_ns=weighted_p99(b,a,'total'))


def analyze(root, manifest):
    n = identity(root, manifest)
    grid = read(root / 'grid.json')
    names = [f'pair-{i}-{arm}' for i in range(1,5) for arm in 'ab']
    plan = (root / names[0] / 'c1-off/plan.json').read_bytes()
    all_arms = {name: load_arm(root,name,grid,plan) for name in names}
    scored = {name:[r for r in rows if WARM <= r['done'] < END] for name,rows in all_arms.items()}
    out = {}
    first = max(rows[0]['id'] for rows in scored.values())
    last = min(rows[-1]['id'] for rows in scored.values())
    shortest = min(len(rows) for rows in all_arms.values())
    for name in names:
        rows = scored[name]
        cut = percentile([r['total'] for r in rows])
        out[name] = dict(whole=metrics(rows,30,cut), fifths=breakdown(all_arms[name],cut),
                         by_slot={str(s):metrics([r for r in rows if r['slot']==s],30,cut) for s in range(3)},
                         by_role={role:metrics([r for r in rows if r['role']==role],30,cut)
                                  for role in ('leader','follower')},
                         tail_sdk_majority=sum(r['total']>=cut and 2*r['sdk']>r['total'] for r in rows),
                         common_scored_ids=metrics([r for r in rows if first<=r['id']<=last],None,cut),
                         raw_common_prefix=metrics(all_arms[name][:shortest],None,cut),
                         runs={f'{key}/{role}/{length}':metrics(sample,None,cut)
                               for key in ('same_slot','same_role') for role in ('leader','follower')
                               for length in range(1,5)
                               if (sample := [r for r in rows if r[key]==length and r['role']==role])})
    if identity(root, manifest) != n:
        raise ValueError('archive changed')
    return dict(primary_files=n, leader_slot=grid['leader_slot'], common_scored=[first,last],
                raw_prefix_length=shortest, arms=out, pairs={str(i):compare(scored[f'pair-{i}-a'],scored[f'pair-{i}-b']) for i in range(1,5)})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root',type=Path)
    parser.add_argument('manifest',type=Path)
    args = parser.parse_args()
    print(json.dumps(analyze(args.root,args.manifest),indent=2,allow_nan=False))

