"""Read-only standard-library cross-check of the archived OD7 SDK evidence."""
import argparse
from bisect import bisect_left, bisect_right
from collections import Counter
import hashlib
import io
import json
from pathlib import Path
import re
import sys
import tarfile
import zipfile


LABELS = (*('U01 U02 U03 U04 V01 V04'.split()), *('R01 R04 R06 R07'.split()),
          *('C01 C04 C06 C07'.split()))
DOC = 'docs/testing/imap/0.75/od7-local-166'
TARGET = 'target/od7-pipeline-075'
SECOND = 1_000_000_000
HALF = SECOND // 2
RATE = 1745.185762579507
SAFE_MAP = '710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77'


class InvalidEvidence(ValueError):
    pass


def require(condition, reason):
    if not condition:
        raise InvalidEvidence(reason)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def intervals(calls, left, right):
    return [(max(left, a), min(right, b)) for a, b in calls
            if max(left, a) < min(right, b)]


def gaps(pieces, response_times):
    """Split the union of demand at distinct times with replies."""
    components = []
    for a, b in sorted(pieces):
        if components and a <= components[-1][1]:
            first, last = components[-1]
            components[-1] = (first, max(b, last))
        else:
            components.append((a, b))
    result = []
    for a, b in components:
        internal = response_times[bisect_right(response_times, a):bisect_left(response_times, b)]
        cuts = [a, *internal, b]
        result.extend(zip(cuts, cuts[1:]))
    return sorted(result, key=lambda gap: (gap[0] - gap[1], gap[0]))


def metrics(calls, grouped_replies, distinct_replies, left, right):
    pieces = intervals(calls, left, right)
    area = sum(b - a for a, b in pieces)
    changes = Counter({left: 0, right: 0})
    for a, b in pieces:
        changes[a] += 1
        changes[b] -= 1
    times = sorted(changes)
    dwell = [0, 0, 0]
    depth = swept_area = 0
    for a, b in zip(times, times[1:]):
        depth += changes[a]
        dwell[min(depth, 2)] += b - a
        swept_area += depth * (b - a)
    require(swept_area == area, 'occupancy area')
    busy = dwell[1] + dwell[2]
    ranked = gaps(pieces, distinct_replies)
    require(sum(b - a for a, b in ranked) == busy, 'gap coverage')

    def inside(t):
        return left < t <= right or left == t == 0

    starts = sum(inside(a) for a, _ in calls)
    replies = sum(grouped_replies[t] for t in distinct_replies if inside(t))
    top1 = ranked[0][1] - ranked[0][0] if ranked else 0
    removed = sum(grouped_replies[t] for t in ranked[0] if inside(t)) if ranked else 0
    adjusted_busy = busy - top1
    adjusted_replies = replies - removed
    return dict(starts=starts, replies=replies, idle_ns=dwell[0], one_ns=dwell[1],
                multi_ns=dwell[2], busy_ns=busy, area_ns=area, top1_ns=top1,
                top5_ns=sum(b - a for a, b in ranked[:5]), removed_replies=removed,
                adjusted_replies=adjusted_replies, adjusted_busy_ns=adjusted_busy,
                adjusted_rate_per_second=adjusted_replies * SECOND / adjusted_busy
                if adjusted_busy else None)


def evidence(raw, archive_sha, registered):
    require(digest(raw) == archive_sha == registered['sha256']
            and len(raw) == registered['bytes'], 'archive SHA-256 or size')
    seen = {}
    selected = {}
    with tarfile.open(fileobj=io.BytesIO(raw), mode='r|gz') as archive:
        for member in archive:
            require(member.isfile() and member.name not in seen, 'archive member')
            data = archive.extractfile(member).read()
            seen[member.name] = digest(data)
            if member.name in ('SHA256SUMS', 'receipt.json', 'reference.json', 'evidence/run.json',
                               'evidence/plan.json', 'evidence/connections.json') or re.fullmatch(
                                   r'evidence/block-\d+\.json', member.name):
                selected[member.name] = data
    listed = [line.split('  ', 1) for line in selected.pop('SHA256SUMS').decode().splitlines()]
    require(len(listed) == len(seen) - 1 and len(seen) == registered['files']
            and {name: checksum for checksum, name in listed} == {
                name: checksum for name, checksum in seen.items() if name != 'SHA256SUMS'},
            'archive inner SHA-256 inventory')
    return {name: json.loads(data) for name, data in selected.items()}


def schedule(ident):
    numerator, denominator = (ident / RATE).as_integer_ratio()
    return round_div_even(numerator * SECOND, denominator)


def round_div_even(numerator, denominator):
    whole, fraction = divmod(numerator, denominator)
    return whole + int(2 * fraction > denominator or
                       (2 * fraction == denominator and whole % 2 == 1))


def phase_data(frame, plan, planned):
    window = frame['window_end_ns']
    elapsed = frame['phase']['elapsed_ns']
    rows = frame['phase']['attempts']
    require(frame['phase']['planned'] == planned and elapsed >= window >= 0
            and sorted(row['id'] for row in rows) == list(range(len(rows)))
            and len(rows) <= planned, 'phase boundaries or IDs')
    releases = {row['id']: row for row in frame['releases']}
    require(len(releases) == len(frame['releases']), 'duplicate release ID')
    clock_zero = frame['clock']['start_mono_ns']
    calls = {slot: [] for slot in range(3)}
    eligible = []
    outcomes = Counter()
    for row in rows:
        ident = row['id']
        slot = row['owner_slot']
        deadline = row['scheduled_ns']
        call = row['primary']
        start, reply = call['start_ns'], call['reply_ns']
        require(deadline == schedule(ident), 'scheduled time')
        release = releases.get(ident)
        if release is not None:
            require(release['deadline_mono_ns'] - clock_zero == deadline, 'producer deadline')
        require(slot == plan[ident]['owner'] or (slot is None and start is None), 'plan owner slot')
        outcomes['attempts'] += 1
        outcomes['refusals'] += int(row['issue'] is not None or call['issue'] is not None)
        if start is None:
            require(reply is None, 'reply without start')
            outcomes['missing_start'] += 1
            continue
        require(slot in calls and row['endpoint_slot'] == slot
                and deadline <= start <= elapsed, 'SDK start or slot')
        if reply is None:
            outcomes['missing_reply'] += 1
            calls[slot].append((start, elapsed, False))
            continue
        require(start <= reply <= elapsed, 'SDK reply')
        calls[slot].append((start, reply, True))
        if deadline < SECOND:
            eligible.append((reply - deadline, ident, slot, start, reply))
    phase = dict(window_end_ns=window, elapsed_ns=elapsed, outcomes=dict(outcomes))
    return phase, calls, eligible


def summarize_phase(frame, plan, planned, measurement):
    phase, data, eligible = phase_data(frame, plan, planned)
    calls = {slot: [(a, b) for a, b, _ in samples] for slot, samples in data.items()}
    grouped = {slot: Counter(b for _, b, replied in samples if replied)
               for slot, samples in data.items()}
    distinct = {slot: sorted(values) for slot, values in grouped.items()}

    def window(kind, left, right):
        result = {}
        for slot in data:
            result[str(slot)] = metrics(calls[slot], grouped[slot], distinct[slot], left, right)
        return dict(kind=kind, a_ns=left, b_ns=right, slots=result)

    end = phase['window_end_ns']
    elapsed = phase['elapsed_ns']
    phase['windows'] = [window('regular', left, min(left + HALF, end))
                        for left in range(0, end, HALF)]
    phase['windows'].append(window('drain', end, elapsed))
    if not measurement:
        return phase, None
    require(elapsed >= SECOND and len(eligible) == 1746, 'first-second p99 sample')
    phase['first'] = window('first', 0, SECOND)
    latency, ident, slot, start, reply = sorted(eligible)[1728]
    ranked = gaps(intervals(calls[slot], start, reply), distinct[slot])
    top1 = ranked[0][1] - ranked[0][0] if ranked else 0
    p99 = dict(id=ident, slot=slot, latency_ns=latency, sdk_duration_ns=reply - start,
               max_gap_ns=top1, interior_replies=sum(grouped[slot][t] for t in distinct[slot]
                                                     if start < t < reply))
    return phase, p99


def replay(read):
    checks = json.loads(read(f'{DOC}/checks.json'))
    positions_bytes = read(f'{DOC}/positions.json')
    require(digest(positions_bytes) == checks['outputs']['positions.json'], 'positions SHA-256')
    positions = json.loads(positions_bytes)
    result = dict(schema=1, archives={}, blocks={}, checks={})
    for label in LABELS:
        record = positions[label]
        require(record['width'] == 1 and record['label'] == label, 'position scope')
        section, tag = record['section'], record['tag']
        archive_key = f'{TARGET}/section-{section}/runs/{tag}.tar.gz'
        files = evidence(read(archive_key), checks['inputs'][archive_key], record)
        receipt = files['receipt.json']
        require(all(receipt[key] == record[key] for key in
                    ('tag', 'build', 'server_sha256', 'harness_sha256', 'order')), 'recorded build')
        run = files['evidence/run.json']
        require(run['rate'] == RATE and run['map_sha256'] == SAFE_MAP
                and run.get('connections_per_slot', 1) == 1 and run.get('rate_percent', 100) == 100
                and run['order'] == record['order'] and run['payload_bytes'] == 128
                and run['quickack_variant'] == 'E' and run['network_kind'] == 'local_loopback'
                and run['observation_sensors'] == 'off'
                and files['reference.json']['leader_slot'] == 2, 'run profile')
        if section == 165:
            witness = files['evidence/connections.json']
            require(witness['connections_per_slot'] == 1 and witness['passed'], 'width witness')
        plan = files['evidence/plan.json']['slots']
        require([row['id'] for row in plan] == list(range(12288)), 'plan IDs')
        blocks = {}
        block_files = sorted(name for name in files if re.fullmatch(r'evidence/block-\d+\.json', name))
        require(len(block_files) == record['reached'], 'number of reached blocks')
        for index, name in enumerate(block_files):
            block = files[name]
            require(block['index'] == index and block['arm'] == record['order'][index]
                    and block['generator'] == 'linux' and not block['marked'], 'block identity')
            warmup, _ = summarize_phase(block['warmup'], plan, 1024, False)
            measurement, p99 = summarize_phase(block['measurement'], plan, 12288, True)
            blocks[str(index)] = dict(p99=p99, phases=dict(warmup=warmup, measurement=measurement))
        result['archives'][label] = dict(archive_sha256=record['sha256'], blocks=len(blocks),
                                         build=record['build'], width=record['width'])
        result['blocks'][label] = blocks
        print(f'{label} PASS archive and {len(blocks)} blocks', flush=True)
    total = sum(len(blocks) for blocks in result['blocks'].values())
    require(total == 64, 'scope block total')
    windows = sum(len(phase['windows']) + int('first' in phase)
                  for blocks in result['blocks'].values() for block in blocks.values()
                  for phase in block['phases'].values())
    result['checks']['real'] = dict(archives=14, blocks=total, phases=2 * total, p99=total,
                                    windows=windows, slot_windows=3 * windows, skipped=0)
    return result


def self_tests():
    passed = []

    def fixture(name, calls, left, right, expected):
        replies = Counter(b for _, b in calls)
        actual = metrics(calls, replies, sorted(replies), left, right)
        require(all(actual[key] == value for key, value in expected.items()), name)
        passed.append(name)
        print(f'{name} PASS {json.dumps(expected, sort_keys=True)}', flush=True)

    fixture('empty', [], 0, 10, dict(starts=0, replies=0, idle_ns=10, area_ns=0, top1_ns=0,
                                    adjusted_rate_per_second=None))
    fixture('idle-gap-excluded', [(0, 2), (9, 12)], 0, 10,
            dict(starts=2, replies=1, idle_ns=7, area_ns=3, top1_ns=2, top5_ns=3,
                 removed_replies=1))
    fixture('uniform-slowdown', [(0, 3), (0, 6), (0, 9)], 0, 9,
            dict(starts=3, replies=3, one_ns=3, multi_ns=6, area_ns=18, top1_ns=3, top5_ns=9,
                 removed_replies=1, adjusted_replies=2, adjusted_busy_ns=6))
    fixture('batched-replies-and-both-cut-edges', [(0, 2), (1, 2), (1, 9), (3, 9), (3, 11)], 0, 11,
            dict(starts=5, replies=5, one_ns=4, multi_ns=7, area_ns=25, top1_ns=7, top5_ns=11,
                 removed_replies=4, adjusted_busy_ns=4, adjusted_replies=1))
    fixture('carry-in-right-censor-and-left-event-exclusion', [(0, 3), (0, 9), (7, 11)], 3, 8,
            dict(starts=1, replies=0, one_ns=4, multi_ns=1, area_ns=6, top1_ns=5,
                 removed_replies=0))
    fixture('event-at-zero', [(0, 0), (0, 10)], 0, 10,
            dict(starts=2, replies=2, one_ns=10, idle_ns=0, top1_ns=10, removed_replies=2))
    fixture('early-tie-distinct-boundary-counts', [(0, 4), (0, 8), (1, 8)], 0, 8,
            dict(top1_ns=4, top5_ns=8, removed_replies=1))
    expected = 'archive SHA-256 or size'
    try:
        evidence(b'corrupted copy', '0' * 64, dict(sha256='0' * 64, bytes=14))
    except InvalidEvidence as error:
        require(str(error) == expected, 'negative archive reason')
    else:
        raise InvalidEvidence('negative archive accepted')
    passed.append('corrupted-copy')
    print(f'corrupted-copy PASS rejected {expected}', flush=True)
    return dict(passed=passed, failed=0, skipped=0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', default='.', type=Path)
    parser.add_argument('--zip', type=Path)
    parser.add_argument('--prefix', default='')
    parser.add_argument('--self-test-only', action='store_true')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    require(not args.output.exists(), 'output already exists')
    synthetic = self_tests()
    if args.self_test_only:
        result = dict(schema=1, checks=dict(synthetic=synthetic))
    elif args.zip:
        prefix = args.prefix.strip('/')
        with zipfile.ZipFile(args.zip) as package:
            result = replay(lambda key: package.read(f'{prefix}/{key}' if prefix else key))
    else:
        result = replay(lambda key: (args.root / key).read_bytes())
    result['checks']['synthetic'] = synthetic
    with args.output.open('x', encoding='utf-8', newline='\n') as output:
        json.dump(result, output, ensure_ascii=True, separators=(',', ':'), sort_keys=True)
        output.write('\n')
    print('PASS output written', flush=True)


if __name__ == '__main__':
    try:
        main()
    except InvalidEvidence as error:
        print(f'FAIL {error}', file=sys.stderr)
        sys.exit(1)
    except (OSError, KeyError, ValueError, tarfile.TarError, zipfile.BadZipFile) as error:
        print(f'FAIL evidence or output format ({type(error).__name__})', file=sys.stderr)
        sys.exit(1)
