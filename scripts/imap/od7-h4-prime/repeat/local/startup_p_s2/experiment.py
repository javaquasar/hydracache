"""Register and run only local startup controls. Completed and refused starts are never replaced."""
import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile


HERE = Path(__file__).resolve().parent
LOCAL = HERE.parent
REPO = HERE.parents[5]
PROTOCOL = REPO/'docs/testing/imap/0.75/od7-local-175a/PROTOCOL.md'
PIN = '061a3a4cecd9aebcec76df31393af21230acf30e7ef0a2bcada3104811d49914'
MAP = '710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77'


def need(valid, message):
    if not valid:
        raise ValueError(message)


def sha(path):
    with path.open('rb') as stream:
        return sha256(stream.read()).hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def save(path, value):
    with path.open('x',encoding='utf8',newline='\n') as stream:
        json.dump(value,stream,indent=2,sort_keys=True,allow_nan=False)
        stream.write('\n')


def cases(binary):
    result = []
    for pair, slot in enumerate((None,0,1,2,2,1,0,None,None,None),1):
        for mode in (('p','s2') if pair%2 else ('s2','p')):
            result.append(dict(**binary, pair=pair, position=mode, record=pair<=8, term_control=False,
                               tag=f'u{len(result)+1:02}-{mode}',
                               delays_ms=[400 if j==slot else 0 for j in range(3)],
                               omit_member=None, omit_tick=None))
    for member,tick in ((0,None),(None,1)):
        result.append(dict(**binary, pair=None, position='s2', record=True, term_control=False,
                           tag=f'u{len(result)+1:02}-s2', delays_ms=[0]*3,
                           omit_member=member, omit_tick=tick))
    return result


def pins(d, variant):
    need(sha(PROTOCOL)==PIN, 'changed protocol')
    prior = d.parent/'section-175'
    refs = [d.parent/'section-161/rplain-01-p/references/plain-e-linux-both-1-p.json',
            prior/'clean-175-aa/references/aa-b-c1-2.json']
    a,b=map(read,refs)
    need(a['leader_slot']==b['leader_slot']==2 and a['map_sha256']==b['map_sha256']==MAP
         and a['owners']==b['owners'] and len(a['owners'])==271 and a['roster']==b['roster'],
         'different historical owner roster')
    meta=read(d/(variant+'-receipt.json'))
    need(meta['installer_sha256']==sha(HERE/'install.py') and meta['no_workload']
         and meta['source_lock_sha256']==sha(prior/'source-plain-175/source-lock.json')
         and meta['source_archive_sha256']==sha(prior/'source-plain-175/source.tar.gz')
         and all(sha(LOCAL/f)==h for f,h in meta['dependencies'].items()),
         'unverified overlay or sources')
    files = [HERE/'runner.py',HERE/'install.py',Path(__file__).resolve(),LOCAL/'run.py',PROTOCOL,
             d/(variant+'-overlay.tar.gz'), d/(variant+'-receipt.json'),d/(variant+'-build.json'),
             d/(variant+'-binaries.tar.gz'),d/'coordinator/readiness-01.log',*refs]
    return {f.relative_to(REPO).as_posix():sha(f) for f in files}


def binaries(w, d, variant):
    root = w/variant
    names = dict(harness=Path((root/'test-path').read_text().strip()),
                 server=root/'target/release/hydracache-server')
    need(all(p.resolve(strict=True)==p and p.is_relative_to(root/'target/release') for p in names.values()),
         'wrong binary location')
    info=read(d/(variant+'-build.json'))
    with tarfile.open(d/(variant+'-binaries.tar.gz')) as bundle:
        need(sorted(bundle.getnames())==sorted(names), 'wrong binary set')
        for label,p in names.items():
            need(info[label+'_sha256']==sha(p)==sha256(bundle.extractfile(label).read()).hexdigest(),
                 'different executables')
    need(info['build']==variant and info['overlay_sha256']==sha(d/(variant+'-overlay.tar.gz')),
         'wrong build')
    return info


def command(spec):
    cmd=[sys.executable,'-B',str(HERE/'runner.py'),'--family','startup','--shape','startup',
         '--mask','off','--build',spec['build'],'--tag',spec['tag'],
         '--delays',','.join(str(n) for n in spec['delays_ms'])]
    if spec['position']=='s2':
        cmd.append('--barrier')
    if not spec['record']:
        cmd.append('--no-record')
    if spec['omit_member'] is not None:
        cmd.append('--omit-member')
    if spec['omit_tick'] is not None:
        cmd.append('--omit-tick')
    return cmd


def inspect(d, spec, reg):
    tag=spec['tag']
    path=d/'runs'/(tag+'.tar.gz')
    side=read(path.with_name(tag+'.json'))
    need(sha(path)==side['sha256'] and path.stat().st_size==side['bytes'],'archive hash')
    with tarfile.open(path) as raw:
        items=raw.getmembers()
        need(len(items)==side['files']==len(set(m.name for m in items)) and
             all(m.isfile() and m.size<16*1024**2 for m in items), 'archive entries')
        data={m.name:raw.extractfile(m).read() for m in items}
    entries=data.pop('SHA256SUMS').decode().splitlines()
    need(len(entries)==len(data) and {e[66:]:e[:64] for e in entries}==
         {name:sha256(body).hexdigest() for name,body in data.items()}, 'manifest')
    receipt=json.loads(data['receipt.json'])
    need(receipt==side['receipt'] and receipt['registration_exit']==0 and
         receipt['runner_sha256']==reg['runner_sha256']==sha256(data['runner.py.txt']).hexdigest()
         and all(receipt[key]==spec[key] for key in ('tag','record','build','harness_sha256',
                   'server_sha256','overlay_sha256')) and not receipt['qualification']
         and receipt['family']==receipt['shape']=='startup' and receipt['mask']=='off'
         and receipt['barrier']==(spec['position']=='s2') and receipt['min_space']>=reg['floor'],
         'receipt identity')
    need(receipt['native_exit']==0 and receipt['exit_code']==0 or
         receipt['native_exit']==101 and receipt['exit_code']==1 and receipt['issue']=='fixture refused',
         'technical process failure')
    launch=json.loads(data['launch.json'])['env']
    need(launch['HC_OD7_LOCAL_STARTUP_ONLY']=='1' and launch['HC_OD7_LOCAL_STARTUP_RECORD']==str(int(spec['record']))
         and (launch.get('HC_OD7_LOCAL_STARTUP_BARRIER')=='1')==(spec['position']=='s2')
         and launch['HC_OD7_REPEAT_OBSERVATION']=='off' and launch['HC_OD7_LOCAL_162']=='local_loopback',
         'wrong environment')
    need(not any('preload' in n or n.startswith('evidence/block-') or n=='evidence/run.json' for n in data),
         'unexpected data activity')
    if 'evidence/verdict.json' in data:
        result=json.loads(data['evidence/verdict.json'])
        need(result['attempted_blocks']==0 and result['passed']==(receipt['native_exit']==0),
             'unexpected fixture verdict')
    else:
        need(spec['omit_member']==0 and receipt['native_exit']==101, 'missing native verdict')
    if not receipt['exit_code']:
        zero=json.loads(data['evidence/startup-only.json'])
        need(zero['preload_operations']==zero['warmup_gets']==zero['planned_gets']==0,'workload requested')
    return dict(tag=tag,sha256=side['sha256'],exit_code=receipt['exit_code'],started=receipt['started'],
                finished=receipt['finished'],native_exit=receipt['native_exit'],files=side['files'])


def launch(w,d,variant,reg):
    root=d/'runs'
    need(not root.exists() and not (w/'work').exists(), 'do not resume a registration')
    registration=sha(d/'registration.json')
    need(read(d/'seal.json')=={'registration_sha256':registration} and not reg['qualification']
         and reg['pins']==pins(d,variant) and reg['startup_cases']==cases(binaries(w,d,variant)),
         'unsealed positions')
    progress=[]
    for spec in reg['startup_cases']:
        need(sha(d/'registration.json')==registration and sha(HERE/'runner.py')==reg['runner_sha256']
             and not (root/(spec['tag']+'.json')).exists(), 'changed registration or reused start')
        need(min(shutil.disk_usage(path).free for path in (w,d)) > reg['floor'] + 2**31,'insufficient space')
        print('start',spec['tag'],spec['delays_ms'],'record',spec['record'],flush=True)
        status=subprocess.run(command(spec),check=False)
        proof=inspect(d,spec,reg)
        need(proof['exit_code']==status.returncode and (not progress or
             datetime.fromisoformat(proof['started'])>=datetime.fromisoformat(progress[-1]['finished'])),
             'chronology or launcher status')
        progress.append(proof)
        save(d/'dispatch'/(spec['tag']+'.json'),proof)
    save(d/'complete.json',dict(registration_sha256=registration,starts=progress,qualification=False))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=['register','run'])
    parser.add_argument('variant')
    args=parser.parse_args()
    w,d=(Path(os.environ[key]).resolve(strict=True) for key in ('W','D'))
    v=args.variant
    need(sys.platform=='linux' and os.getuid()!=0 and set(range(8))<=os.sched_getaffinity(0) and
         (w/'owned-175a').read_text().strip()=='hc175a-20261217' and d==REPO/'target/od7-pipeline-075/section-175a'
         and v in ('diag01','diag02','diag03'), 'wrong local workspace')
    if args.action=='register':
        info=binaries(w,d,v)
        reg=dict(registered=datetime.now(timezone.utc).isoformat(),qualification=False,workload=False,
                 protocol_sha256=PIN,runner_sha256=sha(HERE/'runner.py'),pins=pins(d,v),
                 scope='local_loopback',floor=64*2**20,replacement=False,map_sha256=MAP,startup_cases=cases(info))
        (d/'dispatch').mkdir()
        save(d/'registration.json',reg)
        save(d/'seal.json',dict(registration_sha256=sha(d/'registration.json')))
        print('registered',len(reg['startup_cases']),sha(d/'registration.json'))
    else:
        launch(w,d,v,read(d/'registration.json'))


if __name__=='__main__':
    main()
