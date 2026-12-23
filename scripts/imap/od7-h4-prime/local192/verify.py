"""Run from the root of the extracted §192 evidence or from a checkout. Only offline reads."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile

D=Path('target/od7-pipeline-075/section-192')
P=Path('scripts/imap/od7-h4-prime/local192')


def check(ok, what):
    if not ok:
        raise ValueError(what)


def read(path):
    return json.loads(path.read_bytes())


def run(*args):
    return subprocess.check_output([sys.executable,'-B',*map(str,args)])


def verify():
    for path in [D/'c1/C1-CONTENTS.sha256',D/'d1/D1-192-CONTENTS.sha256']:
        lines=path.read_text().splitlines()
        for line in lines:
            p=Path(line[66:])
            check(not p.is_absolute() and '..' not in p.parts and hashlib.sha256(
                p.read_bytes()).hexdigest()==line[:64],line[66:])
        print(path.name,len(lines),flush=True)
    old=D.with_name('section-190')
    latest=D.with_name('section-191')
    for folder,ids in [(old,[7]),(latest,[*range(1,16),17,18])]:
        for i in ids:
            target=folder/'unpacked'/f'{i:02}'
            if not target.exists():
                with tarfile.open(folder/f'attempt-{i:02}.tar.gz') as z:
                    check(all(m.isfile() or m.isdir() for m in z),'unsafe member')
                    target.mkdir(parents=True)
                    z.extractall(target,filter='data')
    check(json.loads(run(P/'c1_timeline.py',latest,old))==read(D/'c1/timeline-01.json'),'C1 replay')
    check(json.loads(run(P/'runtime.py'))==read(D/'runtime.json'),'task replay')
    print('C1 and task samples OK',flush=True)
    check(json.loads(run(P/'d1_backlog.py'))==read(D/'d1/backlog-02.json'),'D1 replay')
    print('D1 replay OK',flush=True)
    with tempfile.TemporaryDirectory() as tmp:
        out=Path(tmp)/'recheck'
        run(P/'h6_tail.py',out)
        for file in ('report.json','rows.csv.gz'):
            check((out/file).read_bytes()==(D/'h6/run-03'/file).read_bytes(),file)
    check(json.loads(run(P/'h6_medians.py'))==read(D/'h6/median.json'),'medians')
    print('H6 replay OK',flush=True)


if __name__=='__main__':
    verify()
