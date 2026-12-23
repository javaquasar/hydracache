"""Descriptive only. Recompute the same ranks by slot and time without changing admission."""
from pathlib import Path
import sys
import json
import replay
from i5_common import need, rank


def summarize(root):
    check = replay.grid.read(root / 'checked-07.json')
    src = root / 'unpacked' / '07'
    manifest = root / 'attempt-07.sha256'
    replay.verify_manifest(src, manifest)
    reg = replay.grid.read(src / 'grid.json')
    need(check['registration_sha256'] == reg['registration_sha256'], 'other registration')
    arms = []
    for arm in check['arms']:
        f = src / arm['name'] / 'c1-off/phase.json'
        rows = replay.grid.read(f)['measurement']['ledger']['attempts']
        # done determines membership. The primary reply ends the latency sample.
        obs = [(r['primary']['reply_ns'] - r['scheduled_ns'], r['id'], r['owner_slot'],
                (r['done_ns'] - 2000000000) // 6000000000,
                r['primary']['start_ns'] - r['scheduled_ns'])
               for r in rows if 2000000000 <= r['done_ns'] < 32000000000]
        n, p = rank([x[0] for x in obs])
        need(len(obs) == arm['completed'] and p == arm['p99_ns'], 'different completion set')
        tails = sorted(obs)[n-1:]
        def groups(index, count):
            result = []
            for group in range(count):
                sample = [x[0] for x in obs if x[index] == group]
                result.append(dict(group=group, n=len(sample), p99_ns=rank(sample)[1],
                                   tail=sum(x[index] == group for x in tails)))
            need(sum(g['n'] for g in result) == len(obs), 'membership')
            return result
        arms.append(dict(name=arm['name'], n=len(obs), p99_ns=p, tail_n=len(tails),
                         pre_sdk_majority=sum(2*x[4] > x[0] for x in tails),
                         slots=groups(2, 3), six_second_bins=groups(3, 5)))
    need(len(arms) == 8, 'incomplete')
    replay.verify_manifest(src, manifest)
    return dict(leader=reg['leader_slot'], arms=arms, release_eligible=False)


if __name__ == '__main__':
    print(json.dumps(summarize(Path(sys.argv[1])), indent=2))
