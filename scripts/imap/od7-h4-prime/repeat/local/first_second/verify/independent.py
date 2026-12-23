"""Independent, read-only replay of OD7 primary archives, using the standard library."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import re
import tarfile


POSITIONS = {163: ('u01', 'u02', 'u03', 'u04', 'v01', 'v04'),
             164: ('r01', 'r04', 'r06', 'r07'),
             165: ('c01', 'c04', 'c06', 'c07', 'c02', 'c03', 'c05', 'c08')}
WIDE = {'c02', 'c03', 'c05', 'c08'}
RATE = 1745.185762579507
MAP = '710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77'
BASE = '885302834d581280b0369402110bcd20e64b230f'
SECOND = 10**9
PROCESSES = {('generator', None), ('member', 0), ('member', 1), ('member', 2)}


def require(condition, field):
    if not condition:
        raise ValueError(field)


def rank(rows):
    if not rows:
        return None
    rank_number = (99 * len(rows) + 99) // 100
    value, ident, slot = sorted(rows)[rank_number - 1]
    return dict(value_ns=value, id=ident, slot=slot, rank=rank_number, n=len(rows))


def is_success(row):
    rpc = row['primary']
    return (row['issue'] is None and rpc['issue'] is None and row['restore'] is None
            and rpc['start_ns'] is not None and rpc['reply_ns'] is not None
            and row['done_ns'] is not None)


def summarize(rows, releases, expected):
    replies = [(r['primary']['reply_ns'] - r['scheduled_ns'], r['id'], r['owner_slot'])
               for r in rows if is_success(r)]
    lags = [(releases[r['id']]['producer_release_ns'] - r['scheduled_ns'],
             r['id'], r['owner_slot']) for r in rows
            if (r['id'] in releases
                and releases[r['id']]['producer_release_ns'] is not None)]
    return dict(planned=expected, observed=len(rows), successful=len(replies), producer_releases=len(lags),
                reply_p99=rank(replies), producer_lag_p99=rank(lags),
                late_replies_after_1s=sum(r['primary']['reply_ns'] is not None
                                          and r['primary']['reply_ns'] > SECOND for r in rows),
                missing_sdk_replies=sum(r['primary']['reply_ns'] is None for r in rows))


def balance(rows, cutoff):
    result = []
    for slot in range(3):
        calls = [r['primary'] for r in rows if r['owner_slot'] == slot]
        starts = [c for c in calls if c['start_ns'] is not None and c['start_ns'] <= cutoff]
        pending = [c['start_ns'] for c in starts if c['reply_ns'] is None or c['reply_ns'] > cutoff]
        result.append(dict(slot=slot, started=len(starts), replied=len(starts)-len(pending),
                           pending=len(pending), oldest_ns=cutoff-min(pending) if pending else None))
    return dict(slots=result, oldest_ns=max((s['oldest_ns'] for s in result
                                                if s['oldest_ns'] is not None), default=None),
                **{k: sum(row[k] for row in result) for k in ('started', 'replied', 'pending')})


def phase_coverage(rows, releases, endpoint, elapsed, planned):
    half = SECOND // 2
    end_points = list(range(half, endpoint, half)) + [endpoint]
    prior = dict(started=0, replied=0, pending=0,
                 slots=[dict(slot=s, started=0, replied=0, pending=0) for s in range(3)])
    windows = []
    sustained = {}
    previous_growth = set()
    for cut in end_points:
        current = balance(rows, cut)
        deltas = []
        groups = [("all", prior, current)] + [
            (str(a['slot']), a, b) for a, b in zip(prior['slots'], current['slots'])]
        for label, a, b in groups:
            deltas.append(dict(group=label, starts=b['started']-a['started'],
                               replies=b['replied']-a['replied'], pending=b['pending'],
                               age_ns=b.get('oldest_ns')))
        full = cut % half == 0
        growth = {d['group'] for d in deltas if full and d['starts'] > d['replies']}
        for label in sorted(growth & previous_growth):
            sustained.setdefault(label, dict(begin_ns=cut-SECOND, confirmed_at_ns=cut))
        windows.append(dict(end_ns=cut, complete=full, groups=deltas))
        previous_growth = growth
        prior = current
    first = dict()
    for label, low, high in [('scheduled_0_500ms', 0, half), ('scheduled_500ms_1s', half, SECOND)]:
        expected = sum(low <= schedule_ns(i) < high for i in range(planned))
        first[label] = summarize([r for r in rows if low <= r['scheduled_ns'] < high],
                                 releases, expected)
    return dict(observed_half_seconds=windows, sustained_growth=sustained,
                scheduled_halves=first, drain_ns=elapsed-endpoint)

def cpu(phase, tck, good):
    resource = phase['resources']
    snapshots = {}
    for boundary in ('before', 'window_end', 'after'):
        indexed = {(r['process']['role'], r['process']['slot']): r
                   for r in resource.get(boundary, [])}
        if indexed.keys() != PROCESSES or any('Ok' not in r['usage'] for r in indexed.values()):
            return None
        snapshots[boundary] = indexed
    before = snapshots['before']
    metrics = {}
    for label, boundary in (('window', 'window_end'), ('drained', 'after')):
        processes = []
        for role, slot in sorted(PROCESSES):
            a, z = before[(role, slot)], snapshots[boundary][(role, slot)]
            require(a['process'] == z['process'], 'CPU process identity')
            v, w = a['usage']['Ok'], z['usage']['Ok']
            require(v['start_ticks'] == w['start_ticks'], 'CPU process start')
            user, system = (w[k] - v[k] for k in ('user_ticks', 'system_ticks'))
            require(min(user, system) >= 0, 'CPU monotonic ticks')
            processes.append(dict(role=role, slot=slot, user_ticks=user, system_ticks=system,
                                  total_ticks=user+system))
        ticks = sum(r['total_ticks'] for r in processes)
        denominator = good if label == 'drained' else sum(
            is_success(r) and r['primary']['reply_ns'] <= phase['window_end_ns']
            for r in phase['phase']['attempts'])
        metrics[label] = dict(processes=processes, total_ticks=ticks, successful_gets=denominator,
                              ns_per_success=ticks*SECOND/tck/denominator if denominator else None)
    return metrics


def schedule_ns(ident):
    numerator, denominator = (ident / RATE).as_integer_ratio()
    whole, fraction = divmod(numerator * SECOND, denominator)
    return whole + (2 * fraction > denominator or
                    (2 * fraction == denominator and whole % 2 == 1))


def phase_metrics(phase, plan, tck, width):
    primary = phase['phase']
    rows = primary['attempts']
    planned = primary['planned']
    require(sorted(r['id'] for r in rows) == list(range(len(rows))), 'attempt IDs are a prefix')
    require(len(rows) <= planned <= len(plan), 'planned ID cardinality')
    releases = {r['id']: r for r in phase['releases']}
    require(len(releases) == len(phase['releases']), 'duplicate producer IDs')
    for r in rows:
        ident = r['id']
        require(r['scheduled_ns'] == schedule_ns(ident), 'scheduled time from recorded rate')
        # A release rejected at the active limit has no owner attached.
        require(r['owner_slot'] == plan[ident]['owner'] or
                (r['owner_slot'] is None and r['primary']['start_ns'] is None),
                'plan owner slot')
        lane = r.get('connection_lane')
        require(lane is None or 0 <= lane < width, 'connection lane')
        rpc = r['primary']
        if rpc['reply_ns'] is not None:
            require(rpc['start_ns'] is not None and
                    r['scheduled_ns'] <= rpc['start_ns'] <= rpc['reply_ns'],
                    'SDK event order')
        release = releases.get(ident)
        if release is not None:
            require(release['deadline_mono_ns'] - phase['clock']['start_mono_ns'] ==
                    r['scheduled_ns'], 'producer deadline')
    ids_1024 = [r for r in rows if r['id'] < 1024]
    first_second = [r for r in rows if r['scheduled_ns'] < SECOND]
    scheduled_count = sum(schedule_ns(i) < SECOND for i in range(planned))
    all_metrics = summarize(rows, releases, planned)
    saturation = int(primary['peak_active']) >= 1024
    first_releases = [r['producer_release_mono_ns'] for r in releases.values()
                      if r['producer_release_mono_ns'] is not None]
    first_consumer = [r['released_ns'] for r in rows if r['released_ns'] is not None]
    starts = [r['primary']['start_ns'] for r in rows if r['primary']['start_ns'] is not None]
    replies = [r['primary']['reply_ns'] for r in rows if r['primary']['reply_ns'] is not None]
    start = phase['clock']['start_mono_ns']
    ms500, sec1 = SECOND//2, SECOND
    first = balance(rows, ms500)
    second = balance(rows, sec1)
    drain = balance(rows, primary['elapsed_ns'])
    coverage = phase_coverage(rows, releases, phase['window_end_ns'], primary['elapsed_ns'], planned)
    return dict(**coverage, windows=dict(all=all_metrics, ids_1024=summarize(ids_1024, releases, min(planned, 1024)),
                             scheduled_lt_1s=summarize(first_second, releases, scheduled_count)),
                sdk_balance={str(ms500): first, str(sec1): second, 'drained': drain},
                second_half_delta=[dict(slot=a['slot'], started=b['started']-a['started'],
                                        replied=b['replied']-a['replied'],
                                        pending=b['pending']-a['pending'])
                                   for a, b in zip(first['slots'], second['slots'])],
                cpu_ticks=cpu(phase, tck, all_metrics['successful']), saturation=saturation,
                elapsed_ns=primary['elapsed_ns'], window_end_ns=phase['window_end_ns'],
                peak_active=primary['peak_active'], first_failure_id=primary['first_failure_id'],
                first_producer_mono_ns=min(first_releases, default=None),
                first_consumer_mono_ns=start + min(first_consumer) if first_consumer else None,
                first_sdk_mono_ns=start + min(starts) if starts else None,
                last_sdk_reply_mono_ns=start + max(replies) if replies else None,
                reply_tail_after_last_producer_ns=start+max(replies)-max(first_releases)
                if replies and first_releases else None)


def compare_fields(doc, expected, label):
    for k, v in expected.items():
        require(doc.get(k) == v, f'{label} {k}')


def archive_metrics(path, row, section, width):
    with path.open('rb') as raw:
        digest = sha256()
        for chunk in iter(lambda: raw.read(1024 * 1024), b''):
            digest.update(chunk)
    require(path.stat().st_size == row['bytes'] and digest.hexdigest() == row['sha256'],
            'registered SHA-256 or size mismatch')
    with tarfile.open(path, 'r:gz') as archive:
        files = {}
        # Read in archive order; each tar extraction otherwise reinflates the prefix.
        for member in archive:
            name = member.name
            if member.isfile() and (name in ('config.json', 'receipt.json', 'reference.json')
                                    or re.fullmatch(r'evidence/(block-\d+|cpu-block-\d+-(warmup|measurement)|run|plan|connections)\.json', name)):
                require(name not in files, 'duplicate evidence member')
                files[name] = json.load(archive.extractfile(member))
    run = files['evidence/run.json']
    receipt = files['receipt.json']
    cfg = files['config.json']
    ref = files['reference.json']
    compare_fields(receipt, {k: row[k] for k in ('tag','build','mask','order','exit_code',
                                                'harness_sha256','server_sha256','overlay_sha256')},
                   'receipt')
    compare_fields(run, dict(quickack_variant='E', map_sha256=MAP, rate=RATE, seed=75007,
                             order=row['order'], observation_sensors='off', kind='owner_get',
                             stage='aa', network_kind='local_loopback', qualification=False,
                             partitions=271, replication_factor=2, payload_bytes=128,
                             paced_in_flight_limit=1024, operations_per_block=12288,
                             warmup_operations=1024), 'run')
    require(all(run[k] == dict(generator='linux', marked=False) for k in ('arm_a','arm_b')),
            'off/off Linux arms')
    require(run.get('connections_per_slot', 1) == width and run.get('rate_percent', 100) == 100,
            'width and rate percentage')
    compare_fields(ref, dict(quickack_variant='E', map_sha256=MAP), 'reference')
    require(cfg['network']['kind'] == 'local_loopback', 'config network')
    if section == 165:
        compare_fields(files['evidence/connections.json'], dict(connections_per_slot=width,
                                                               map_sha256=MAP, passed=True),
                       'connection inventory')
    plan = files['evidence/plan.json']['slots']
    require([p['id'] for p in plan] == list(range(12288)), 'plan IDs')
    block_names = sorted(n for n in files if re.fullmatch(r'evidence/block-\d+\.json', n))
    blocks = []
    for index, name in enumerate(block_names):
        block = files[name]
        compare_fields(block, dict(index=index, arm=row['order'][index],
                                   generator='linux', marked=False), 'block')
        frames = {name: phase_metrics(block[name], plan, run['clk_tck'], width)
                  if block[name] else None for name in ('warmup', 'measurement')}
        for phase in frames:
            companion = files.get(f'evidence/cpu-block-{index:03d}-{phase}.json')
            if companion is not None and frames[phase] is not None:
                require(companion['clock'] == block[phase]['clock'], 'CPU phase clock')
            if frames[phase] is not None:
                frames[phase]['cpu_phase_record'] = companion is not None
        warmup, measurement = frames['warmup'], frames['measurement']
        gaps = {}
        for label in ('producer', 'consumer', 'sdk'):
            w = warmup['last_sdk_reply_mono_ns'] if warmup else None
            m = measurement[f'first_{label}_mono_ns'] if measurement else None
            gaps[label] = m-w if m is not None and w is not None else None
        blocks.append(dict(index=index, arm=block['arm'], passed=block['passed'],
                           gaps_ns=gaps, **frames))
    require(len(blocks) <= len(row['order']), 'block count')
    return dict(section=section, tag=row['tag'], build=row['build'], width=width,
                order=row['order'], sha256=row['sha256'], exit_code=row['exit_code'],
                planned_rate=RATE, clk_tck=run['clk_tck'], map_sha256=MAP,
                leader_slot=ref['leader_slot'], missing_blocks=len(row['order'])-len(blocks),
                series=row['tag'][0].upper() if width == 1 else 'C-width-only', blocks=blocks)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runs-root', type=Path, default=Path('target/od7-pipeline-075'))
    parser.add_argument('--checks-root', type=Path, default=Path('docs/testing/imap/0.75'))
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    trials = []
    for section, positions in POSITIONS.items():
        file = args.checks_root / f'od7-local-{section}' / 'checks.json'
        checks = json.loads(file.read_text(encoding='utf-8'))
        require(checks['base'] == BASE, 'registered base')
        indexed = {r['tag'].split('-')[0]: r for r in checks['trials']}
        for position in positions:
            try:
                row = indexed[position]
                width = 2 if position in WIDE else 1
                path = args.runs_root / f'section-{section}' / 'runs' / (row['tag'] + '.tar.gz')
                trials.append(archive_metrics(path, row, section, width))
            except (ValueError, KeyError) as error:
                raise ValueError(f'{section}/{position}: {error}') from None
    with args.output.open('x', encoding='utf-8') as output:
        json.dump(dict(schema_version=1, base=BASE, trials=trials), output, indent=2)
        output.write('\n')


if __name__ == '__main__':
    try:
        main()
    except (ValueError, KeyError) as error:
        raise SystemExit(str(error)) from None
