"""Publish the completed §175c crossover from the registered archives, offline only."""
import argparse
import csv
from datetime import datetime
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from stand_s2 import analysis_s2 as analysis, paired, raw_ranks

read, sha, need, put = analysis.read, analysis.sha, analysis.need, analysis.put
SCOPE = 's2-175c-be'
KEY = 'comparison-e-c1-2'


def recovery(work):
    folder = work / SCOPE / 'attempts' / KEY
    record = work / 'issued' / KEY
    trace = read(record / 'transfer-recovery.json')
    before = read(work / 'coordinator/prior-resume-01.json')
    after = read(work / 'coordinator/prior-b2-01.json')
    decision = read(folder / 'decision.json')
    need(trace['attempt'] == KEY and not trace['redispatched']
         and trace['original_ssh_exit'] is None and trace['original_ssh_output'] is None
         and trace['original_controller_exit'] is None
         and not any((folder / 'launch' / f'ssh.{f}').exists() for f in ('exit-code', 'stdout', 'stderr')),
         'unknown response must remain unknown')
    need(read(record / 'closed.json')['recovery'] == sha(record / 'transfer-recovery.json')
         and trace['started_sha256'] == sha(record / 'started.json')
         and trace['launch_sha256'] == sha(folder / 'launch/remote-command.json')
         and trace['precheck_sha256'] == sha(work / 'coordinator/prior-resume-01.json')
         and trace['probe_sha256'] == sha(work / 'coordinator/transfer-state-01.json')
         and trace['receipt_sha256'] == before['receipt'] == after['receipt']
         == sha(folder / 'attempt-receipt.json') == sha(folder / 'archive/data/attempt-receipt.json')
         == read(work / 'coordinator/transfer-state-01.json')['attempt-receipt.json']['sha256']
         and trace['exported_sha256'] == sha(folder / 'archive/evidence.tar.gz'),
         'recovered evidence differs from first export')
    disposal = read(folder / 'journal/journal-disposal.json')
    export = read(folder / 'archive/verified-transfer.json')
    need(before['journal'] and not before['disposal'] and not after['journal'] and after['disposal']
         and export['files_checked'] == before['files'] == 130
         and not any(probe['b_exists'] or probe['b_journal'] for probe in (before, after))
         and before['registration'] == after['registration'] == sha(work / SCOPE / 'registration.json')
         and after['disposal_receipt'] == sha(folder / 'journal/journal-disposal.json')
         and disposal['journal_removed'] and disposal['session'] == export['session']
         and disposal['attempt_id'] == export['key'] == KEY and disposal['scope'] == export['scope'] == SCOPE
         and disposal['transfer_manifest_sha256'] == before['manifest'] == after['manifest']
         == trace['manifest'] == export['manifest_sha256'] == sha(folder / 'archive/data/export-receipt.json')
         and decision['next_offline_slot'] == 23 and not decision['qualification'],
         'disposal receipt or next position not confirmed')
    return dict(attempt=KEY, original_ssh_exit=None, redispatched=False, files=before['files'],
                receipt_sha256=before['receipt'], manifest_sha256=before['manifest'],
                archive_sha256=trace['exported_sha256'], backup_sha256=trace['backup_sha256'],
                recovery_sha256=sha(record / 'transfer-recovery.json'), registration_sha256=after['registration'],
                disposal_sha256=after['disposal_receipt'], disposal_utc=disposal['utc'],
                next_slot_after_disposal=23, qualification=False)

def c1_timing(work, rows):
    names = ['comparison-' + s for s in ('b-c1-1', 'e-c1-1', 'e-c1-2', 'b-c1-2')]
    need([r['name'] for r in rows] == names, 'unexpected order of C1 process groups')
    gaps = []
    for first, last in zip(rows, rows[1:]):
        a, b = [read(work / SCOPE / 'attempts' / r['name'] / 'attempt-receipt.json')
                for r in (first, last)]
        for stamp, item in ((a, first), (b, last)):
            need(stamp['attempt']['attempt_id'] == item['name'] and stamp['started_utc'] == item['started']
                 and stamp['finished_utc'] == item['finished'] and stamp['exit_code'] == 0
                 and stamp['status'] == 'completed' and stamp['host_qdisc_unchanged'],
                 'position differs from its original timestamps or verdict')
        start = datetime.fromisoformat(b['started_utc'])
        elapsed = (start - datetime.fromisoformat(a['started_utc'])).total_seconds()
        gap = (start - datetime.fromisoformat(a['finished_utc'])).total_seconds()
        need(gap == float(last['gap_seconds']) and gap > 0, 'incorrect interval between groups')
        gaps.append(dict(first=first['name'], second=last['name'], start_to_start_s=elapsed,
                         end_to_start_s=gap, interrupted=first['name'] == KEY))
    return gaps


def contrasts(arms):
    """Compare equal repeat labels. Keep process order distinct from within-group block order."""
    need(len(arms) == 8 and all(int(r['n']) == int(r['sdk_n']) == 65536 for r in arms),
         'eight C1 arms with equal exposure required')
    fields = ['all_reply_from_schedule_ns', 'all_reply_from_sdk_ns', 'sdk_p9999_ns',
              'sdk_ge_25_ms', 'sdk_ge_40_ms', 'generator_cpu_ns_per_get', 'members_cpu_ns_per_get',
              'cpu_ns_per_get', 'completed_per_s', 'max_drain_ns']
    values = []
    for row in arms:
        members = sum(float(row[f'member_slot_{i}_cpu_ns_per_get']) for i in range(3))
        row['members_cpu_ns_per_get'] = members
        need(abs(members + float(row['generator_cpu_ns_per_get']) - float(row['cpu_ns_per_get'])) < 1e-6,
             'inconsistent CPU components')
    for arm in 'AB':
        selected = {(row['policy'], row['round']): row for row in arms if row['arm'] == arm}
        for field in fields:
            order = (('B', '1'), ('E', '1'), ('E', '2'), ('B', '2'))
            b1, e1, e2, b2 = [float(selected[key][field]) for key in order]
            values.append(dict(arm=arm, metric=field, b1=b1, e1=e1, e2=e2, b2=b2,
                               direct_e_minus_b=e1-b1, reverse_e_minus_b=e2-b2,
                               direct_pct=100*(e1-b1)/b1 if b1 else None,
                               reverse_pct=100*(e2-b2)/b2 if b2 else None,
                               b_drift=b2-b1, e_drift=e2-e1, effect_drift=(e2-b2)-(e1-b1)))
    return values


def pause_positions(work, arms):
    """Post hoc check of repeated workload positions, independent of the inner arm labels."""
    names = ('b1', 'e1', 'e2', 'b2')
    plan_hashes, samples = set(), {}
    for code in names:
        key = f'comparison-{code[0]}-c1-{code[1]}'
        folder = work / SCOPE / 'attempts' / key
        data = folder / 'archive/data'
        export = data / 'export-receipt.json'
        need(sha(export) == read(folder / 'archive/verified-transfer.json')['manifest_sha256'],
             'export manifest mismatch')
        files = read(export)['files']

        def verified(name):
            path = data / 'evidence' / name
            need(sha(path) == files['evidence/' + name]['sha256'], 'modified measurement input')
            return read(path)

        slots = verified('plan.json')['slots']
        plan_hashes.add(sha(data / 'evidence/plan.json'))
        by_id = {}
        order = read(folder / 'attempt-receipt.json')['attempt']['order']
        for block_index, arm in enumerate(order):
            block = verified(f'block-{block_index:03}.json')
            need(block['arm'] == arm and block['measurement']['phase']['peak_active'] == 1,
                 'expected one active GET per C1 block')
            for i, (owner, _, sdk_ns) in enumerate(raw_ranks.extract_block(block, slots, block_index, 'c1')):
                by_id[block_index, i, owner] = sdk_ns
        for arm in 'AB':
            row, = [r for r in arms if r['name'] == key and r['arm'] == arm]
            sample = [v for (block, _, _), v in by_id.items() if order[block] == arm]
            need(len(sample) == int(row['sdk_n']) and all(
                sum(v >= ms * 1_000_000 for v in sample) == int(row[f'sdk_ge_{ms}_ms'])
                for ms in (25, 40)), 'per-arm rare-event counts differ')
        samples[code] = by_id
    need(len(plan_hashes) == 1 and len(samples['b1']) == 131072 and
         all(r.keys() == samples['b1'].keys() for r in samples.values()), 'not the same C1 plan')
    keys = sorted({key for values in samples.values() for key, ns in values.items() if ns >= 25_000_000})
    return [dict(block=key[0], id=key[1], owner=key[2],
                 **{code + '_sdk_ns': samples[code][key] for code in names}) for key in keys]


def publish(work, tables, out):
    """Rebuild the public view in a separate directory, preserving the original report."""
    source = read(tables / 'decision.json')
    need(source == read(work / 'policy_comparison-outcome.json')
         and source['comparison_complete'] == {'linux': True, 'c1': True}
         and not source['execution_authorized'] and not source['qualification']
         and source['technical_stop'] is None and source['next_offline_slot'] is None,
         'need a complete diagnostic outcome')
    receipt = recovery(work)

    def comparison(name):
        with (tables / name).open(encoding='utf8') as stream:
            return [r for r in csv.DictReader(stream)
                    if r['mode'] == 'c1' and r['phase'] == 'policy_comparison']

    intervals = c1_timing(work, comparison('positions.csv'))
    arms = comparison('arms.csv')
    pauses = pause_positions(work, arms)
    rows = contrasts(arms)
    gap = intervals[-1]['end_to_start_s']
    page = (tables / 'overview.html').read_text('utf8')
    anchor = '<div id="summary">'
    need(page.count(anchor) == 1, 'unexpected overview template')
    note = (f'<p><b>Второй проход C1 прерывался.</b> Между завершением E и началом B прошло '
            f'{gap:.3f} с. Оценки по порядкам приведены отдельно. '
            '<a href="c1-gaps.csv">Интервалы</a> · <a href="c1-orders.csv">Сравнение C1</a></p>')
    page = (page.replace(anchor, note + anchor)
            .replace('../PROTOCOL.md', '../../od7-local-175c/PROTOCOL.md')
            .replace('§175в · S2', '§175г · S2'))
    need({p.name for p in tables.iterdir()} == {
        'aa.csv', 'arms.csv', 'blocks.csv', 'by-phase.csv', 'comparison.csv', 'decision.json',
        'drift.csv', 'effects.csv', 'independent-index.json', 'linux-streak.csv', 'linux-tail.csv',
        'notices.csv', 'overview.html', 'paired-costs.csv', 'pairs.csv', 'positions.csv',
        'records.json', 'registrations.json', 'roster.csv', 's2.csv'
    }, 'unexpected report inputs')
    out.mkdir()
    for path in sorted(tables.iterdir()):
        if path.name != 'overview.html':
            with (out / path.name).open('xb') as f:
                f.write(path.read_bytes())
    with (out / 'overview.html').open('x', encoding='utf8', newline='') as f:
        f.write(page)
    put(out / 'recovery.json', receipt)
    paired.table(out, 'c1-gaps.csv', intervals)
    paired.table(out, 'c1-orders.csv', rows)
    paired.table(out, 'c1-pause-ids.csv', pauses)
    print('C1 intervals', intervals)


if __name__ == '__main__':
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument('work', type=Path)
    args.add_argument('tables', type=Path)
    args.add_argument('out', type=Path)
    opt = args.parse_args()
    publish(opt.work, opt.tables, opt.out)
