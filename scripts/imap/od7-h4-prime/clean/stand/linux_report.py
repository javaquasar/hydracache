"""Report observed overlap, same-slot request streaks and per-arm slopes for §175."""
import argparse
from pathlib import Path
import sys
import json
from hashlib import sha256
import csv

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from stand.linux_rows import analyze


def write_csv(name, rows):
    with name.open('x', encoding='utf8', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0].keys(), lineterminator='\n')
        writer.writeheader()
        writer.writerows(rows)


def run(work, phase, out):
    out.mkdir(exist_ok=True)
    root = work/('clean-175-'+phase)
    reg = json.loads((root/'registration.json').read_bytes())
    for spec in reg['attempts']:
        folder = root/'attempts'/spec['attempt_id']
        if spec['arm_a']['generator'] != 'linux' or not (folder/'decision.json').exists():
            continue
        target = out/(folder.name+'.json')
        if target.is_file():
            frozen = json.loads(target.read_bytes())
            assert frozen['crosscheck_sha256'] == sha256((folder/'crosscheck.json').read_bytes()).hexdigest()
            assert frozen['archive_sha256'] == sha256((folder/'archive/evidence.tar.gz').read_bytes()).hexdigest()
            continue
        report = analyze(folder)
        with target.open('x', encoding='utf8') as stream:
            json.dump(report,stream,sort_keys=True,allow_nan=False,indent=2)
            stream.write('\n')
        print('checked', folder.name, flush=True)


def summarize(base, dest):
    tails, streaks = [], []
    for path in sorted(base.glob('*.json')):
        entry = json.loads(path.read_bytes())
        for arm, a in entry['arms'].items():
            for clock, c in a['clocks'].items():
                shared = dict(name=entry['attempt_id'],policy=entry['policy'],arm=arm,clock=clock)
                tails.append(dict(**shared, n=c['n'],p99_ns=c['p99_ns'],tail_n=c['tail']['n'],
                                  overlap=c['tail']['overlap_actual_start'],rest_n=c['rest']['n'],
                                  rest_overlap=c['rest']['overlap_actual_start'],
                                  start_inversions=a['start_order']['strict_start_inversions'],
                                  tied=a['start_order']['ids_with_tied_start_ns'],
                                  actual_vs_plan=c['tail']['overlap_definitions_differ'],
                                  **{'ols_'+key:v for key,v in c['ols_tail'].items()}))
                for slot, s in {**c['by_slot'],'followers':c['followers']}.items():
                    for group in ('all','1','2','3','4','5+'):
                        batch = s if group=='all' else s['streaks'][group]
                        streaks.append(dict(**shared,slot=slot,streak=group,n=batch['n'],
                                            median_ns=batch['median_ns'],p99_ns=batch['p99_ns'],
                                            tail_n=batch['count_strictly_above_global_p99'],
                                            tail_overlap=batch['tail']['overlap_actual_start'],
                                            other_overlap=batch['rest']['overlap_actual_start']))
    if tails:
        write_csv(dest/'linux-tail.csv', tails)
        write_csv(dest/'linux-streak.csv', streaks)
    print('tails',len(tails),'groups',len(streaks))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('work', type=Path)
    parser.add_argument('out', type=Path)
    parser.add_argument('--summarize', type=Path)
    args = parser.parse_args()
    for phase in ('aa','be'):
        if (args.work/('clean-175-'+phase)/'registration.json').is_file():
            run(args.work, phase, args.out)
    if args.summarize:
        summarize(args.out, args.summarize)
