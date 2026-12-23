"""Offline reader for the S2 stand package. No remote invocation or dispatch."""
import argparse
import csv
import json
from pathlib import Path
import sys
import tarfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parent))
from stand_s2 import adapter as ad, campaign_s2 as run
from stand import linux_rows, linux_report, overview

read, sha, need, put = ad.read, ad.sha, ad.need, ad.put


def unpack(work):
    """Expand only the digest-verified members of the distinct transfer archives."""
    paths = [work/('transfer-'+run.SCOPE)]
    for phase in run.campaign.PHASES:
        root = work/ad.bridge.phase_scope(run.SCOPE,phase)
        if root.exists():
            paths.extend(p/'archive' for p in (root/'attempts').iterdir())
    count = 0
    for folder in paths:
        t = read(folder/'verified-transfer.json')
        archive = folder/'evidence.tar.gz'
        need(t['archive_sha256'] == sha(archive), 'archive differs')
        dst = folder/'data'
        with tarfile.open(archive,mode='r:gz') as source:
            names = source.getnames()
            run.host.portable_listing(names)
            need(len(names) == len(set(names)) == t['files_checked']+1 and
                 all(x.isfile() for x in source.getmembers()), 'wrong transfer listing')
            manifest = source.extractfile('export-receipt.json').read()
            need(run.host.digest(manifest) == t['manifest_sha256'], 'manifest hash changed')
            claim = json.loads(manifest)
            need(set(names) == set(claim['files']) | {'export-receipt.json'} and
                 all(claim.get(k)==t.get(k) for k in ('session','scope','key','area')), 'wrong transfer')
            for entry in source:
                name = entry.name
                path = dst/name
                need(path.resolve() == path, 'untrusted extraction path')
                record = (claim['files'][name] if name != 'export-receipt.json' else
                          dict(bytes=len(manifest),sha256=t['manifest_sha256']))
                need(entry.size == record['bytes'], 'incorrect member size')
                if not path.exists():
                    raw = source.extractfile(entry).read()
                    need(run.host.digest(raw)==record['sha256'], 'invalid member')
                    path.parent.mkdir(exist_ok=True,parents=True)
                    run.host.create_file(path,raw)
                need(path.is_file() and sha(path) == record['sha256'],'content changed')
                count += 1
        need({x.relative_to(dst).as_posix() for x in dst.rglob('*') if x.is_file()} == set(names),
             'unexpected file in transfer')
    print('validated',count,'members in',len(paths),'transfers',flush=True)


def report_module():
    path = ad.STAND/'report.py'
    module = ad.module('_stand_s2_report',path,ad.checked(path))
    module.orchestrate, module.bridge = run.campaign, ad.bridge
    return module


def s2_rows(work, replay=True):
    summary, warnings = [], []
    for phase in run.campaign.PHASES:
        root = work/ad.bridge.phase_scope(run.SCOPE,phase)
        if not (root/'registration.json').is_file():
            continue
        for spec in read(root/'registration.json')['attempts']:
            name = spec['attempt_id']
            folder = root/'attempts'/name
            if not (folder/'witness.json').is_file():
                continue
            issued = work/'issued'/name
            proof = read(folder/'s2.json')
            transfer = folder/'archive'
            pin = sha(transfer/'evidence.tar.gz')
            need(proof['result']=='PASS' and sha(folder/'s2.json')==read(issued/'closed.json')['s2'] and
                 proof['archive_sha256']==pin==read(folder/'crosscheck.json')['summary']['archive_sha256'],
                 'changed S2 archive or witness')
            if replay:
                need(ad.check_s2(folder) == proof, 'S2 replay mismatch')
            detail = proof['log_observations']
            bounds = detail['boundaries']
            observed = proof['owners']
            common = dict(name=name,phase=phase,policy=spec['quickack_variant'],mode=spec['arm_a']['generator'])
            through = [x for x in detail['warnings'] if x['first_observation']=='admitted']
            for row in detail['warnings']:
                warnings.append(dict(**common,**row))
            summary.append(dict(**common,id=proof['s2_id'],gate_receipts=proof['gate_receipts'],
                checked_members=proof['placement_identity_matches'],leader=observed['leader_slot'],term=observed['term'],
                snapshots=len(observed['boundaries']),owner_pairs=observed['matching_owner_pairs'],
                log_snapshots=len(bounds),warnings=detail['warning_count'],visible_at_admission=len(through),
                later=detail['warning_count']-len(through),
                observation_to_admission_us=(bounds[1]['observed_after_mono_ns']-bounds[0]['observed_before_mono_ns'])/1000,
                archive_sha256=pin,s2_sha256=sha(folder/'s2.json')))
            print('validated',name,flush=True)
    need(len(summary)==len({s['id'] for s in summary})==len({s['archive_sha256'] for s in summary}),
         'duplicate S2 identity or archive')
    return summary,warnings


def linux(work, out):
    out.mkdir(exist_ok=True)
    for phase in ('aa','policy_comparison'):
        root = work/ad.bridge.phase_scope(run.SCOPE,phase)
        if not (root/'registration.json').is_file():
            continue
        for spec in read(root/'registration.json')['attempts']:
            folder = root/'attempts'/spec['attempt_id']
            if spec['arm_a']['generator'] != 'linux' or not (folder/'decision.json').is_file():
                continue
            path = out/(folder.name+'.json')
            if path.is_file():
                prev = read(path)
                need(prev['crosscheck_sha256'] == sha(folder/'crosscheck.json') and
                     prev['archive_sha256'] == sha(folder/'archive/evidence.tar.gz'),'different Linux archive')
                continue
            put(path,linux_rows.analyze(folder))
            print('Linux',folder.name,flush=True)


def render(work, out):
    app = report_module()
    app.render(work,out,replay=True)
    summaries, notices = s2_rows(work)
    app.dump(out/'s2.csv',summaries)
    app.dump(out/'notices.csv',notices)
    with (out/'positions.csv').open(encoding='utf8') as stream:
        positions = list(csv.DictReader(stream))
    need([p['archive_sha256'] for p in positions] == [s['archive_sha256'] for s in summaries],
         'inconsistent independent archive indexes')
    dest = out.parent/'linux'
    linux(work,dest)
    linux_report.summarize(dest,out)
    overview.PAGE = overview.PAGE.replace('§175 ', '§175в · S2 ').replace('§175</title>', '§175в · S2</title>')
    overview.build(out,out/'overview.html')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('work',type=Path)
    parser.add_argument('action',choices=['unpack','report','linux','witness'])
    parser.add_argument('out',type=Path,nargs='?')
    opt = parser.parse_args()
    base = opt.work.resolve(strict=True)
    if opt.action=='unpack':
        unpack(base)
    elif opt.action=='witness':
        rows, notices = s2_rows(base)
        print(len(rows),'S2 process groups',len(notices),'warnings')
    elif opt.action=='linux':
        linux(base,opt.out)
    else:
        render(base,opt.out)
