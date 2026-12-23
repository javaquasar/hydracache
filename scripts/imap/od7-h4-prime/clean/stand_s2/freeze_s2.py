"""Freeze and verify only the S2 stand diagnostic on the historical plain source."""
import gzip
import io
import sys
import tarfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import bridge
import controller as ctl
from s2 import install

h = bridge.base.c.parent
need, sha, read = ctl.need, ctl.file_sha, ctl._read
LABEL = 's2-175c'
ORIGINAL = '6a910d4602d84084963fb31b549f3bc3ea974a9c0469a2e9e02fae653af21734'
S2 = 'od7-s2.json'
EXT = 'od7-stand-s2.json'
DELTA = {install.A, install.F, install.H, install.G, *install.NEW}
REGIONS = {
    install.A: ('    let expected_value_sha256 = crate::sha256_hex(&planned::payload(SEED, PAYLOAD_BYTES, 0));',
                'pub(crate) async fn run() {', '45d2d5dd9739595d799479115b49333ec0097dc58e7a8478233b2365d920daba'),
    install.G: ('fn spawn_admission_drive(', None, '4bcd55f78cdbbc992b380e5d8e0aa94adbe7a621ffe098518d6945fdba5cf5bf')
}


def proof(p):
    need(h.digest((p/S2).read_text('utf8').encode()) == ORIGINAL, 'wrong §175b overlay')
    return dict(profile=LABEL, s2_sha256=sha(p/S2), stand_sha256=sha(p/EXT),
                overlay_installer=sha(HERE/'overlay.py'), freezer=sha(Path(__file__)),
                measured_regions={n: rec[2] for n, rec in REGIONS.items()})


def validate(out, lock):
    old = read(out/'parent-lock.json')
    need(sha(out/'parent-lock.json') == lock['parent_source_lock_sha256'] == install.LOCK and
         lock['purpose'] == 'final' and lock['base'] == old['base'] == h.BASE and
         lock['diagnostic'] == proof(out) and sha(out/'source.tar.gz') == lock['archive_sha256'],
         'unexpected clean source or receipt')
    files = lock['files']
    need(len(files) == 1040 and files.keys() == old['files'].keys() | set(install.NEW)
         and {n for n, r in files.items() if old['files'].get(n) != r} == DELTA
         and set(lock['overlays']) == DELTA | set(old['overlays']), 'source delta outside S2')
    ext = read(out/EXT)
    need(ext['base_receipt_sha256'] == sha(out/S2) and ext['source_lock_sha256'] == install.LOCK
         and ext['files'] == {n: files[n]['sha256'] for n in (install.A, install.H, install.NEW[1])}
         and ext['tools'] == {n: sha(HERE/n) for n in ('overlay.py', 'evidence.rs')}, 'changed S2 stand input')
    for n in (install.G, install.NEW[0], install.F):
        need(files[n]['sha256'] == read(out/S2)['files'][n], 'changed S2 gate or owner logic')
    need(sha(out/'source-lock.json') == h.digest(h.json_bytes(lock)), 'noncanonical source lock')


def freeze(work, parent):
    src = (work/'staging/src').resolve(strict=True)
    out = work/('source-'+LABEL)
    need(sha(parent/'source-lock.json') == install.LOCK, 'wrong source-lock input')
    old = read(parent/'source-lock.json')
    need(sha(parent/'source.tar.gz') == old['archive_sha256'], 'wrong source bundle')
    proof(src)
    names = {p.relative_to(src).as_posix() for p in src.rglob('*') if p.is_file()}
    need(names == old['files'].keys() | set(install.NEW) | {S2, EXT}, 'source listing changed')
    names -= {S2, EXT}
    h.portable_listing(names)
    out.mkdir()
    for path in (S2, EXT):
        h.create_file(out/path, (src/path).read_bytes())
    h.create_file(out/'parent-lock.json', (parent/'source-lock.json').read_bytes())
    files = {}
    with (out/'source.tar.gz').open('xb') as stream, gzip.GzipFile(fileobj=stream, mode='wb',mtime=0) as zipped, \
            tarfile.open(fileobj=zipped, mode='w|') as writer:
        for name in sorted(names):
            p = src/name
            need(p.resolve(strict=True) == p and p.stat().st_nlink == 1 and h.source_name(name), 'noncanonical source')
            raw = p.read_bytes()
            need(not h.PEM.search(raw) and not h.INLINE_SECRET.search(raw), 'unapproved source content')
            if name in REGIONS:
                begin, end, digest = REGIONS[name]
                i = raw.index(begin.encode())
                part = raw[i:raw.index(end.encode(), i) if end else None]
                need(h.digest(part) == digest, 'measurement region changed: '+name)
            item = tarfile.TarInfo(name)
            item.mode = old['files'].get(name, {'mode':0o644})['mode']
            item.size = len(raw)
            files[name] = dict(mode=item.mode, bytes=item.size, sha256=h.digest(raw))
            writer.addfile(item, io.BytesIO(raw))
    need(sum(f['bytes'] for f in files.values()) <= h.MAX_SOURCE, 'source over budget')
    lock = dict(schema_version=1, base=h.BASE, purpose='final',
                overlays=sorted(DELTA | set(old['overlays'])), files=files,
                archive_sha256=sha(out/'source.tar.gz'), parent_source_lock_sha256=install.LOCK,
                diagnostic=proof(out))
    h.create_file(out/'source-lock.json', h.json_bytes(lock))
    validate(out, lock)
    print('sealed',len(files),'files',sha(out/'source-lock.json'),lock['archive_sha256'])


def check_build(work, profile='plain', label=LABEL):
    need(profile == 'plain' and label == LABEL, 'unexpected S2 build')
    build, source, digest = bridge.base.c.check.verify_build(work/('transfer-'+LABEL)/'data')
    out = work/('source-'+LABEL)
    validate(out,source)
    need(source == read(out/'source-lock.json') and
         build['source_lock_sha256'] == sha(out/'source-lock.json') and
         build['session'] == (work/'session.txt').read_text().strip() and
         build == read(work/('build-'+LABEL)/'build-receipt.json'), 'build not from this registration')
    return build, digest
