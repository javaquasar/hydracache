"""Serial §175c stand campaign. Only step through the currently admitted prefix."""
import argparse
import datetime
import os
import signal
import sys
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parent))
from stand_s2 import adapter as ad, freeze_s2
from stand_s2.adapter import STAND, bridge, ctl, driver, module, need, read, sha, put

SCOPE = ad.SCOPE
CAL, AA, BE = 'calibration', 'aa', 'policy_comparison'
host = bridge.base.c.parent


def token(work):
    base = read(work/'coordinator/baseline.json')
    need(sha(bridge.PROTOCOL) == base['protocol'] and base['pins'] == ad.original.pins(), 'base input changed')
    need(sha(work/'readiness-01/stdout.jsonl') == read(work/driver.READY)['sha256'], 'readiness changed')
    build, digest = freeze_s2.check_build(work)
    return dict(software=bridge.pins(), readiness_sha256=sha(work/driver.READY),
                scheduler_sha256=sha(work/driver.SCHEDULER), build_receipt_sha256=digest,
                protocol_sha256=base['protocol'], supplement_sha256=ad.FRESH,
                registration_scope=SCOPE, label=driver.LABEL, source_sha256=build['source_lock_sha256'],
                qualification=False)


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def durable(path, value):
    with path.open('xb') as f:
        f.write(host.json_bytes(value))
        f.flush()
        os.fsync(f.fileno())


def issue(work, spec, folder, handler):
    """Mark each position before dispatch. Preserve a lost export or interrupted attempt."""
    key = spec['attempt_id']
    root = work/'issued'
    root.mkdir(exist_ok=True)
    record = root/key
    record.mkdir()
    durable(record/'started.json',dict(spec=spec, utc=now(), authority=sha(work/'authority.json')))
    try:
        handler()
        durable(record/'closed.json',dict(utc=now(),s2=sha(folder/'s2.json'),seal=sha(folder/'repeat-seal.json')))
    except BaseException as ex:
        # Even if the disk is full, the immutable issuance directory already prevents reissue.
        try:
            durable(record/'failure.json',dict(utc=now(),error=type(ex).__name__,reason=str(ex),
                    trace=traceback.format_exc(),transfer=(folder/'archive/verified-transfer.json').is_file(),
                    files=sorted(p.relative_to(folder).as_posix() for p in folder.rglob('*') if p.is_file())))
        except OSError:
            pass
        raise


def send(work, plan, phase, budget, scratch, *, index, **params):
    stage = work/bridge.phase_scope(SCOPE,phase)
    spec = read(stage/'registration.json')['attempts'][index]
    folder = stage/'attempts'/spec['attempt_id']
    issue(work, spec, folder, lambda: driver.run_one(work,plan,phase,budget,scratch,index=index,**params))


def review(work, entries):
    evidence = []
    for row in entries[:4]:
        key = row['summary']['attempt']
        folder = work/bridge.phase_scope(SCOPE,CAL)/'attempts'/key
        raw = read(folder/'s2.json')
        evidence.append(dict(attempt=key, archive=row['summary']['archive_sha256'],
                             s2=sha(folder/'s2.json'), warnings=raw['log_observations']['warning_count']))
    need(len(evidence) == 4, 'four calibrations required')
    return dict(calibrations=evidence, forecast=sha(work/'forecast.json'),authority=sha(work/'authority.json'))


def history(work, auth):
    phase, index, entries, status = history_p(work,auth)
    seen, keys = set(), set()
    for row in entries:
        name = row['summary']['attempt']
        record = work/'issued'/name
        spec = read(record/'started.json')
        folder = work/spec['spec']['scope']/'attempts'/name
        receipt = read(record/'closed.json')
        s2 = read(folder/'s2.json')
        need(not (record/'failure.json').exists() and spec['authority'] == sha(work/'authority.json')
             and spec['spec'] == read(folder/'passport.json')['attempt']
             and receipt['seal'] == row['seal'] and receipt['s2'] == sha(folder/'s2.json')
             and s2['result'] == 'PASS' and s2['archive_sha256'] == row['summary']['archive_sha256']
             and s2['s2_id'] not in seen and name not in keys, 'incomplete or reused S2 evidence')
        keys.add(name)
        seen.add(s2['s2_id'])
    root = work/'issued'
    need(not root.exists() or keys == {x.name for x in root.iterdir()}, 'issued position outside verified history')
    if (work/'full-plan.json').exists():
        check_review(work, entries)
    return phase, index, entries, status


def check_review(work, entries):
    observed = read(work/'calibration-review.json')
    need(observed['accepted'] is True and observed['basis'] == review(work,entries) and
         observed['observations'] and read(work/'forecast.json') == campaign.forecast(entries[:4],read(work/'authority.json')),
         'calibration review missing or invalid')


def stamp(work, auth, phase):
    if phase == AA:
        check_review(work,history(work,auth)[2])
    stamp_p(work,auth,phase)


campaign = module('_stand_s2',STAND/'orchestrate.py',ad.checked(STAND/'orchestrate.py'))
campaign.driver, campaign.bridge, campaign.SCOPE = driver, bridge, SCOPE
campaign.token = token
history_p, stamp_p = campaign.history, campaign.stamp
campaign.history, campaign.stamp = history, stamp
archive_path = HERE.parent/'archive_reader.py'
campaign.archive_reader = module('_s2_archive',archive_path,archive_path.read_text('utf8'))
campaign.archive_reader.bridge = bridge
# Retain the frozen controller's decision logic, directing dispatch through the durable ledger.
run_driver = type(sys)('_s2_issue')
run_driver.__dict__.update(vars(driver))
run_driver.run_one = send
campaign.driver = run_driver


def stopped(signum, frame):
    raise InterruptedError('stand coordinator interrupted '+str(signum))


def main(work, action):
    need(work.name == 'section-175c', 'unexpected S2 output')
    if action == 'register-aa':
        phase, index, entries, _ = history(work,read(work/'authority.json'))
        need(phase == AA and index is None, 'full phase not due')
        check_review(work,entries)
    if action != 'inspect':
        signal.signal(signal.SIGTERM,stopped)
    campaign.main(work,action)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('work',type=Path)
    parser.add_argument('action',choices=['inspect','register-cal','register-aa','register-be','run-cal','run-aa','run-be'])
    opt = parser.parse_args()
    main(opt.work.resolve(),opt.action)
