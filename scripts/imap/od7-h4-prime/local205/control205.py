"""§205. Seal, run a single local campaign, or replay its evidence offline."""
import argparse
import csv
import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
OLD = HERE.parent/"local204"
sys.path.insert(0, str(OLD))
from control204 import BOOT, consume, design, environment, get, references, request, require, sha
from verify204 import parse_jsonl
from analysis204 import table
from check205 import check_series
from analysis205 import export

BASE = Path("target/od7-pipeline-075/section-205")
BUILD = BASE.parent/"section-204/build-01"
SOURCE = BUILD/"collector204"
REFERENCE = Path("docs/testing/imap/0.75/od7-local-204")
LOCK = BASE/"sealed.json"
OUT = BASE/"attempt-01"
ORDER = "ABBABAAB"
BREAK_NS = 1_000_000_000
CLOCK = time.monotonic_ns
PLAN = design()["rows"]


def line(record):
    return (json.dumps(record, sort_keys=True, separators=(",", ":"))+"\n").encode()


def exact(stream, data):
    require(stream.write(data) == len(data), "short write")


def persist(stream, data):
    pos = stream.tell()
    exact(stream, data)
    stream.seek(pos)
    require(stream.read() == data, "write verification")


def save(path, data):
    with path.open("x+b", buffering=0) as stream:
        persist(stream, line(data))


def digests(folder):
    return {p.name: sha(p) for p in sorted(folder.iterdir()) if p.is_file()}


def registration():
    require(sha(REFERENCE/"sealed.json") ==
            "6d50299319d0e07ea640c4dcbe842d7c7ae0834f5758e9dcff29086b6358fe45", "§204 seal")
    old = get(REFERENCE/"sealed.json")
    require(old["plan"] == PLAN and old["references"] == {str(k): v for k, v in references().items()},
            "§204 schedule or oracle")
    inherited = [OLD/f for f in ("collector204.c", "control204.py", "verify204.py", "analysis204.py")]
    inherited += [*BUILD.iterdir()]
    for p in inherited:
        require(sha(p) == old["files"][p.name], "§204 drift: "+p.name)
    positions = REFERENCE/"positions.csv"
    require(sha(positions) == "3fd158c5bb9bbb60abf00fc7b76f45e307e2a756d78979ecac0d2d6173a831b6", "gap file")
    with positions.open() as stream:
        previous = list(csv.DictReader(stream))
    gaps = [int(p["gap_before_outer_ns"]) for p in previous[1:]]
    require(len(gaps) == 23 and sum(gaps) == 139727772 and min(gaps) > 0, "gap vector")
    paths = [*inherited, REFERENCE/"sealed.json", positions, *sorted(HERE.glob("*.py"))]
    return dict(schema=205, files={p.relative_to(Path.cwd()).as_posix() if p.is_absolute()
                                 else p.as_posix(): sha(p) for p in paths},
                binary=sha(SOURCE), series=ORDER, positions=PLAN, gap_ns=gaps,
                cpu=2, workers=1, pause_from_exit_to_spawn_ns=BREAK_NS, release_eligible=False,
                scope="One campaign, same local Linux path, immutable §204 worker. No PMU, IMap or GET.",
                issue="A waits to previous outer finish plus matching gap, B immediately after checks. No catch-up.",
                stop="Any receipt, identity, write, export, timing or worker failure stops the campaign. No replacement.",
                criteria={
                    "separation": "Both total and median observed gap A > B in every adjacent pair.",
                    "shift": "100*(second-half median / first-half median - 1) per length, clock and series.",
                    "repeat": "Both N and 2N positive inner thread shift in all four series of a mode. Report other clocks separately.",
                    "contrast": "A minus B shift in percentage points within pairs 12, 34, 56, 78. Require separation and a common nonzero sign in all four pairs per metric for directional consistency.",
                    "unit": "Series, descriptive only. No C1 or release inference."})


def wait_until(target):
    while target is not None:
        left = target-CLOCK()
        if left <= 0:
            break
        time.sleep(left/1e9)


def goal(mode, previous, gaps):
    if mode == "B" or not previous:
        return None
    return previous[-1]["outer_finish_ns"] + gaps[len(previous)-1]


def receive(pipe, sink):
    deadline = CLOCK()+10_000_000_000
    body = bytearray()
    try:
        while b"\n" not in body and len(body) <= 65536:
            left = deadline-CLOCK()
            require(left > 0 and select.select([pipe], [], [], left/1e9)[0], "worker timeout")
            chunk = os.read(pipe.fileno(), 65537-len(body))
            if not chunk:
                break
            body.extend(chunk)
    finally:
        received = CLOCK()
        persist(sink, bytes(body))
    require(len(body) <= 65536, "oversized receipt")
    return bytes(body), received


def identity(proc, case):
    require(BOOT.read_text().strip() == case["boot_id"] and sha(proc/"exe") == case["binary"]
            and [int(p.name) for p in (proc/"task").iterdir()] == [case["tid"]], "worker identity")


def exchange(child, case, streams, rows, events, gaps):
    req, raw, journal = streams
    proc = Path("/proc")/str(child.pid)
    mode = case["mode"]
    for ref in PLAN:
        for stream in streams:
            require(os.fstat(stream.fileno()).st_size == stream.tell(), "lost prefix")
        identity(proc, case)
        msg = request(ref)
        persist(req, msg)
        target = goal(mode, rows, gaps)
        ready = CLOCK()
        wait_until(target)
        issue = CLOCK()
        require(target is None or issue >= target, "early issue")
        exact(child.stdin, msg)
        body, received = receive(child.stdout, raw)
        stored = CLOCK()
        consume(body, ref, case, rows)
        row = rows[-1]
        require(issue <= row["before"]["wall_ns"] <= row["after"]["wall_ns"] <= received, "parent clocks")
        require(os.sched_getaffinity(child.pid) == {2}, "changed placement")
        checked = CLOCK()
        event = dict(series=case["series"], mode=mode, index=ref["index"], ready_ns=ready,
                     target_ns=target, issue_ns=issue, received_ns=received, stored_ns=stored,
                     checked_ns=checked)
        persist(journal, line(event))
        events.append(event)
    check_series(case["series"], rows, events, gaps)


def run_one(folder, worker, env, reg, number, earliest, tids):
    rows, events = [], []
    mode = ORDER[number-1]
    result = dict(series=number, mode=mode, status="stop", earliest_ns=earliest)
    try:
        with (folder/"requests.txt").open("x+b", buffering=0) as req, \
             (folder/"raw.jsonl").open("x+b", buffering=0) as raw, \
             (folder/"parent.jsonl").open("x+b", buffering=0) as journal, \
             (folder/"stderr.txt").open("xb", buffering=0) as err:
            wait_until(earliest)
            result["spawn_ns"] = CLOCK()
            with subprocess.Popen([str(worker)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=err, bufsize=0) as child:
                case = dict(tid=child.pid, boot_id=env["boot_id"], binary=reg["binary"],
                            resolution=env["monotonic_thread_resolution_ns"], series=number, mode=mode)
                try:
                    save(folder/"case.json", case)
                    require(child.pid not in tids, "duplicate worker")
                    tids.add(child.pid)
                    exchange(child, case, (req, raw, journal), rows, events, reg["gap_ns"])
                finally:
                    child.stdin.close()
                    try:
                        result["exit_code"] = child.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        result["exit_code"] = child.wait()
                    result["exit_ns"] = CLOCK()
                    extra = child.stdout.read()
                    if extra:
                        persist(raw, extra)
                require(not extra and result["exit_code"] == 0 and len(events) == 24, "worker termination")
        require(sha(worker) == reg["binary"] and BOOT.read_text().strip() == env["boot_id"], "postflight")
        require((folder/"requests.txt").read_bytes() == b"".join(map(request, PLAN)), "request loss")
        require((folder/"parent.jsonl").read_bytes() == b"".join(map(line, events)), "journal loss")
        require(len((folder/"raw.jsonl").read_bytes().splitlines()) == 24, "receipt loss")
        result["status"] = "complete"
    except Exception as exc:
        result["reason"] = f"{type(exc).__name__}: {exc}"
    result.update(validated=len(rows), recorded=len(events), files=digests(folder))
    save(folder/"result.json", result)
    return result


def copy_checked(source, dest):
    manifest = digests(source)
    dest.mkdir()
    for name in manifest:
        shutil.copyfile(source/name, dest/name)
    require(manifest == digests(dest) == digests(source), "incomplete export")
    return manifest


def local_device(folder):
    return folder.stat().st_dev


def run(expected):
    reg = registration()
    require(sha(LOCK) == expected and reg == get(LOCK), "unsealed campaign")
    OUT.mkdir()
    local = Path(tempfile.mkdtemp(prefix="od7-205-", dir="/tmp"))
    env = environment()
    env.update(linux_free=shutil.disk_usage(local).free, registration=expected,
               local_device=local_device(local), export_device=OUT.stat().st_dev,
               local_dir=local.name)
    save(OUT/"environment.json", env)
    require(env["local_device"] != env["export_device"] and
            min(env["free"], env["linux_free"]) >= 64*1024**2 and 2 in env["affinity"], "preflight")
    worker = local/"collector204"
    shutil.copyfile(SOURCE, worker)
    worker.chmod(0o700)
    require(sha(worker) == reg["binary"], "copy")
    campaign = dict(status="stop", exports={}, environment_sha256=sha(OUT/"environment.json"),
                    registration=expected, release_eligible=False)
    earliest, tids = None, set()
    try:
        for i in range(1, 9):
            folder = local/f"series-{i:02}"
            folder.mkdir()
            try:
                result = run_one(folder, worker, env, reg, i, earliest, tids)
            finally:
                campaign["exports"][folder.name] = copy_checked(folder, OUT/folder.name)
            print(i, result["status"], result["recorded"], flush=True)
            require(result["status"] == "complete", result.get("reason", "worker"))
            validate_one(OUT/folder.name, i, reg, env, earliest)
            earliest = result["exit_ns"]+BREAK_NS
        require(BOOT.read_text().strip() == env["boot_id"] and sha(LOCK) == expected
                and registration() == reg, "final binding")
        campaign["status"] = "complete"
    except Exception as exc:
        campaign["reason"] = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        save(OUT/"campaign.json", campaign)


def validate_one(folder, number, reg, env, earliest):
    result, case = get(folder/"result.json"), get(folder/"case.json")
    expected = dict(series=number, mode=ORDER[number-1])
    require(all(result[k] == case[k] == v for k, v in expected.items()), "series identity")
    require(result["status"] == "complete" and result["exit_code"] == 0
            and result["recorded"] == result["validated"] == 24, "not a complete series")
    files = digests(folder)
    files.pop("result.json")
    require(files == result["files"] and set(files) ==
            {"raw.jsonl", "requests.txt", "parent.jsonl", "case.json", "stderr.txt"}, "series hashes")
    require(case["binary"] == reg["binary"] and case["boot_id"] == env["boot_id"]
            and case["resolution"] == env["monotonic_thread_resolution_ns"], "series binding")
    require(result["earliest_ns"] == earliest and (earliest is None or result["spawn_ns"] >= earliest),
            "early process launch")
    require((folder/"requests.txt").read_bytes() == b"".join(map(request, PLAN)), "request sequence")
    rows = []
    for frame, ref in zip((folder/"raw.jsonl").read_bytes().splitlines(True), PLAN, strict=True):
        consume(frame, ref, case, rows)
    events = [parse_jsonl(b) for b in (folder/"parent.jsonl").read_bytes().splitlines(True)]
    accounting = check_series(number, rows, events, reg["gap_ns"])
    require(result["spawn_ns"] <= events[0]["ready_ns"] <= events[-1]["checked_ns"] <= result["exit_ns"],
            "process timeline")
    return rows, accounting, dict(**expected, tid=case["tid"], spawn_ns=result["spawn_ns"],
           exit_ns=result["exit_ns"], scheduled_ns=earliest,
           pause_ns=None if earliest is None else result["spawn_ns"]-earliest+BREAK_NS)


def replay(dest):
    reg = registration()
    campaign = get(OUT/"campaign.json")
    env = get(OUT/"environment.json")
    require(reg == get(LOCK) and campaign["registration"] == env["registration"] == sha(LOCK),
            "registration")
    require(campaign["environment_sha256"] == sha(OUT/"environment.json") and
            env["local_device"] != env["export_device"] and 2 in env["affinity"] and
            min(env["free"], env["linux_free"]) >= 64*1024**2, "environment")
    require(campaign["status"] == "complete" and campaign["release_eligible"] is False
            and len(campaign["exports"]) == 8 and
            sorted(p.name for p in OUT.iterdir() if p.is_dir()) == sorted(campaign["exports"]),
            "incomplete campaign")
    all_rows, parts, starts = [], [], []
    earliest = None
    for i in range(1, 9):
        folder = OUT/f"series-{i:02}"
        require(campaign["exports"][folder.name] == digests(folder), "export integrity")
        rows, detail, start = validate_one(folder, i, reg, env, earliest)
        require(start["tid"] not in [s["tid"] for s in starts], "reused tid")
        all_rows.append(rows)
        parts.extend(detail)
        starts.append(start)
        earliest = start["exit_ns"]+BREAK_NS
    dest.mkdir()
    export(all_rows, dest)
    table(dest/"timeline.csv", parts)
    table(dest/"launches.csv", starts)
    print("Validated 8 series, 192 positions and 184 intervals.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["seal", "run", "replay"])
    parser.add_argument("value", nargs="?")
    args = parser.parse_args()
    if args.action == "seal":
        save(LOCK, registration())
        print(sha(LOCK))
    elif args.action == "run":
        run(args.value)
    else:
        replay(Path(args.value))
