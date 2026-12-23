"""Join local OD-7 observations. Never issues budget or release receipts."""
import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

from read_grid import read_grid
from read_load import read_load

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'local188'))
from i5_cells import saturation_report, FRACTIONS
from i5_native import phase_report
from i5_common import Evidence, need, same_fields, SEED, LOADS, SIZES, MIN_SAMPLES, RESERVE


def digest(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def inventory(roots):
    return {f'{kind}/{p.relative_to(root).as_posix()}': digest(p)
            for kind, root in roots.items() for p in sorted(root.rglob('*')) if p.is_file()}


def sealed(roots, frozen):
    actual = inventory(roots)
    changed = [key for key in actual.keys() | frozen.keys() if actual.get(key) != frozen.get(key)]
    need(not changed, f'incomplete or substituted input {sorted(changed)[:2]}')


def native(root, registration, placement, sizes=SIZES):
    evidence = Evidence(root)
    ladders, cells = {}, {}
    previous = max(row['at_ns'] for row in read(root / 'native-before.json')['status'])
    for size in sizes:
        profile = dict(run_id=registration, seed=SEED, payload_bytes=size, placement=placement)
        rate, ladder = saturation_report(evidence, profile, MIN_SAMPLES)
        ladders[str(size)] = ladder
        first = read(root / f'i5-native/{size}-saturation-1/phase.json')['measurement']['clock']
        need(first['start_mono_ns'] >= previous, 'stale or overlapping saturation')
        previous = ladder['absolute_end_ns']
        for load in LOADS:
            key = f'{size}-{load}'
            offered = rate * FRACTIONS[load] if load in FRACTIONS else None
            row = phase_report(evidence, profile, load, MIN_SAMPLES, 1024 if offered else 1, offered)
            need(row['clock_start_ns'] >= previous, 'cell before ladder or previous drain')
            previous = row['clock_start_ns'] + row['drained_elapsed_ns']
            summary = evidence.read(f'i5-native/{key}/summary.json')
            same_fields(summary, dict(sample_count=MIN_SAMPLES, p99_ns=row['p99_ns'],
                                      peak_active=row['peak_active'], r8_linux_absolute=bool(offered),
                                      completed_in_drain=row['completed_in_drain'],
                                      completed_in_release_window=row['completed_in_release_window'],
                                      max_release_lag_ns=row['release_lag_max_ns']), key)
            cells[key] = row
        labels = list(LOADS) + ['saturation-' + str(r['workers']) for r in ladder['rungs']]
        for label in labels:
            path = f'i5-native/{size}-{label}'
            preload = evidence.read(f'{path}/preload.json')
            same_fields(preload, dict(attempted=271, planned=271, confirmed=list(range(271)),
                                      plan_sha256=evidence.files[f'{path}/plan.json'], failure=None,
                                      release_eligible=False), 'preload')
    need(min(row['at_ns'] for row in read(root / 'native-after.json')['status']) >= previous,
         'native end before drain')
    return ladders, cells


def topology(root, grid, windows, flush):
    placement = read(root / 'native-before.json')['placement']
    members = [dict(node_id=m['node_id'], generation=m['generation']) for m in grid['members']]
    names = [m['node_id'] for m in members]
    same_fields(placement, dict(members=members, primary=[p['primary'] for p in grid['owners']],
                leader=dict(epoch=grid['epoch'], term=grid['term'], node_id=names[2])), 'grid placement')
    snapshots = sorted([*root.glob('*-before.json'), *root.glob('*-after.json'),
                        *root.glob('*/before.json'), *root.glob('*/after.json'), *root.glob('final.json')])
    need({'idle-before.json','idle-after.json','native-before.json','native-after.json'} <=
         {p.name for p in snapshots}, 'missing stage snapshot')
    rows = []
    journals = read(root / 'native-before.json')['journals']
    need(len(journals) == 3 and len({j['inode'] for j in journals}) == 3 and
         [j['member'] for j in journals] == names and
         all(j['mount'].split() == [flush['device_id'], 'ext4'] for j in journals), 'journal mount')
    for p in snapshots:
        snap = read(p)
        same_fields(snap, dict(placement=placement, journals=journals), 'placement or journal changed')
        need(len(snap['status']) == 3, 'missing local consensus')
        for index, row in enumerate(snap['status']):
            same_fields(row, dict(term=grid['term'], epoch=grid['epoch'], leader=names[2],
                                  quorum=True, members=sorted(names)), 'quorum')
            same_fields(row['imap'], dict(ready=True, epoch=grid['epoch']), 'IMap readiness')
            need(len(set(row['voters'])) == 3, 'voters')
            if 'dashboard' in row:
                same_fields(row['dashboard'], dict(applied_index=row['applied'],commit_index=row['commit']), 'dashboard')
                need(type(row['applied']) is int and row['commit'] >= row['applied'] >= 0, 'dashboard progress')
            elif row['local'] is not None:
                same_fields(row['local'], dict(**members[index], voter=True, applied_index=row['applied'],
                                               commit_index=row['commit']), 'local authority')
                need(row['commit'] >= row['applied'] > 0, 'progress')
            else:
                need(row['commit'] is None and row['applied'] is None, 'unobserved progress')
        rows.append((min(r['at_ns'] for r in snap['status']), p.relative_to(root).as_posix(),
                     [r['commit'] for r in snap['status']], [r['applied'] for r in snap['status']],
                     snap['status'][0]['voters']))
    rows.sort()
    for a,b in zip(rows, rows[1:]):
        need(a[4] == b[4] and all(x == y or (x is not None and y is not None and x <= y) for x,y in zip(a[2]+a[3], b[2]+b[3])), 'progress regressed')
    indexes = {s[1]:s[2:4] for s in rows}
    stationary = {}
    for label in windows:
        prefix = 'idle-' if label == 'idle' else label + '/'
        before = indexes[prefix+'before.json']
        stationary[label] = None if None in before[0] else before == indexes[prefix+'after.json']
    return placement, dict(observations=len(rows), indexes=indexes, unchanged=stationary)


def resources(root, grid, d1, flush):
    hashes = [line.split()[0] for line in (root/'machine.txt').read_text().splitlines()]
    need(hashes == [d1['machine_sha256'], d1['boot_id_sha256']], 'different machine or boot')
    build = [line.split()[0] for line in (root/'build.txt').read_text().splitlines()]
    need(len(build)==2 and build[1] == grid['build_sha256'], 'daemon binary')
    wall = list(map(int,(root/'wall.txt').read_text().split()))
    need(len(wall)==2 and wall[0] <= grid['not_before_unix_ms']*10**6 + 60*10**9
         and wall[0]<wall[1]<grid['expires_unix_ms']*10**6, 'outside registration')
    journal_dir = Path(flush['dir'])
    need(journal_dir.parts[-5:] == ('run-'+root.name, 'private', 'cluster',
                                    grid['members'][2]['node_id'], 'imap-hc2')
         and wall[1] <= flush['start_unix_ns'], 'not the paired post-run journal')
    reserve = [list(map(int,line.split(','))) for line in (root/'reserve.csv').read_text().splitlines()]
    first = min(row['at_ns'] for row in read(root/'idle-before.json')['status'])
    last = max(read(f)['finish_ns'] for f in (root/'results').glob('[0-9]*.json'))
    for f in root.glob('*/after.json'):
        last = max(last, max(r['at_ns'] for r in read(f)['status']))
    need(min(b for _,b in reserve) >= RESERVE and
         all(0 < b[0]-a[0] < 3*10**9 for a,b in zip(reserve,reserve[1:])) and
         reserve[0][0] <= first and last-reserve[-1][0] <= 2*10**9, 'disk reserve or gap')
    network = (root/'net-start.txt').read_text()
    for port in (18525,26211,24747):
        need(f'{port:04x}0000/ffff0000' in network and f'0000{port:04x}/0000ffff' in network,
             'network selector missing')
    qdisc = (root/'net-end.txt').read_text().split('qdisc netem ')[1]
    need(re.search(r'delay (99|100)us', qdisc) and re.search(r'[1-9]\d* pkt \(dropped 0,',qdisc),
         'network condition missing')
    return dict(binary_sha256=build, reserve_samples=len(reserve), last_observation_minus_last_sample_ns=last-reserve[-1][0], min_free_bytes=min(b for _,b in reserve),
                journal_device=flush['device_id'], fsync_coefficient=0, nominal_rtt_us=200,
                qdisc_description=qdisc.splitlines()[0])

def join(roots, sizes=SIZES):
    from read_d1 import read_d1
    root, d1root, flushroot = roots['process'], roots['d1'], roots['fsync']
    grid = read(root/'grid.json')
    r9 = read_grid(root, partial=True)
    windows = r9['windows']
    need('idle' in windows and not windows['idle']['loaded'], 'idle window absent')
    d1 = read_d1(d1root, flushroot)
    flush = read(flushroot/'fsync.json')
    res = resources(root, grid, d1, flush)
    placement, audit = topology(root, grid, windows, flush)
    ladders, native_cells = native(root, r9['registration_sha256'], placement, sizes)
    load = read_load(root, windows, partial=True, sizes=sizes)
    wall = list(map(int,(root/'wall.txt').read_text().split()))
    competing = []
    for path in roots['other_fsync'].glob('fsync.json'):
        probe = read(path)
        if probe['device_id'] == flush['device_id'] and probe['machine_id_sha256'] == d1['machine_sha256']:
            overlap = min(wall[1], probe['end_unix_ns'])-max(wall[0], probe['start_unix_ns'])
            if overlap > 0:
                competing.append(dict(source=digest(path), overlap_with_process_ns=overlap))
    alignment = {}
    for label, probe in windows.items():
        if probe['loaded']:
            phase = read(root/label/'phase.json')['measurement']
            alignment[label] = probe['start_ns']-phase['clock']['start_mono_ns']-2_000_000_000
    joined = {}
    for key, get in native_cells.items():
        local = d1['cells'][key]
        pair = load['pairs'].get('read-'+key)
        loaded = windows.get('read-'+key+'-on')
        reasons = ['local_only', 'observer_cost_not_admitted']
        if not local['admitted']:
            reasons.append('D1_not_admitted')
        if not load['background_acceptable']:
            reasons.append('background_incomplete_or_rejected')
        if not pair or not loaded:
            reasons.append('missing_paired_read_window')
        if alignment.get('read-'+key+'-on'):
            reasons.append('full_window_offset')
        if competing:
            reasons.append('competing_io')
        if any(value is not True for value in audit['unchanged'].values()):
            reasons.append('state_not_proven')
        joined[key] = dict(get=get, d1=local, fsync_p99_ns=d1['fsync_p99_ns'],
                           idle_p99_ns=windows['idle']['p99_ns'],
                           loaded_p99_ns=loaded['p99_ns'] if loaded else None,
                           probe_comparison=pair['comparison'] if pair else None, withheld=reasons,
                           budget_ns=None, margin_ns=None, verdict=None)
    return dict(schema_version=1, release_eligible=False, registration_sha256=r9['registration_sha256'],
                resources=res, topology=audit, competing_io=competing, r9_minus_background_ns=alignment, ladders=ladders,
                r9=r9, background=load, cells=joined)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('section', type=Path)
    parser.add_argument('manifest', type=Path)
    parser.add_argument('--run', required=True)
    parser.add_argument('--fsync', required=True)
    parser.add_argument('--other-fsync', required=True)
    parser.add_argument('--freeze', action='store_true')
    parser.add_argument('--large-only', action='store_true')
    args = parser.parse_args()
    base = args.section/'d1'
    roots = dict(process=args.section/'unpacked'/args.run, d1=base/'local-d1-01',
                 build=base/'build', fsync=base/args.fsync, other_fsync=base/args.other_fsync)
    need(all(p.is_dir() for p in roots.values()), 'missing source')
    if args.freeze:
        with args.manifest.open('x') as out:
            json.dump(inventory(roots), out, indent=2, sort_keys=True)
        return
    frozen = read(args.manifest)
    sealed(roots, frozen)
    report = join(roots, (4096,) if args.large_only else SIZES)
    sealed(roots, frozen)
    print(json.dumps(report, allow_nan=False, indent=2))


if __name__ == '__main__':
    main()
