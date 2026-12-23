"""Compare the independently replayed blocks against the published §166 anchors."""
import hashlib
import json
from pathlib import Path
import sys


def main():
    computed = json.loads(Path(sys.argv[1]).read_bytes())
    published = Path('docs/testing/imap/0.75/od7-local-166')
    raw = (published / 'blocks.json').read_bytes()
    checks = json.loads((published / 'checks.json').read_bytes())
    if hashlib.sha256(raw).hexdigest() != checks['outputs']['blocks.json']:
        sys.exit('FAIL published blocks SHA-256')
    compared = {'ranks': 0, 'phase_bounds_and_counts': 0}
    for previous in json.loads(raw):
        label = previous['label']
        if label not in computed['blocks']:
            continue
        timing = previous['timing']
        index = str(timing['index'])
        new = computed['blocks'][label][index]
        for phase in ('warmup', 'measurement'):
            actual = new['phases'][phase]
            old = timing[phase]
            bounds = ('window_end_ns', 'elapsed_ns')
            if any(actual[name] != old[name] for name in bounds):
                sys.exit(f'FAIL phase bounds {label}/{index}/{phase}')
            if actual['outcomes']['attempts'] != old['observed_attempts']:
                sys.exit(f'FAIL observed attempts {label}/{index}/{phase}')
            for event in ('starts', 'replies'):
                computed_drain = sum(slot[event] for slot in actual['windows'][-1]['slots'].values())
                if computed_drain != old[f'sdk_{event}_after_window_end']:
                    sys.exit(f'FAIL drain {event} {label}/{index}/{phase}')
            compared['phase_bounds_and_counts'] += 1
        cohort = timing['measurement']['cohorts']['scheduled_lt_1s']
        old = cohort['p99_operation']
        actual = new['p99']
        if cohort['p99_rank'] != 1729 or any(actual[key] != old[old_key] for key, old_key in (
                ('id', 'id'), ('slot', 'slot'), ('latency_ns', 'total_ns'), ('sdk_duration_ns', 'sdk_ns'))):
            sys.exit(f'FAIL rank {label}/{index}')
        compared['ranks'] += 1
    if compared != {'ranks': 64, 'phase_bounds_and_counts': 128}:
        sys.exit('FAIL comparison coverage')
    print(json.dumps(dict(status='PASS', compared=compared, skipped=0), sort_keys=True))


if __name__ == '__main__':
    main()
