"""Replay the preserved local observations. Exit success attests replay, never admission."""
import json
from pathlib import Path
import sys
import hashlib
import aa
import disk
import dispersion
import attribution
import replay
from i5_common import need


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify(d):
    def compare(path, result):
        need(replay.grid.read(d / path) == json.loads(json.dumps(result, allow_nan=False)), 'different result ' + path)
    cases = ['hold', 'hold', 'disk', 'baseline', 'write', 'failed', 'aa']
    counts = {}
    for i, mode in enumerate(cases, 1):
        name = f'{i:02}'
        src = d / 'unpacked' / name
        manifest = d / f'attempt-{name}.sha256'
        replay.verify_manifest(src, manifest)
        counts[name] = len(manifest.read_text().splitlines())
        build = ['before-03', 'before-04', 'before-04', 'before-04', 'before-04', 'before-05', 'final'][i-1]
        binaries = d / ('binary-' + build)
        lines = (src / 'build.txt').read_text().splitlines()
        need(len(lines) == 2 and {Path(x[66:]).name for x in lines} == {p.name for p in binaries.iterdir()}
             and all(sha(binaries / Path(x[66:]).name) == x[:64] for x in lines), 'binaries')
        need((src / 'exit').read_text().strip() == ('101' if mode == 'failed' else '0'), 'exit')
        if mode == 'failed':
            need(not list(src.rglob('phase.json')), 'unexpected phase in failed setup')
            continue
        if mode == 'aa':
            result = aa.check(src, replay.grid.read(d / 'aa-design.json'))
        else:
            result = replay.analyze(src, mode)
        compare('checked-' + name + '.json', result)
        if mode in ('baseline', 'write'):
            compare('attr-' + name + '.json', attribution.summarize(src))
        replay.verify_manifest(src, manifest)
    compare('disk.json', disk.verify(d))
    compare('dispersion.json', dispersion.summarize(d))
    entries = (d / 'd1/D1-CONTENTS.sha256').read_text().splitlines()
    need(len(entries) == len({row[66:] for row in entries}) == 648, 'D1 inventory')
    for row in entries:
        path = Path(row[66:])
        need(not path.is_absolute() and '..' not in path.parts and
             path.parts[0] in ('target', 'scripts') and sha(path) == row[:64], 'D1 ' + str(path))
    control = replay.grid.read(d / 'checked-07.json')
    return dict(replayed=True, manifest_counts=counts, d1_files=len(entries),
                pairs_passed=sum(x['passed'] for x in control['pairs']),
                off_on_allowed=control['passed'], release_eligible=False)


if __name__ == '__main__':
    print(json.dumps(verify(Path(sys.argv[1])), indent=2))
