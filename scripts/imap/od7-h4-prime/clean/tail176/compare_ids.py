from pathlib import Path
import argparse
import csv
import gzip
import json
from timeline import need


def check(directory, independent, target):
    """Stop at the first discordant ID, without writing over earlier evidence."""
    def problem(key, actual, expected):
        record = dict(key=key, calculated=actual, tester=expected)
        with (target / 'first-mismatch.json').open('x') as out:
            json.dump(record, out, sort_keys=True, indent=2)
        raise ValueError(f'ID mismatch {key}')

    target.mkdir()
    with independent.open(encoding='utf-8') as stream:
        known = {}
        for r in csv.DictReader(stream):
            key = (r['name'], int(r['block']), int(r['id']))
            if key in known:
                problem(key, r, 'duplicate tester ID')
            known[key] = r
    paths = sorted(directory.glob('*.csv.gz'))
    need(len(paths) == 12, 'incomplete timeline roster')
    columns = ('name', 'block', 'id', 'owner', 'same', 'other', 'later_same', 'later_other', 'sdk_ns', 'schedule_ns')
    counts = {}
    for path in paths:
        checked = 0
        with gzip.open(path, 'rt', encoding='utf-8') as stream:
            reader = csv.reader(stream)
            header = next(reader)
            index = [header.index(c) for c in columns]
            cut = header.index('sdk_tail')
            for raw in reader:
                if raw[cut] != '1':
                    continue
                actual = dict(zip(columns, [raw[n] for n in index], strict=True))
                key = (actual['name'], int(actual['block']), int(actual['id']))
                ref = known.pop(key, None)
                if ref != actual:
                    problem(key, actual, ref)
                checked += 1
        counts[path.name] = checked
    if known:
        key = next(iter(known))
        problem(key, None, known[key])
    need(set(counts.values()) == {982}, 'incorrect population')
    with (target / 'agreement.json').open('x', encoding='utf-8') as out:
        json.dump(dict(per_archive=counts, matched=sum(counts.values()), fields=columns), out, indent=2, sort_keys=True)
    print('matched', sum(counts.values()), 'SDK tails with all fields')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ('directory', 'independent', 'target'):
        parser.add_argument(key, type=Path)
    opt = parser.parse_args()
    check(opt.directory, opt.independent, opt.target)
