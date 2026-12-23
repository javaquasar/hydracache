"""Reproduce the §175 decision and tables locally, with no stand client calls."""
import argparse
import json
import tarfile
import hashlib
from pathlib import PurePosixPath
import csv
from datetime import datetime
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import controller as ctl
import bridge
import sequence
from stand import orchestrate, independent

need, read, put, sha = ctl.need, ctl._read, ctl._write, ctl.file_sha


def dump(path, rows):
    if not rows:
        return
    with path.open('x', encoding='utf8', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0].keys(), lineterminator='\n')
        writer.writeheader()
        writer.writerows(rows)


def map_hash(roster, slot, owners):
    """Match the Rust struct field order, independent of JSON object ordering."""
    ordered = dict(ports=roster['ports'], identities=roster['identities'])
    pairs = [dict(primary=p['primary'], backup=p['backup']) for p in owners]
    data = json.dumps(['od7-fixed-owners-v1', ordered, slot, pairs], separators=(',', ':')).encode()
    return hashlib.sha256(data).hexdigest()


def initial_stop(folder, spec, plan, trusted, previous):
    """A missing file or arbitrary failure log alone cannot certify this refusal."""
    root, archive = folder.parents[1], folder/'archive'
    data, tar = archive/'data', archive/'evidence.tar.gz'
    transfer = read(archive/'verified-transfer.json')
    export = read(data/'export-receipt.json')
    expected = trusted['archive_sha256']
    need(transfer['archive_sha256'] == sha(tar) == expected
         and sha(data/'export-receipt.json') == transfer['manifest_sha256'] == trusted['export_sha256']
         and sha(data/'evidence/manifest.json') == trusted['evidence_sha256']
         and spec['attempt_id'] == transfer['key'] == export['key'] == trusted['attempt_id']
         and spec['scope'] == export['scope'] == transfer['scope']
         and transfer['session'] == export['session'] == read(root/'plan.json')['build']['session']
         and transfer['area'] == export['area'] == 'attempts', 'unverified refusal export')
    listing = export['files']
    need(len(listing) == transfer['files_checked'] == trusted['export_files'], 'export size')
    with tarfile.open(tar, 'r:gz') as raw:
        names = raw.getnames()
        need(set(names) == set(listing) | {'export-receipt.json'} and len(names) == len(set(names)),
             'invalid refusal TAR')
        for member in raw.getmembers():
            path = PurePosixPath(member.name)
            need(member.isfile() and path.as_posix() == member.name and not path.is_absolute()
                 and '..' not in path.parts and '\\' not in member.name, 'noncanonical archive member')
            item = data/path
            digest = sha(item)
            need(digest == hashlib.sha256(raw.extractfile(member).read()).hexdigest()
                 and (member.name == 'export-receipt.json' or
                      listing[member.name] == dict(sha256=digest, bytes=member.size)), 'refusal file differs')
    ev = data/'evidence'
    files = read(ev/'manifest.json')['files']
    need(len(files) == trusted['manifest_files'] and all(sha(ev/f) == h for f,h in files.items())
         and {n[9:] for n in listing if n.startswith('evidence/')} == set(files) | {'manifest.json'}
         and not any('block-' in n or 'preload' in n or 'warmup' in n for n in listing),
         'partial block, preload or changed manifest')
    receipt = read(data/'attempt-receipt.json')
    need(receipt == read(folder/'attempt-receipt.json')
         and receipt['attempt'] == read(folder/'passport.json')['attempt'] == spec
         and read(folder/'passport.json')['seal_sha256'] == sha(root/'seal.json')
         and receipt['registration_sha256'] == sha(root/'registration.json') == trusted['registration_sha256']
         and receipt['build_receipt_sha256'] == plan['build_sha256']
         and receipt['exit_code'] == 101 and receipt['status'] == 'failed'
         and receipt['host_qdisc_unchanged'] and receipt['placement_before'] and not receipt['placement_after']
         and receipt['stop_reason'] == trusted['supervisor_reason']
         and read(ev/'placement-admission.json')['accepted'] and read(ev/'placement-threads-admission.json')['accepted']
         and datetime.fromisoformat(previous['finished']) <= datetime.fromisoformat(receipt['started_utc'])
         < datetime.fromisoformat(receipt['finished_utc']), 'unverified refusal or timing')
    owners = read(ev/'owners-initial.json')
    verdict = read(ev/'verdict.json')
    proof = read(ev/'owners-reference.json')
    ref = proof['reference']
    reference = root/'references'/(folder.name+'.json')
    obs = owners['observation']['Ok']
    leader = obs['placement']['leader']
    need(sha(reference) == proof['sha256'] == owners['reference_sha256'] == spec['reference_sha256']
         == verdict['reference_sha256'] and read(reference) == ref
         and owners['boundary'] == 'initial' and not owners['passed'] and not verdict['passed']
         and owners['error'] == verdict['error'] and owners['error'].startswith('different leader slot:')
         and owners['error'] in (data/'harness.stderr.log').read_text('utf8')
         and verdict['attempted_blocks'] == trusted['attempted_blocks'] == 0
         and verdict['planned_blocks'] == trusted['planned_blocks'] == len(spec['order'])
         and not read(ev/'retained-server-marks.json')['rows']
         and ref['leader_slot'] == trusted['planned_leader_slot'] == 2
         and obs['leader_slot'] == trusted['observed_leader_slot'] != ref['leader_slot']
         and ref['roster']['identities'][obs['leader_slot']] == leader['node_id']
         and ref['owners'] == obs['owners'] and len(obs['owners']) == 271
         and owners['adapter_variants'] == [spec['quickack_variant']]*3
         and map_hash(ref['roster'], ref['leader_slot'], obs['owners']) == spec['map_sha256'] == ctl.MAP
         and map_hash(ref['roster'], obs['leader_slot'], obs['owners']) == owners['map_sha256'],
         'initial placement mismatch not established')
    failure = 'initial_leader_slot_expected_%d_observed_%d_before_preload' % (ref['leader_slot'],obs['leader_slot'])
    rec = ctl.record(plan, spec['slot'], expected, technical_failure=failure, origin='archive')
    return rec, dict(slot=spec['slot'], attempt_id=folder.name, status='technical_stop',
                     reason=failure, archive_sha256=expected, export_sha256=transfer['manifest_sha256'],
                     export_files=len(listing), manifest_sha256=sha(ev/'manifest.json'), manifest_files=len(files),
                     expected_leader_slot=ref['leader_slot'], observed_leader_slot=obs['leader_slot'],
                     term=leader['term'], epoch=leader['epoch'], matching_owner_pairs=len(obs['owners']),
                     expected_map_sha256=ctl.MAP, observed_map_sha256=owners['map_sha256'],
                     initial_sha256=sha(ev/'owners-initial.json'), verdict_sha256=sha(ev/'verdict.json'),
                     attempted_blocks=0, measured_gets=0, warmup_gets=0, preload_operations=0,
                     scheduled_blocks=verdict['planned_blocks'], started=receipt['started_utc'],
                     finished=receipt['finished_utc'], previous_finished=previous['finished'],
                     placement_before=True, placement_after=False, host_qdisc_unchanged=True, exit_code=101,
                     record_sha256=ctl.digest(rec), qualification=False)


def positions(work, replay=False):
    """Check the three registrations and accepted prefix, including all misses."""
    auth = read(work/'authority.json')
    need(orchestrate.token(work) == auth, 'unexpected binary or protocol')
    plan = read(work/'full-plan.json')
    bridge.check_plan(plan)
    need(read(work/'forecast.json') == read(work/'calibration.json'), 'forecast mismatch')
    metadata, attempts, signed, index = [], [], [], {}
    outcome = ctl.evaluate(plan, [], {})
    stop = None
    for phase in orchestrate.PHASES:
        root = work/bridge.phase_scope(plan['scope'], phase)
        if not root.is_dir():
            continue
        need(stop is None, 'another phase after stop')
        p, budget, scratch, kw = orchestrate.options(work, auth, phase)
        runner = orchestrate.driver.make_runner(p, phase, budget, scratch, **kw)
        _, meta, registration, _ = runner.checked_plan(work, root.name)
        boundary = read(work/(phase+'-boundary.json'))
        expected = 'calibration-plan.json' if phase == 'calibration' else 'full-plan.json'
        need(read(work/expected) == p and boundary == dict(seal=sha(root/'seal.json'),
             token=sha(work/'authority.json'), launcher=sha(root/'launcher-check.json'),
             plan=sha(work/expected)), 'invalid phase boundary')
        launch = read(root/'launcher-check.json')
        need(launch['launcher_verified'] and launch['effective_emulated_round_trip_ns'] == 199936,
             'unverified launcher')
        metadata.append(dict(phase=phase, scope=root.name, positions=len(registration['attempts']),
                             seal=boundary['seal'], registration=sha(root/'registration.json'),
                             controller=sha(root/'controller.py'), checked=boundary['launcher'],
                             prior=meta['prior_admission_sha256'], clk_tck=launch['clk_tck']))
        paths = {q.name for q in (root/'attempts').iterdir()}
        for spec in registration['attempts']:
            name = spec['attempt_id']
            if name not in paths:
                continue
            paths.remove(name)
            folder = root/'attempts'/name
            short = phase == 'calibration'
            need(short or spec['slot'] == outcome['next_offline_slot'], 'invalid dispatch order')
            if (folder/'failure.log').exists() or not (folder/'witness.json').is_file():
                need(not paths and not short, 'failed calibration or evidence after stop')
                trusted = read(work/'tester/aa-replay-02.json')['stopped']
                rec, stop = initial_stop(folder, spec, plan, trusted, attempts[-1][2])
                signed.append(rec)
                index[name] = stop['record_sha256']
                outcome = ctl.evaluate(plan, signed, index)
                need(outcome['technical_stop'] == name and outcome['next_offline_slot'] is None,
                     'technical refusal did not close the roster')
                break
            result, summary = sequence.extract(folder, spec)
            entry = read(folder/'crosscheck.json')
            need(sha(folder/'crosscheck.json') == read(folder/'witness.json')['sha256'] and
                 entry['summary'] == summary and entry['seal'] == sha(folder/'repeat-seal.json'),
                 'crosscheck or seal changed')
            independent_receipt = entry['independent']
            need(independent_receipt['archive_sha256'] == summary['archive_sha256']
                 and independent_receipt['manifest_sha256'] == result['manifest_sha256']
                 and independent_receipt['cpu'] == summary['cpu_by_process']
                 and entry['identities'] == result['process_identities'] and entry['started'] == result['started_utc']
                 and entry['finished'] == result['finished_utc'], 'archive evidence changed')
            if replay:
                fresh = independent.verify(folder, spec, expected_archive_sha256=summary['archive_sha256'],
                        expected_manifest_sha256=result['manifest_sha256'],
                        expected_export_sha256=result['export_manifest_sha256'],
                        plan=None if short else plan, slot=None if short else spec['slot'])
                need(fresh == independent_receipt, 'independent replay changed')
            if not short:
                signed.append(entry['primary'])
                index[name] = independent_receipt['record_sha256']
                outcome = ctl.evaluate(plan, signed, index)
                need(read(folder/'decision.json') == outcome, 'changed sequential decision')
            attempts.append((folder, spec, entry, result, launch['clk_tck']))
        need(not paths, 'unregistered attempt')
        if phase == 'calibration':
            need(orchestrate.forecast([t[2] for t in attempts], auth) == read(work/'calibration.json'),
                 'calibration does not support full plan')
    orchestrate.check_history([t[2] for t in attempts])
    if stop is None:
        phase, _, _, actual = orchestrate.history(work, auth)
        need(actual == outcome, 'history decision differs')
    return metadata, attempts, signed, index, outcome, stop


def render(work, out, replay=False):
    metadata, attempts, signed, index, outcome, stop = positions(work, replay)
    out.mkdir(exist_ok=False)
    put(out/'registrations.json', metadata)
    put(out/'records.json', signed)
    put(out/'independent-index.json', index)
    put(out/'decision.json', outcome)
    if stop:
        put(out/'partial.json', stop)
    rows, arms, checks, blocks, effects, drift = [], [], [], [], [], []
    previous = None
    for folder, spec, entry, result, hz in attempts:
        name = spec['attempt_id']
        s, alt = entry['summary'], entry['independent']
        start, end = map(datetime.fromisoformat, (entry['started'], entry['finished']))
        short = spec['stage'] == 'calibration'
        common = dict(phase=spec['stage'], slot=spec['slot'], name=name,
                      mode=spec['arm_a']['generator'], policy=spec['quickack_variant'],
                      round=spec['replicate'], order=spec['order'])
        status = 'technical_pass' if short else outcome['attempts'][spec['slot']]['status']
        rows.append(dict(**common, status=status, started=entry['started'], finished=entry['finished'],
                         seconds=(end-start).total_seconds(),
                         gap_seconds=(start-previous).total_seconds() if previous else None,
                         measured=s['measured'], warmup=s['warmup'], min_witnesses=min(s['block_probes']),
                         min_free_bytes=result['storage']['minimum_ext4_free_bytes'],
                         max_ext4_bytes=result['storage']['maximum_ext4_consumed_bytes'],
                         archive_sha256=s['archive_sha256'], transfer_sha256=alt['export_sha256'],
                         manifest_sha256=alt['manifest_sha256'], analysis_sha256=s['analysis_sha256'],
                         crosscheck_sha256=sha(folder/'crosscheck.json')))
        previous = end
        for arm in 'AB':
            selected = []
            for block, window in enumerate(result['blocks']):
                if window['arm'] != arm:
                    continue
                m = window['measurement']
                span = m['window_ns']+m['drain_ns']
                need(m['completed_in_window'] + m['completed_in_drain'] == m['planned'] and
                     all(v['cpu_clock_ticks_per_sec'] == hz and not v['cpu_censored']
                         for v in m['cpu']['combined']), 'missing completion or CPU accounting')
                b = dict(**common, arm=arm, block=block, n=m['planned'], window_ns=m['window_ns'],
                         drain_ns=m['drain_ns'], completed_in_drain=m['completed_in_drain'],
                         completed_per_s=m['planned']*1e9/span,
                         issued_per_s=result['prime_blocks'][block]['issued_per_second'],
                         peak_active=result['prime_blocks'][block]['peak_active'],
                         witnesses=s['block_probes'][block])
                blocks.append(b)
                selected.append(b)
            n = sum(b['n'] for b in selected)
            counts = alt['rank_denominators'][arm]
            need(n == counts['all'] and 2*n == s['measured'] and sum(s['cpu_by_process'][arm].values())
                 == s['cpu_ticks'][arm], 'denominator or ticks differ')
            spans = sum(b['window_ns'] + b['drain_ns'] for b in selected)
            rare = (alt['rare'] or {}).get(arm, {})
            arms.append(dict(**common, arm=arm, n=n, n_f0=counts['follower_slot_0'],
                             n_f1=counts['follower_slot_1'], n_leader=n-counts['follower_slot_0']-counts['follower_slot_1'],
                             **{f'{pop}_{clock}_ns':v for pop, clocks in alt['ranks'][arm].items()
                                for clock,v in clocks.items()}, **{k:rare.get(k) for k in sorted(ctl.RARE)},
                             combined_ticks=s['cpu_ticks'][arm], hz=hz,
                             cpu_ns_per_get=s['cpu_ticks'][arm]*1e9/(hz*n),
                             **{f'{role}_cpu_ns_per_get':v*1e9/(hz*n)
                                for role,v in sorted(s['cpu_by_process'][arm].items())},
                             completed_per_s=n*1e9/spans, peak_active=max(b['peak_active'] for b in selected),
                             completed_in_drain=sum(b['completed_in_drain'] for b in selected),
                             max_drain_ns=max(b['drain_ns'] for b in selected)))
        if spec['stage'] == 'aa':
            for metric, item in outcome['attempts'][spec['slot']]['p99'].items():
                a, b = item['baseline_ns'], item['candidate_ns']
                checks.append(dict(**common, metric=metric, a_ns=a, b_ns=b,
                                   delta_ns=b-a, relative_pct=100*(b-a)/a,
                                   accepted=item['within_5_percent']))
    for effect in outcome['effects']:
        for arm, metrics in effect['p99'].items():
            for metric, v in metrics.items():
                a, b = v['baseline_ns'], v['candidate_ns']
                effects.append(dict(mode=effect['mode'], order=effect['order'], round=effect['replicate'],
                                    arm=arm, metric=metric, b_ns=a, e_ns=b, delta_ns=b-a, relative_pct=100*(b-a)/a))
    for x in effects:
        if x['round'] != 1:
            continue
        for y in effects:
            if y['round'] == 2 and all(x[key] == y[key] for key in ('mode','arm','metric')):
                drift.append(dict(mode=x['mode'], arm=x['arm'], metric=x['metric'],
                                  b_drift_ns=y['b_ns']-x['b_ns'], e_drift_ns=y['e_ns']-x['e_ns'],
                                  effect_drift_ns=y['delta_ns']-x['delta_ns']))
    for name, table in [('positions',rows),('arms',arms),('blocks',blocks),('aa',checks),
                        ('effects',effects),('drift',drift)]:
        dump(out/(name+'.csv'),table)
    dump(out/'roster.csv',[{key:item.get(key) for key in ('slot','attempt_id','phase','mode','policy','replicate',
                                                      'order','status','reason','archive_sha256')}
                           for item in outcome['attempts']])
    print('positions',len(rows),'arms',len(arms),'metrics',len(checks),'effects',len(effects),
          outcome['aa'],outcome['comparison_complete'],'stop',outcome['technical_stop'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('work', type=Path)
    parser.add_argument('out', type=Path)
    parser.add_argument('--replay', action='store_true', help='also read each original archive again')
    args = parser.parse_args()
    render(args.work.resolve(), args.out, args.replay)
