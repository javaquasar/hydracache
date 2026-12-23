"""Run one predeclared isolated C1 control and observe Linux task counters."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

now = time.monotonic_ns
ALL = set(range(8))


def need(ok, what):
    if not ok:
        raise RuntimeError(what)


def collect(pids, pin=False):
    begin = now()
    tasks = []
    for slot, pid in enumerate(pids):
        for folder in Path(f'/proc/{pid}/task').iterdir():
            try:
                tid = int(folder.name)
                comm = (folder/'comm').read_text().strip()
                is_grid = slot < 3 and comm == 'hydracache-grid'
                if pin and is_grid:
                    os.sched_setaffinity(tid, {slot+2})
                cpu = int((folder/'stat').read_text().rsplit(')', 1)[1].split()[36])
                runtime, wait, turns = map(int, (folder/'schedstat').read_text().split())
                switches = [int(x.split()[1]) for x in (folder/'status').read_text().splitlines()
                            if x.startswith(('voluntary_ctxt_switches:', 'nonvoluntary_ctxt_switches:'))]
                mask = sorted(os.sched_getaffinity(tid))
                need(len(switches) == 2, 'missing scheduler counters')
                tasks.append([slot, tid, comm, cpu, mask, runtime, wait, turns, *switches])
            except (ProcessLookupError, FileNotFoundError):
                continue
    return dict(begin=begin, end=now(), tasks=tasks)


def main():
    root = Path(os.environ['OD7_LOCAL_189_ROOT'])
    variant = sys.argv[1]
    need(variant in ('A','B','C','D'), 'variant')
    leader = 0 if variant == 'D' else 2
    pin = variant in ('C','D')
    need(os.sched_getaffinity(0) == ALL, 'CPU set')
    need(os.environ['OD7_LOCAL_191_LEADER'] == str(leader), 'expected leader')
    with subprocess.Popen([os.environ['bin'], 'local189_processes', '--ignored', '--nocapture',
                           '--test-threads=1']) as proc:
        os.sched_setaffinity(0, {7})
        until = now() + 40_000_000_000
        while not (root/'controller.pid').exists():
            need(proc.poll() is None and now() < until, 'controller readiness')
            time.sleep(.025)
        grid = json.loads((root/'grid.json').read_bytes())
        need(grid['leader_slot'] == leader and grid['term'] == 1, 'role')
        pids = [m['pid'] for m in grid['members']] + [proc.pid]
        need(int((root/'controller.pid').read_text()) == proc.pid and len(set(pids)) == 4, 'pids')
        start = collect(pids)
        for slot in range(3):
            need(any(r[0] == slot and r[2] == 'hydracache-grid' for r in start['tasks']), 'no grid thread')
        before = collect(pids, pin)
        info = dict(variant=variant, pids=pids, leader=leader, pin=pin, start=start, before=before,
                    observer_cpu=sorted(os.sched_getaffinity(0)), tick_ns=100000000,
                    schedstats=Path('/proc/sys/kernel/sched_schedstats').read_text().strip(),
                    columns='slot tid comm cpu mask runtime_ns wait_ns turns voluntary involuntary'.split())
        (root/'placement.json').write_text(json.dumps(info))
        for s in range(3):
            masks = [r[4] for r in before['tasks'] if r[0] == s and r[2] == 'hydracache-grid']
            need(masks and all(m == ([s+2] if pin else sorted(ALL)) for m in masks), 'mask')
        print('actual grid group counts:', [sum(r[0]==s and r[2]=='hydracache-grid'
                                                 for r in before['tasks']) for s in range(3)], flush=True)
        samples = []
        next_tick = now()
        (root/'placed').touch(exist_ok=False)
        try:
            while not (root/'c1-off/after.json').exists():
                need(proc.poll() is None, 'controller exited early')
                if variant != 'A':
                    samples.append(collect(pids))
                next_tick += info['tick_ns']
                time.sleep(max(0, (next_tick-now())/1e9))

            if variant != 'A':
                # The state readback keeps participants alive after the closing receipt.
                samples.append(collect(pids))
                need(samples[-1]['begin'] > max(r['at_ns'] for r in
                     json.loads((root/'c1-off/after.json').read_bytes())['status']), 'final observation')
        finally:
            code = proc.wait()
            (root/'threads.json').write_text(json.dumps(samples, separators=(',', ':')))
        need(code == 0, 'test exit')


if __name__ == '__main__':
    main()
