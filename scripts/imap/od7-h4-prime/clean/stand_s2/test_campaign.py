"""Offline export round trip, registration and interruption controls. Never start a process here."""
from contextlib import redirect_stdout
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parent))
from stand_s2 import campaign_s2 as run, adapter as ad
from stand_s2.adapter import bridge, ctl, read, sha, put

OLD = ctl.ROOT/'target/od7-pipeline-075/section-175'
BUILD = OLD/'build-plain-175/build-receipt.json'
TEMP = OLD.with_name('section-175c')/'coordinator'
PLAN = None


def controller():
    global PLAN
    PLAN = ctl.make_plan(run.SCOPE,sha(bridge.PROTOCOL),sha(BUILD),bridge.pins())
    raw, _ = bridge.compose(PLAN,'calibration',run.campaign.SHORT,run.campaign.SCRATCH)
    return ad.module('_offline_s2',HERE/'adapter.py',raw)


def synthesize(data, hx):
    """Use one historical control with synthetic S2 documents, for parser tests only."""
    t = read(data/'evidence/placement-threads-admission.json')
    members = []
    for m in t['members']:
        start, = [v['start_ticks']['Ok'] for v in m['tasks']['Ok'] if v['tid'] == m['pid']]
        members.append(dict(slot=m['slot'],pid=m['pid'],start=start))
    nonce = 'b'*32
    parent = t['harness_pid']
    roster = dict(parent=parent,id=nonce,members=members)
    proofs = {name:dict(m,parent=parent,id=nonce) for m in members
              for name in (f"ready-{m['slot']}.json",f"release-tick-{m['slot']}.json")}
    proofs['release-campaign-2.json'] = proofs['ready-2.json']
    for prefix in ('s2','stand-s2/gate'):
        (data/prefix).mkdir(parents=True)
        for key,value in {'roster.json':roster,**proofs}.items():
            put(data/prefix/key,value)
    for i in range(3):
        (data/f'stand-s2/member-{i}.log').write_bytes(b'')
    (data/'stand-s2/boundaries').mkdir()
    for i,(name,slot) in enumerate(ad.witness.BOUNDARIES.items()):
        ts = 100 if name=='finished' else i*10+1
        put(data/f'stand-s2/boundaries/{name}.json',
            dict(boundary=name,schema_version=1,parent_pid=parent,target_slot=slot,
                 observed_before_mono_ns=ts, observed_after_mono_ns=ts+1,buffered_event_time='unknown',
                 members=[dict(slot=m['slot'],pid=None if name=='start' else m['pid'],
                               visible_bytes=None if name=='start' else 0) for m in members]))
    native = data/'evidence/s2-admission.json'
    put(native,dict(roster=roster,proofs=proofs,order=[2,0,1],profile='clean-s2'))
    f = data/'evidence/manifest.json'
    old = sha(f)
    manifest = read(f)
    manifest['files']['s2-admission.json'] = sha(native)
    f.write_bytes(hx.json_bytes(manifest))
    stdout = data/'harness.stdout.log'
    stdout.write_bytes(stdout.read_bytes().replace(old.encode(),sha(f).encode()))
    method = data/'harness-command.json'
    command = read(method)
    command['argv'].insert(-6,'HC_OD7_STAND_S2_DIR='+read(data/'config.json')['evidence_dir'].removesuffix('evidence')+'stand-s2')
    method.write_bytes(hx.json_bytes(command))


class StandTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEMP))).resolve()
        self.hx = controller()

    def test_allowed(self):
        for name in ad.EXTRA:
            self.assertTrue(self.hx.export_allowed('attempts',name),name)
            self.assertFalse(self.hx.export_allowed('builds',name),name)
        for name in ('stand-s2/gate/other.json','stand-s2/member-3.log','s2/roster.incoming',
                     'stand-s2/member-1.key','stand-s2/other','tmp/member-1.log','s2/release-campaign-1.json'):
            self.assertFalse(self.hx.export_allowed('attempts',name),name)

    def test_input_positions(self):
        verified = bridge.verify_bridge(PLAN,read(BUILD))
        self.assertEqual([4,16,8],[v['input_rows'] for v in verified['phases'].values()])
        self.assertEqual(168,sum(v['mutations_rejected'] for v in verified['phases'].values()))

    def test_roundtrip(self):
        hx = self.hx
        old = OLD/'clean-175-cal'
        name = 'calibration-b-linux'
        original = old/'attempts'/name/'archive/data'
        identity = {k:v for k,v in read(original/'export-receipt.json').items() if k not in ('files','schema_version')}
        source = self.root/'synth'
        source.mkdir()
        for path in original.rglob('*'):
            if path.is_file() and path.name != 'export-receipt.json':
                dest = source/path.relative_to(original)
                dest.parent.mkdir(parents=True,exist_ok=True)
                dest.write_bytes(path.read_bytes())
        synthesize(source,hx)
        hx.export_identity = lambda request: (None,source)
        archive = self.root/name/'archive'
        archive.mkdir(parents=True)
        path = archive/'evidence.tar.gz'
        with path.open('xb') as stream,redirect_stdout(SimpleNamespace(buffer=stream)):
            hx.export(identity)
        checked = hx.verify_export(path,archive/'data',identity)
        put(archive/'verified-transfer.json',dict(**identity,**checked,utc=hx.utc()))
        self.assertEqual(ad.check_s2(archive.parent)['result'],'PASS')
        spec = read(original/'attempt-receipt.json')['attempt']
        reader = bridge.clean_modules()[0]
        rep = reader.verify_attempt(old/'references'/(name+'.json'),spec,spec['stage'],archive,read(BUILD))
        self.assertEqual(rep['status'],'verified')
        (archive/'data/s2/ready-1.json').write_bytes(b'{}')
        with self.assertRaises(ValueError):
            ad.check_s2(archive.parent)

    def fail_closed(self, error):
        folder = self.root/'attempt'
        folder.mkdir()
        spec = dict(attempt_id='one')
        put(self.root/'authority.json',dict(qualification=False))
        def fail():
            (folder/'partial').write_bytes(b'first')
            raise error
        with self.assertRaises(type(error)):
            run.issue(self.root,spec,folder,fail)
        record = self.root/'issued/one'
        self.assertEqual(read(record/'failure.json')['error'],type(error).__name__)
        self.assertEqual((folder/'partial').read_bytes(),b'first')
        self.assertFalse((record/'closed.json').exists())
        with self.assertRaises(FileExistsError):
            run.issue(self.root,spec,folder,lambda: self.fail('double dispatch'))

    def test_cancel(self):
        self.fail_closed(KeyboardInterrupt())

    def test_lost_archive(self):
        self.fail_closed(OSError('archive generation failed'))


if __name__ == '__main__':
    unittest.main()
