"""Narrow, hash-bound S2 extensions to the frozen §175 controller and evidence readers."""
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CLEAN = HERE.parent
STAND = CLEAN/'stand'
sys.path.insert(0,str(CLEAN))
import bridge as original
import controller as ctl
from stand_s2 import witness, freeze_s2

need, read, sha, put = ctl.need, ctl._read, ctl.file_sha, ctl._write
once, module = original.base.once, original.base.private_module
PROTOCOL = original.PROTOCOL.parent.parent/'od7-local-175c/PROTOCOL.md'
FRESH = 'eefa500a8f939089cb9f74c7e0b48105f718e20bb36dbf47cbe975ce40081f7a'
SCOPE = freeze_s2.LABEL
GATES = ('roster.json','release-campaign-2.json',*(f'{k}-{s}.json' for s in range(3) for k in ('ready','release-tick')))
EXTRA = sorted({'evidence/s2-admission.json',*(f'stand-s2/member-{i}.log' for i in range(3)),
                *(f'stand-s2/boundaries/{n}.json' for n in witness.BOUNDARIES),
                *(prefix+n for prefix in ('stand-s2/gate/', 's2/') for n in GATES)})
REQUIRED = {'bridge.py':'568c69827be614756f5a28eaf921650867e975c4e0e21b472da8a69daade921d',
            'driver.py':'f80e491e2ed3b999176e56d41b4f5708c5fae7e683d34eacb2063e862cf709bd',
            'orchestrate.py':'9d16317573543c603487a4029142c8fe75632bea1e1fbefa78e997449ed19a12',
            'independent.py':'4d445307433468e13a7c3bbf14de24ff1468e3cfcb658568695b6136efb40394',
            'report.py':'188e260ee305bb855bed923b6b44610af7823544a3eb086a86da98a986137110'}


def checked(path):
    need(sha(path) == REQUIRED[path.name], 'frozen module changed: '+path.name)
    return path.read_text('utf8')


def pins():
    paths = [HERE/n for n in ('adapter.py','campaign_s2.py','freeze_s2.py','overlay.py','evidence.rs','witness.py')]
    paths += [CLEAN/'s2'/n for n in ('install.py','server.py','harness.rs','gate.rs')]
    paths += [CLEAN.parent/'repeat/local/owner_controls.py', PROTOCOL, PROTOCOL.parent.parent/'od7-local-175/PROTOCOL.md']
    paths += [STAND/n for n in REQUIRED if n != 'bridge.py']
    need(sha(PROTOCOL) == FRESH and sha(PROTOCOL.parent.parent/'od7-local-175/PROTOCOL.md') == '0f9bf64f133c9070bfeb4512114caf49484d4833e7191114319739f0ad71b18c',
         'stand registration protocol mismatch')
    return original.pins() | {p.relative_to(ctl.ROOT).as_posix():sha(p) for p in paths}


def add_stand(raw):
    anchor = '        env.extend(f"{k}={v}" for k, v in prime_env(attempt, reference).items())'
    raw = once(raw,anchor,anchor+'\n        env.append("HC_OD7_STAND_S2_DIR=" + str(stage / "stand-s2"))')
    anchor = '    if head == "evidence" and PRIME_EVIDENCE.fullmatch(tail):'
    raw = once(raw,anchor,'    if area == "attempts" and name in '+repr(EXTRA)+':\n        return True\n'+anchor)
    compile(raw,'s2-controller.py','exec')
    return raw


def adapt_readers(reader):
    pair, prime = reader.pair_source, reader.prime_source

    def pair_source(raw):
        anchor = '    require(set(files) == expected_files,'
        insert = '''    expected_files.add("s2-admission.json")
    s2 = get("s2-admission.json")
    require(isolated and fixed and s2["profile"] == "clean-s2" and s2["order"] == [2,0,1]
            and len(s2["roster"]["members"]) == 3 and len(s2["proofs"]) == 7, "missing native S2 proof")
'''
        return once(pair(raw),anchor,insert+anchor)

    def prime_source(raw):
        anchor = '    allowed = set(required) | {'
        return once(prime(raw),anchor,'    required["HC_OD7_STAND_S2_DIR"] = str(attempt / "stand-s2")\n'+anchor)

    reader.pair_source, reader.prime_source = pair_source, prime_source
    reader.private_readers()


# Load separate module instances so historical readers still reject the new evidence format.
bridge = module('_s2_bridge',CLEAN/'bridge.py',checked(CLEAN/'bridge.py'))
bridge.pins = pins
adapt_readers(bridge.clean_modules()[0])
compose_p = bridge.compose


def compose(plan, phase, budget, scratch):
    raw, rows = compose_p(plan,phase,budget,scratch)
    return add_stand(raw), rows


bridge.compose = compose
driver = module('_s2_driver',STAND/'driver.py',checked(STAND/'driver.py'))
driver.LABEL = SCOPE
driver.bridge = bridge
make_runner_p = driver.make_runner


def check_s2(folder):
    result = witness.verify(folder)
    data = folder/'archive/data'
    for name in GATES:
        need(sha(data/'s2'/name) == sha(data/'stand-s2/gate'/name), 'gate differed on export')
    return result


def make_runner(*args, **kwargs):
    runner = make_runner_p(*args,**kwargs)
    prior = runner.audit

    def audit(work, out, build, spec, folder):
        report = prior(work,out,build,spec,folder)
        receipt = check_s2(folder)
        need(receipt['result'] == 'PASS' and receipt['export_sha256'] == report['export_manifest_sha256'],
             'S2 transfer differs')
        put(folder/'s2.json',receipt)
        return report

    runner.audit = audit
    return runner


driver.make_runner = make_runner
