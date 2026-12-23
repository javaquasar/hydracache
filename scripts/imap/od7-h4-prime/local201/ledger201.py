"""Offline replay of §201 C1 GET receipts. No fixture or CPU processes are started."""

import argparse
import csv
import json
from pathlib import Path
from statistics import median
import sys

for parent in Path(__file__).resolve().parents:
    scripts = parent / 'scripts/imap/od7-h4-prime'
    if scripts.is_dir():
        break
else:
    raise ImportError('Missing scripts/imap/od7-h4-prime dependency tree')

sys.path[:0] = [str(scripts / name) for name in ('local194', 'local195')]
import reader
from audit import samples

SECOND = 1_000_000_000
PAUSE = 5_000_000
SLOTS = range(3)
STAGES = ('prior_reap', 'decision', 'release', 'permit', 'worker', 'key', 'enter', 'call')
FILES = {
    'phase', 'plan', 'preload', 'before', 'after', 'after-readback', 'state-before',
    'state-after', 'quickack', 'marks', 'transport', 'connections-before', 'connections-after',
}
require, read = reader.require, reader.read


def checked_block(evidence, diag, index, position, grid, previous):
    block_dir = evidence / f'block-{index:03}'
    folder = block_dir / 'c1-off'
    ref = read(block_dir / 'result.json')
    block = read(folder / 'h6-block.json')
    require(type(ref['index']) is type(block['index']) is int
            and ref['index'] == block['index'] == index and ref['marked'] is block['marked'] is False
            and block['position'] == position and block['run_id'] == grid['registration_sha256']
            and block['schema_version'] == 1 and block['release_eligible'] is False
            and block['arm'] == 'A' and block['transport'] is None, 'block_identity')
    require(reader.digest((folder / 'h6-block.json').read_bytes()) == ref['sha256'], 'block_receipt')
    required = {f'{name}.json' for name in FILES}
    require(set(block['files']) == {p.name for p in folder.iterdir()} - {'h6-block.json'}, 'block_inventory')
    reader.verify_files(folder, block['files'], required)
    files = {f'{name}.json': read(folder / f'{name}.json') for name in FILES}
    phase, plan = files['phase.json'], files['plan.json']
    pin = block['plan_sha256']
    require(pin == phase['plan_sha256'] == block['files']['plan.json'], 'plan_digest')
    reader.verify_plan(plan, phase, grid)
    measurement = phase['measurement']
    ledger, dispatch = measurement['ledger'], measurement['dispatch']
    issue = reader.validate_dispatch(ledger, dispatch, plan['slots'])
    sample_map, counts = samples(phase)
    independent = reader.measure(ledger['attempts'])
    require(independent['samples'] == [(i, s, ns) for i, (s, ns) in sample_map.items()]
            and all(issue[k] == counts[k] for k in ('issued', 'warm', 'scored', 'drained'))
            and issue['by_slot'] == [x['count'] for x in independent['by_slot']], 'reader_disagreement')
    metrics = ranks([ns for _, ns in sample_map.values()])
    require(metrics['p99_ns'] == independent['all']['p99_ns'] == block['p99_ns'] == ref['p99_ns']
            and metrics['p99_ns'] > 0 and type(block['issued']) is int and block['issued'] == issue['issued']
            and block['actual_ops_per_sec'] == issue['scored'] / 30, 'reported_p99_or_denominator')

    commit, journals, after_role = reader.verify_state(files, plan, phase, grid)
    before_state, after_state = files['state-before.json'], files['state-after.json']
    members = reader.verify_connect(evidence, grid, before_state['started_ns'])
    for slot in SLOTS:
        ready = read(evidence / 'results' / f'ready-{slot}.json')
        require(ready['slot'] == slot and ready['pid'] == members[slot]['pid']
                and ready['registration_sha256'] == block['run_id'], 'ready_identity')
    trace = read(diag / f'local-h6-block-{index:03}.json')
    epochs = (2 * index - 1, 2 * index)
    require(trace['schema_version'] == 1 and trace['block_index'] == index and trace['marked'] is False
            and trace['issue'] is None and not trace['errors'] and trace['enabled_epoch'] is None
            and (trace['preload_off_epoch'], trace['disabled_epoch']) == epochs
            and trace['pids'] == [members[s]['pid'] for s in SLOTS], 'local_block_identity')
    before_gate, after_gate = (reader.verify_gate(diag, epoch, False, quiet=True) for epoch in epochs)
    require(before_gate['prior_total_file_bytes'] == after_gate['prior_total_file_bytes'] == [0] * 3,
            'off_markers')
    marks = files['marks.json']
    require(block['server_marks'] == marks and marks['epoch'] == epochs[1]
            and marks['unchanged'] is True and marks['receipts'] == after_gate['receipts']
            and marks['expected_total_file_bytes'] == [0] * 3 and files['transport.json'] is None,
            'off_receipts')
    clock = measurement['clock']
    window = reader.verify_clocks(diag, index, False, clock, before_gate, after_gate, ledger, dispatch)
    bridge, start = clock['bridge_before_ns'], clock['start_mono_ns']
    drain = window['drain_completed_observed_mono_ns']
    require(clock['start_lead_ns'] == 20_000_000
            and start == bridge + (clock['bridge_after_ns'] - bridge) // 2 + clock['start_lead_ns']
            and start + 32 * SECOND <= drain and before_gate['ack_observed_mono_ns'] <= before_state['started_ns']
            and after_gate['ack_observed_mono_ns'] <= after_state['started_ns'], 'window_fences')
    before, after = block['connections_before'], block['connections_after']
    require(before == files['connections-before.json'] and after == files['connections-after.json'],
            'connection_sidecars')
    reader.verify_sockets(before, after, members, bridge, drain)
    require(max(x['sampled_mono_ns'] for x in before) < bridge
            and after_gate['request_started_mono_ns'] <= min(x['sampled_mono_ns'] for x in after),
            'connection_fences')
    if position in ('cpu200', 'cpu201'):
        initial = read(evidence / f'{position}-initial-connections.json')
        prepared = read(block_dir / 'prepared-connections.json' if position == 'cpu201' else
                        evidence / 'cpu200-prepared-connections.json')
        initial_end = max(x['sampled_mono_ns'] for x in initial)
        prepared_end = max(x['sampled_mono_ns'] for x in prepared)
        prepared_start = min(x['sampled_mono_ns'] for x in prepared)
        require(before_gate['ack_observed_mono_ns'] <= prepared_start <= prepared_end
                <= before_state['started_ns'] <= before_state['finish_ns']
                <= min(x['sampled_mono_ns'] for x in before), 'prepared_connection_fences')
        reader.verify_sockets(initial, prepared, members, initial_end, initial_end)
        reader.verify_sockets(prepared, before, members, prepared_end, prepared_end)
    quickack = files['quickack.json']
    require(block['quickack'] == quickack, 'quickack_sidecar')
    reader.verify_quickack(quickack, grid, ledger['attempts'])
    if previous:
        require(previous['end'] <= before_gate['request_started_mono_ns']
                and previous['identity'] == window['clock_identity'] and previous['journals'] == journals
                and previous['plan'] == pin and previous['keys'] == before_state['keys']
                and previous['commit'] + 271 == commit, 'block_context_drift')
        reader.verify_sockets(previous['connections'], after, members, bridge, drain)

    rows = {}
    for i, (slot, ns) in sample_map.items():
        row = ledger['attempts'][i]
        times = (row['scheduled_ns'], dispatch['reaps'][i - 1]['reaped_ns'],
                 dispatch['releases'][i]['decision_ns'], row['released_ns'], row['permit_ns'],
                 row['worker_start_ns'], row['key_ready_ns'], row['primary']['start_ns'],
                 row['primary']['reply_ns'])
        stages = tuple(b - a for a, b in zip(times, times[1:]))
        require(i > 0 and min(stages) >= 0 and sum(stages) == ns, 'pause_stage_clocks')
        rows[i] = (slot, ns, row['done_ns'] - 2 * SECOND, stages, times[0] - 2 * SECOND)
    summary = dict(block=index, **issue, p99_ns=metrics['p99_ns'], p50_ns=metrics['p50_ns'],
                   reader_p99_ns=independent['all']['p99_ns'], reported_p99_ns=ref['p99_ns'],
                   actual_ops_per_sec=issue['scored'] / 30, start_ns=start, drain_ns=drain,
                   scored_start_ns=start + 2 * SECOND, scored_end_ns=start + 32 * SECOND,
                   elapsed_ns=counts['elapsed_ns'], window_end_ns=dispatch['window_end_ns'],
                   before_gate_ns=before_gate['request_started_mono_ns'],
                   after_gate_ns=after_gate['request_started_mono_ns'],
                   before_state_ns=before_state['started_ns'], after_state_ns=after_state['finish_ns'], commit=commit)
    context = dict(end=max(after_role, after_state['finish_ns'], *(x['sampled_mono_ns'] for x in after)),
                   identity=window['clock_identity'], journals=journals, plan=pin,
                   keys=after_state['keys'], connections=after, commit=commit)
    return summary, rows, ref, context


def ranks(values):
    n = len(values)
    if not n:
        return dict(count=0, p50_ns=None, p99_ns=None)
    rank = (99 * n + 99) // 100
    histogram = {}
    for value in values:
        histogram[value] = histogram.get(value, 0) + 1
    for value, count in sorted(histogram.items()):
        rank -= count
        if rank <= 0:
            return dict(count=n, p50_ns=median(values), p99_ns=value)


def grouped(rows):
    data = list(rows)
    for slot in ('all', *SLOTS):
        values = [row for row in data if slot == 'all' or row[0] == slot]
        ns = [row[1] for row in values]
        yield dict(slot=slot, **ranks(ns), sdk_p99_ns=ranks([r[3][-1] for r in values])['p99_ns'],
                   over2=sum(t > 2_000_000 for t in ns), over5=sum(t > PAUSE for t in ns),
                   over5_ns=sum(t for t in ns if t > PAUSE))


def comparisons(rows, blocks):
    pairs, common_rows = [], []
    series_ids = sorted(set.intersection(*(set(block) for block in rows))) if rows else []
    selections = [('series', range(len(rows)), series_ids)]
    for start in range(0, len(rows) - 1, 2):
        end = start + 1
        a, b = [blocks[i]['p99_ns'] for i in (start, end)]
        ids = sorted(rows[start].keys() & rows[end].keys())
        trimmed = [i for i in ids if max(rows[start][i][1], rows[end][i][1]) <= PAUSE]
        pair = dict(first=start + 1, second=end + 1, common_ids=len(ids), p99_first_ns=a, p99_second_ns=b,
                    delta_pct=100 * (b - a) / a, within_five_percent=100 * abs(b - a) <= 5 * a,
                    matched=matched_change(rows[start], rows[end], ids),
                    matched_without_over5=matched_change(rows[start], rows[end], trimmed))
        pairs.append(pair)
        selections.append((f'{start+1}-{end+1}', (start, end), ids))
        selections.append((f'{start+1}-{end+1}/without-over5', (start, end), trimmed))
    for label, indices, ids in selections:
        for i in indices:
            common_rows.extend(dict(selection=label, block=i + 1, **g) for g in grouped(rows[i][j] for j in ids))
    return pairs, common_rows, series_ids


def matched_change(first, second, ids):
    stage_delta = {name: sum(second[i][3][j] - first[i][3][j] for i in ids)
                   for j, name in enumerate(STAGES)}
    a = ranks([first[i][1] for i in ids])['p99_ns']
    b = ranks([second[i][1] for i in ids])['p99_ns']
    return dict(count=len(ids), p99_first_ns=a, p99_second_ns=b,
                delta_pct=100 * (b - a) / a if a else None,
                net_ns=sum(stage_delta.values()), stage_delta_ns=stage_delta)


def csv_output(output, name, data, fields):
    with (output / name).open('x', newline='', encoding='utf-8') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(data)


def replay(attempt, output, *, position, count, series_file):
    require(output.is_dir(), 'output_directory_required')
    evidence, diag = attempt / 'evidence', attempt / 'diag'
    blocks, rows, refs = [], [], []
    error, context, failure_index = None, None, None
    try:
        grid = read(evidence / 'grid.json')
        role = read(evidence / 'role.json')
        require(grid['leader_slot'] == role['leader_slot'] == 2 and role['release_eligible'] is False
                and grid['map_sha256'] == role['r11_projection_sha256'] == role['diagnostic_role_sha256']
                == reader.role_hash(grid, 2) == reader.R11, 'run_role')
        require(not (position == 'cpu201' and (evidence / 'h6-series.json').exists()), 'legacy_series_in_cpu201')
        for i in range(1, count + 1):
            failure_index = i
            block, data, ref, context = checked_block(evidence, diag, i, position, grid, context)
            blocks.append(block)
            rows.append(data)
            refs.append(ref)
        failure_index = None
        require({p.name for p in evidence.glob('block-*')} == {f'block-{i:03}' for i in range(1, count + 1)},
                'series_block_inventory')
        series = read(evidence / series_file)
        require(series['blocks'] == refs and series['run_id'] == grid['registration_sha256']
                and series['position'] == position and series['release_eligible'] is False, 'series_identity')
        if position == 'cpu201':
            require(series['aa_passed'] is None and series['aa_series_sha256'] is None
                    and type(series['diagnostic_pairs_passed']) is bool, 'series_admission_fields')
    except (OSError, KeyError, TypeError, IndexError, ValueError, UnicodeError) as exc:
        # Exception messages from lower layers may contain host paths or addresses.
        error = type(exc).__name__
        if type(exc) is ValueError and exc.args and isinstance(exc.args[0], str):
            message = exc.args[0]
            if message.isascii() and all(c.isalpha() or c in ' _' for c in message):
                error = message
    pairs, common, ids = comparisons(rows, blocks)
    passed = len(blocks) == count and all(pair['within_five_percent'] for pair in pairs)
    if error is None and not ids:
        error = 'no_common_scored_ids'
    if error is None and position == 'cpu201' and series['diagnostic_pairs_passed'] is not passed:
        error = 'series_pair_decision'
    report = dict(position=position, expected_blocks=count, completed_blocks=len(blocks),
                  failure_block=failure_index, issue=error, passed=position == 'cpu201' and passed and error is None,
                  release_eligible=False, common_ids=len(ids), blocks=blocks, pairs=pairs)
    slots, seconds, pauses = [], [], []
    for index, data in enumerate(rows, 1):
        slots.extend(dict(block=index, **g) for g in grouped(data.values()))
        bins = [[] for _ in range(30)]
        for i, row in data.items():
            slot, total, done, stages, due = row
            second = done // SECOND
            bins[second].append(row)
            if total > PAUSE:
                pauses.append(dict(block=index, id=i, second=second + 1, slot=slot, due_ns=due,
                                   done_ns=done, total_ns=total, **dict(zip(STAGES, stages))))
        for second, values in enumerate(bins, 1):
            seconds.extend(dict(block=index, second=second, **g) for g in grouped(values))
    group_fields = ('slot', 'count', 'p50_ns', 'p99_ns', 'sdk_p99_ns', 'over2', 'over5', 'over5_ns')
    csv_output(output, 'slots.csv', slots, ('block', *group_fields))
    csv_output(output, 'seconds.csv', seconds, ('block', 'second', *group_fields))
    csv_output(output, 'pauses.csv', pauses, ('block', 'id', 'second', 'slot', 'due_ns', 'done_ns', 'total_ns', *STAGES))
    csv_output(output, 'common.csv', common, ('selection', 'block', *group_fields))
    csv_output(output, 'common-ids.csv', ({'id': i} for i in ids), ('id',))
    with (output / 'ledger201.json').open('x', encoding='utf-8') as stream:
        json.dump(report, stream, indent=2)
        stream.write('\n')
    return report


def analyze(attempt: Path, output: Path):
    return replay(attempt, output, position='cpu201', count=8, series_file='series201.json')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('attempt', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--historical', choices=('195', '200'))
    args = parser.parse_args()
    if args.historical == '195':
        result = replay(args.attempt, args.output, position='aa', count=8, series_file='h6-series.json')
    elif args.historical == '200':
        result = replay(args.attempt, args.output, position='cpu200', count=1, series_file='calibration200.json')
    else:
        result = analyze(args.attempt, args.output)
    sys.exit(3 if result['issue'] else 2 if not args.historical and not result['passed'] else 0)
