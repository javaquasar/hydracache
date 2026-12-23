import hashlib
import csv
import json
from pathlib import Path
import sys


def verify(root):
    def read(path):
        return json.loads(path.read_bytes())

    def need(ok, what):
        if not ok:
            raise ValueError(what)

    probe = root / 'fsync-05'
    run = root / 'unpacked' / '05'
    f = read(probe / 'fsync.json')
    for key, name in [('binary', 'd1-fsync'), ('source', 'd1_fsync.rs'), ('evidence', 'samples.csv')]:
        need(hashlib.sha256((probe / name).read_bytes()).hexdigest() == f[key + '_sha256'], key)
    machine = [line.split()[0] for line in (run / 'machine.txt').read_text().splitlines()]
    need(machine == [f['machine_id_sha256'], f['boot_id_sha256']], 'machine/boot')
    j = read(run / 'write-on/before.json')
    need(j['journals'] == read(run / 'write-on/after.json')['journals'], 'journal changed')
    leader = j['placement']['leader']['node_id']
    need(len(j['journals']) == 3 and all(x['mount'].split() == [f['device_id'], 'ext4']
                                          for x in j['journals']), 'device')
    need(f['dir'].endswith('/run-05/private/cluster/' + leader + '/imap-hc2'), 'directory')
    before = int((run / 'wall.txt').read_text().splitlines()[1])
    after = int((run.parent / '06/wall.txt').read_text().splitlines()[0])
    need(before < f['start_unix_ns'] < f['end_unix_ns'] < after, 'overlap')
    need(f['complete'] and f['separate_probe_file'] and f['probe_file_cleaned']
         and min(f['free_before_bytes'], f['free_after_bytes']) >= 64 * 1024**2, 'reserve')
    with (probe / 'samples.csv').open() as src:
        rows = [(int(i), int(v)) for i, v in csv.reader(src)]
    need([i for i, _ in rows] == list(range(10000)) and f['samples'] == 10000 and
         f['payload_bytes'] == 4096 and f['method'] == 'sequential_write_then_File::sync_data', 'samples')
    vals = sorted(v for _, v in rows)
    need(vals[0] > 0 and [vals[4999], vals[9899], vals[-1]] ==
         [f['p50_ns'], f['p99_ns'], f['max_ns']], 'rank')
    return dict(p50_ns=vals[4999], p99_ns=vals[9899], max_ns=vals[-1], samples=len(rows),
                gap_after_05_ns=f['start_unix_ns'] - before, gap_before_06_ns=after - f['end_unix_ns'],
                same_boot_and_journal_device=True, release_eligible=False)


if __name__ == '__main__':
    print(json.dumps(verify(Path(sys.argv[1])), indent=2))
