"""Run §175 serially. Never replace an attempt or advance past an incomplete receipt."""
import argparse
import sys
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import bridge
import controller as ctl
import archive_reader
import freeze_repeat
import sequence
from stand import driver, independent

need, read, put, sha = ctl.need, ctl._read, ctl._write, ctl.file_sha
SCOPE = 'clean-175'
CAL, AA, BE = PHASES = ('calibration', 'aa', 'policy_comparison')
FRESH = '0f9bf64f133c9070bfeb4512114caf49484d4833e7191114319739f0ad71b18c'
SHORT = bridge.base.pc.CALIBRATION_BUDGET
SCRATCH = 512 << 20


def token(work):
    base = read(work / 'coordinator/baseline.json')
    protocol = bridge.PROTOCOL.parent.parent / 'od7-local-175/PROTOCOL.md'
    need(sha(protocol) == FRESH and sha(bridge.PROTOCOL) == base['protocol']
         and base['pins'] == bridge.pins(), 'protocol or source mismatch')
    build, digest = freeze_repeat.check_build(work, 'plain', driver.LABEL)
    need(build == read(work / ('build-' + driver.LABEL) / 'build-receipt.json'), 'build changed')
    return dict(software={p.name: sha(p) for p in (HERE/'driver.py', HERE/'independent.py', Path(__file__))},
                readiness_sha256=sha(work/driver.READY), scheduler_sha256=sha(work/driver.SCHEDULER),
                build_receipt_sha256=digest, protocol_sha256=base['protocol'],
                supplement_sha256=FRESH, qualification=False)


def options(work, auth, phase):
    params = dict(readiness_sha256=auth['readiness_sha256'], scheduler_sha256=auth['scheduler_sha256'])
    budget, scratch = SHORT, SCRATCH
    digest = None
    if phase != CAL:
        f = work/'calibration.json'
        digest = sha(f)
        params['admission'] = f
        budget, scratch = read(f)['budget'], read(f)['scratch']
    plan = ctl.make_plan(SCOPE, auth['protocol_sha256'], auth['build_receipt_sha256'], bridge.pins(), digest)
    bridge.check_plan(plan)
    return plan, budget, scratch, params


def stamp(work, auth, phase):
    plan, budget, scratch, params = options(work, auth, phase)
    name = 'calibration-plan.json' if phase == CAL else 'full-plan.json'
    if phase == BE:
        need(read(work/name) == plan, 'comparison plan differs')
    else:
        put(work/name, plan)
    out = driver.prepare(work, plan, phase, budget, scratch, **params)
    put(work/(phase+'-boundary.json'), dict(seal=sha(out/'seal.json'), token=sha(work/'authority.json'),
                                           launcher=sha(out/'launcher-check.json'), plan=sha(work/name)))


def measurement(folder, spec, plan, build):
    result, summary = sequence.extract(folder, spec)
    short = spec['stage'] == CAL
    independent_result = independent.verify(
        folder, spec, expected_archive_sha256=summary['archive_sha256'],
        expected_manifest_sha256=result['manifest_sha256'],
        expected_export_sha256=result['export_manifest_sha256'],
        plan=None if short else plan, slot=None if short else spec['slot'])
    for arm, pops in independent_result['ranks'].items():
        for pop, clocks in pops.items():
            for clock, value in clocks.items():
                ref = result['six_p99'][pop][clock]
                need(ref[arm.lower() + '_p99_ns'] == value and
                     ref['count_per_arm'] == independent_result['rank_denominators'][arm][pop],
                     'independent rank mismatch')
    need(independent_result['cpu'] == summary['cpu_by_process'], 'CPU counters differ')
    receipt = None
    if not short:
        receipt, _ = archive_reader.archive_record(plan, spec['slot'], folder.parents[1], build,
                                                  spec['reference_sha256'], summary['archive_sha256'])
        need(receipt == independent_result['record'] and
             ctl.digest(receipt) == independent_result['record_sha256'], 'archive index mismatch')
    return dict(independent=independent_result, primary=receipt, summary=summary,
                started=result['started_utc'], finished=result['finished_utc'],
                identities=result['process_identities'], ns=result['private_netns_inode'],
                seal=sha(folder/'repeat-seal.json'))


def forecast(entries, auth):
    need(len(entries) == 4, 'four short controls required')
    sizes = sequence.forecast([row['summary']['peak'] for row in entries])
    predicted = []
    for row in entries:
        cell = row['summary']['cell']
        factor = 32 if '-c1-' in cell else 24
        dt = datetime.fromisoformat(row['finished']) - datetime.fromisoformat(row['started'])
        drain = max(x['drain_ns'] for x in row['independent']['pace'])
        seconds = dt.total_seconds()
        need(seconds > 0 and seconds*factor <= sizes['budget']['max_seconds']
             and 0 <= drain*factor <= sizes['budget']['drain_seconds']*10**9, 'timing forecast exceeds limit')
        predicted.append(dict(cell=cell, seconds=seconds, max_drain_ns=drain, factor=factor,
                              projected_seconds=seconds*factor, projected_drain_ns=drain*factor))
    return dict(**sizes, timing=predicted, admitted=True, qualification=False, observations=ctl.digest(entries),
                controls=[row['summary']['archive_sha256'] for row in entries],
                authority=ctl.digest(auth), protocol_sha256=auth['protocol_sha256'],
                build_receipt_sha256=auth['build_receipt_sha256'])


def check_history(entries):
    previous, seen, archived = None, set(), set()
    for row in entries:
        start, stop = map(datetime.fromisoformat, (row['started'], row['finished']))
        identities = set(map(tuple, row['identities']))
        archive = row['summary']['archive_sha256']
        need(start < stop and (previous is None or start >= previous), 'overlapping attempts')
        need(len(identities) == 4 and not seen.intersection(identities) and archive not in archived,
             'reused process or archive')
        seen.update(identities)
        archived.add(archive)
        previous = stop


def history(work, auth):
    need(auth == token(work), 'stand inputs changed')
    evidence, records, trusted, status = [], [], {}, None
    pending = None
    for phase in PHASES:
        out = work/bridge.phase_scope(SCOPE, phase)
        if not out.exists():
            need(not (work/(phase+'-boundary.json')).exists(), 'missing registered phase')
            if phase == CAL:
                need(not any((work/bridge.phase_scope(SCOPE, p)).exists() for p in (AA, BE)), 'skipped calibration')
                return CAL, None, [], None
            if phase == AA:
                need(not (work/bridge.phase_scope(SCOPE, BE)).exists(), 'skipped aa')
                need(len(evidence) == 4, 'incomplete controls')
                return AA, None, evidence, None
            return (BE if status['next_offline_slot'] is not None else None), None, evidence, status
        need(pending is None, 'registered after unfinished phase')
        if phase != CAL:
            need(forecast(evidence[:4], auth) == read(work/'calibration.json'), 'changed calibration')
        plan, budget, scratch, params = options(work, auth, phase)
        name = 'calibration-plan.json' if phase == CAL else 'full-plan.json'
        need(plan == read(work/name) and read(work/(phase+'-boundary.json')) ==
             dict(seal=sha(out/'seal.json'), token=sha(work/'authority.json'),
                  launcher=sha(out/'launcher-check.json'), plan=sha(work/name)), 'phase receipt mismatch')
        runner = driver.make_runner(plan, phase, budget, scratch, **params)
        _, meta, registration, _ = runner.checked_plan(work, out.name)
        rows = registration['attempts']
        paths = {f.name for f in (out/'attempts').iterdir()}
        i = 0
        if phase != CAL:
            status = ctl.evaluate(plan, records, trusted)
        while True:
            if phase != CAL:
                slot = status['next_offline_slot']
                if slot is None or (phase == AA and slot >= 16):
                    break
                i = slot - (16 if phase == BE else 0)
                need(0 <= i < len(rows) and rows[i]['slot'] == slot, 'wrong phase-local slot')
            elif i == len(rows):
                break
            spec = rows[i]
            name = spec['attempt_id']
            if name not in paths:
                pending = phase, i
                break
            paths.remove(name)
            folder = out/'attempts'/name
            need(not (folder/'failure.log').exists() and (folder/'crosscheck.json').is_file(),
                 'failed or incomplete attempt')
            row = read(folder/'crosscheck.json')
            result, summary = sequence.extract(folder, spec)
            need(row['seal'] == sha(folder/'repeat-seal.json') and row['summary'] == summary
                 and row['started'] == result['started_utc'] and row['finished'] == result['finished_utc']
                 and row['identities'] == result['process_identities']
                 and row['independent']['archive_sha256'] == summary['archive_sha256']
                 and sha(folder/'crosscheck.json') == read(folder/'witness.json')['sha256'],
                 'changed history')
            evidence.append(row)
            check_history(evidence)
            if phase == CAL:
                i += 1
            else:
                records.append(row['primary'])
                trusted[name] = row['independent']['record_sha256']
                status = ctl.evaluate(plan, records, trusted)
                state = status['attempts'][spec['slot']]['status']
                need(state == ('aa_miss' if result['status'] == 'not_admitted' else
                               'passed' if phase == AA else 'measured'), 'conflicting decisions')
        need(not paths, 'unexpected attempts')
        if pending:
            need(not any((work/bridge.phase_scope(SCOPE, p)).exists()
                         for p in PHASES[PHASES.index(phase)+1:]), 'phase issued early')
            return pending[0], pending[1], evidence, status
    return None, None, evidence, status


def main(work, action):
    if action == 'register-cal':
        put(work/'authority.json', token(work))
    auth = read(work/'authority.json')
    phase, index, entries, status = history(work, auth)
    if action == 'inspect':
        print(phase, index, len(entries), status and status['aa'])
        return
    if action.startswith('register-'):
        need(phase == {'register-cal': CAL, 'register-aa': AA, 'register-be': BE}[action]
             and index is None, 'registration not due')
        if phase == AA:
            put(work/'calibration.json', forecast(entries, auth))
        stamp(work, auth, phase)
        print('registered', history(work, auth)[:2], flush=True)
        return
    requested = {'run-cal': CAL, 'run-aa': AA, 'run-be': BE}[action]
    need(phase == requested and index is not None, 'phase not admitted')
    while phase == requested:
        plan, budget, scratch, params = options(work, auth, phase)
        out = work/bridge.phase_scope(SCOPE, phase)
        reg = read(out/'registration.json')
        spec = reg['attempts'][index]
        folder = out/'attempts'/spec['attempt_id']
        driver.run_one(work, plan, phase, budget, scratch, index=index, **params)
        row = measurement(folder, spec, plan, read(out/'plan.json')['build'])
        put(folder/'crosscheck.json', row)
        put(folder/'witness.json', dict(sha256=sha(folder/'crosscheck.json')))
        phase, index, entries, status = history(work, auth)
        print('checked', spec['attempt_id'], row['summary']['status'], row['summary']['archive_sha256'],
              'next', phase, index, flush=True)
        if status:
            put(folder/'decision.json', status)
    if requested == CAL:
        put(work/'forecast.json', forecast(entries, auth))
    if status:
        put(work/(requested+'-outcome.json'), status)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('work', type=Path)
    parser.add_argument('action', choices=['inspect','register-cal','register-aa','register-be',
                                           'run-cal','run-aa','run-be'])
    args = parser.parse_args()
    main(args.work.resolve(), args.action)
