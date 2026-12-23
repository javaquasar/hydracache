"""Read the closed prefix and the pending transfer separately. No campaign writes or dispatch."""
import sys
import argparse
from pathlib import Path

HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parent))
from stand_s2 import analysis_s2 as an, campaign_s2 as run, adapter as ad, paired
from stand import independent
from stand_s2.adapter import need, sha, read, put, ctl


def check_pending(work,folder,spec,plan):
    ledger=work/'issued'/folder.name
    need(spec['slot']==22 and spec['attempt_id']==folder.name=='comparison-e-c1-2','wrong pending position')
    need(read(ledger/'started.json')['spec']==spec==read(folder/'passport.json')['attempt'] and
         not (ledger/'closed.json').exists() and not (ledger/'failure.json').exists() and
         not (work/'issued/comparison-b-c1-2').exists(),'ledger state differs')
    req=read(folder/'launch/remote-command.json')
    need(req['controller_sha256']==sha(folder.parents[1]/'controller.py') and
         req['request']['attempt']==spec and req['request']['registration_sha256']==sha(folder.parents[1]/'registration.json'),
         'original command binding differs')
    src=folder/'archive/data'
    probe=read(work/'coordinator/transfer-state-01.json')
    need(probe['result']['status']=='completed' and probe['result']['exit_code']==0 and
         probe['blocks']==8 and not probe['next_present'] and probe['export-receipt.json'] is None,
         'unexpected pre-transfer status')
    for name,claim in probe.items():
        if isinstance(claim,dict) and 'sha256' in claim:
            need(sha(src/name)==claim['sha256'] and (src/name).stat().st_size==claim['bytes'],'pre-export hash changed')
    receipt=read(src/'attempt-receipt.json')
    need(receipt['attempt']==spec and receipt['registration_sha256']==req['request']['registration_sha256']
         and receipt['exit_code']==0 and receipt['host_qdisc_unchanged'] and receipt['stop_reason'] is None,
         'wrong execution receipt')
    s2=ad.check_s2(folder)
    copy=work/'tester/transfer-replay-01'/folder.name
    need(read(copy/'s2.json')==s2 and sha(copy/'attempt-receipt.json')==sha(src/'attempt-receipt.json'),
         'pending witness differs')
    report=read(copy/'analysis.json')
    need(ad.driver._checked_status(report,run.BE)==0,'pending measurement error')
    independent_result=independent.verify(folder,spec,expected_archive_sha256=s2['archive_sha256'],
                        expected_manifest_sha256=report['manifest_sha256'],
                        expected_export_sha256=report['export_manifest_sha256'],plan=plan,slot=spec['slot'])
    need(independent_result==read(copy/'independent.json') and
         independent_result['cpu']==report['cpu_ticks_by_process'],'independent replay changed')
    return dict(attempt=folder.name,slot=22,issued=True,stage='policy_comparison',native_completed=True,
                blocks=len(report['blocks']),measured=8*spec['operations_per_block'],warmup=8*spec['warmup_operations'],
                archive_sha256=s2['archive_sha256'],receipt_sha256=sha(src/'attempt-receipt.json'),
                registration_sha256=receipt['registration_sha256'],manifest_sha256=report['manifest_sha256'],
                owner_checks=len(s2['owners']['boundaries']),warnings=s2['log_observations']['warnings'],
                original_ssh_exit=None,rank_check=independent_result['ranks'],rare=independent_result['rare'],
                journal_disposal_confirmed=False,included_in_effect=False,qualification=False,
                reason='pending_disposal',redispatch_permitted=False)


def presentation(work,out):
    need(not out.exists(),'use an empty output location')
    auth=read(work/'authority.json')
    try:
        run.history(work,auth)
    except ValueError as exc:
        need(str(exc)=='failed or incomplete attempt','unexpected stop reason')
    else:
        raise ValueError('only use this offline report for the pending transfer')
    # Reuse the frozen per-position checks, substituting a pending description for the
    # historical §175 leader refusal. This module has no execution or recovery interface.
    file=ad.STAND/'report.py'
    raw=ad.checked(file)
    first=raw.index("                trusted = read(work/'tester/aa-replay-02.json')")
    last=raw.index('                break',first)
    raw=raw[:first]+'''                stop = check_pending(work,folder,spec,plan)
                need(outcome["next_offline_slot"]==22 and len(attempts)==26,"wrong closed prefix")
                outcome["prefix_cursor"]=22
                outcome["next_offline_slot"]=None
                outcome["pending_transfer"]=name
                outcome["attempts"][22].update(status="issued_unclosed",reason="pending_disposal")
                outcome["attempts"][23].update(status="withheld",reason="blocked_by_open_transfer")
'''+raw[last:]
    app=ad.module('_held_summary',file,raw)
    app.orchestrate,app.bridge,app.check_pending=run.campaign,ad.bridge,check_pending
    app.render(work,out,replay=True)
    records,notices=an.s2_rows(work)
    need(len(records)==26,'closed positions differ')
    app.dump(out/'s2.csv',records)
    app.dump(out/'notices.csv',notices)
    dest=out.parent/'linux'
    an.linux(work,dest)
    an.linux_report.summarize(dest,out)
    paired.summarize(out)
    page=an.overview.PAGE.replace('§175 ', '§175в · S2 ').replace('§175</title>', '§175в · S2</title>')
    note='<p><b>Linux завершён. C1 завершён только в порядке B,E.</b> Данные E/C1 второго прохода проверены отдельно. Ожидается квитанция очистки. Последний B/C1 не запускался.</p>'
    an.overview.PAGE=page.replace('<div id="summary">',note+'<div id="summary">')
    an.overview.build(out,out/'overview.html')


if __name__=='__main__':
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument('work',type=Path)
    cli.add_argument('out',type=Path)
    args=cli.parse_args()
    presentation(args.work.resolve(strict=True),args.out.resolve())
