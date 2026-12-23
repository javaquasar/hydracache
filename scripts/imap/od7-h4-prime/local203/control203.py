"""§203, single-use WSL control. Build, seal, run once, or replay without execution."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import select
import shutil
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
OLD = HERE.parent / "local202"
sys.path.insert(0, str(OLD))
from control_design202 import assess, design

PLAN = Path("docs/testing/imap/0.75/od7-local-202/control-design.json")
PLAN_HASH = "56fdd117fd50c5a558aaba2884c22e707db80e25712342d945900cf66e185b7d"
BASE = Path("target/od7-pipeline-075/section-203")
BOOT = Path("/proc/sys/kernel/random/boot_id")
FLAGS = "-std=gnu11 -O2 -Wall -Wextra -Werror -fno-lto".split()


def require(value, message):
    if not value:
        raise ValueError(message)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def put(path, data):
    with path.open("x", encoding="utf-8") as file:
        json.dump(data, file, indent=2, sort_keys=True)
        file.write("\n")


def get(path):
    return json.loads(path.read_bytes())


def gold(n):
    """Binary composition of x -> 3x+1, on input 1."""
    m, b, x, mask = 3, 1, 1, (1 << 64)-1
    while n:
        if n & 1:
            x = (m*x+b) & mask
        m, b = m*m & mask, (m+1)*b & mask
        n >>= 1
    return x


def references():
    values = {n: gold(n) for n in (0, 10_000_000, 20_000_000)}
    for n, x in values.items():
        require(x == (pow(3, n+1, 1 << 65)-1)//2, "independent reference")
    return values


def build(dest):
    dest.mkdir(parents=True)
    for name in ("gcc", "objdump"):
        (dest / (name+".txt")).write_bytes(subprocess.check_output([name, "--version"]))
    cmd = ["gcc", *FLAGS, str(HERE/"collector203.c"), "-o", str(dest/"collector203")]
    put(dest/"build.json", dict(command=cmd, source=sha(HERE/"collector203.c")))
    with (dest/"compiler.log").open("xb") as log:
        subprocess.run(cmd, check=True, stdout=log, stderr=log)
    dump = subprocess.check_output(["objdump", "-d", "--disassemble=work203", str(dest/"collector203")])
    require(b"<work203>:" in dump, "missing work203")
    (dest/"work203.asm").write_bytes(dump)
    put(dest/"build-id.json", {p.name: sha(p) for p in dest.iterdir()})
    print(dump.decode())


def fingerprints(dest):
    return {p.name: sha(p) for p in [
        HERE/"collector203.c", HERE/"control203.py", HERE/"verify203.py",
        OLD/"control_design202.py", PLAN, dest/"collector203", dest/"work203.asm",
        dest/"build.json", dest/"build-id.json", BASE/"coordinator/host-inventory.json"]}


def seal(dest):
    require(sha(PLAN) == PLAN_HASH and get(PLAN) == design(), "design drift")
    require(get(dest/"build.json")["source"] == sha(HERE/"collector203.c"), "source drift")
    for name, value in get(dest/"build-id.json").items():
        require(sha(dest/name) == value, "build drift")
    put(BASE/"sealed.json", dict(files=fingerprints(dest), build=dest.name,
        scope="one local CPU2 series, strict stop, no fallback, no GET, no IMap",
        references=references(), plan=get(PLAN)["rows"], created_ns=time.time_ns()))
    print(sha(BASE/"sealed.json"))


def environment():
    files = [BOOT, Path("/proc/sys/kernel/perf_event_paranoid"),
             Path("/sys/devices/system/cpu/cpu2/cpufreq/scaling_cur_freq"),
             Path("/sys/bus/event_source/devices/cpu/type")]
    clocks = [time.CLOCK_MONOTONIC, time.CLOCK_THREAD_CPUTIME_ID]
    return dict(kernel=platform.release(), machine=platform.machine(), python=sys.version,
                uid=os.getuid(), affinity=sorted(os.sched_getaffinity(0)), free=shutil.disk_usage(BASE).free,
                monotonic_thread_resolution_ns=[round(1e9*time.clock_getres(c)) for c in clocks],
                fields={str(p): p.read_text().strip() if p.exists() else None for p in files},
                boot_id=BOOT.read_text().strip(), perf=shutil.which("perf"), start_ns=time.time_ns())


def request(ref):
    n = ref["iterations"]
    return f"{ref['index']} {ref['repeat']} {n} {ref['arm']} {gold(n)}\n".encode()


def read_frame(pipe, sink):
    deadline = time.monotonic()+10
    raw = bytearray()
    while len(raw) <= 65536 and b"\n" not in raw:
        left = deadline-time.monotonic()
        require(left > 0 and select.select([pipe], [], [], left)[0], "worker timeout")
        chunk = os.read(pipe.fileno(), 65537-len(raw))
        if not chunk:
            break
        sink.write(chunk)
        raw.extend(chunk)
    return bytes(raw)


def check_failure(row, ref, case):
    for k, v in dict(ref, schema_version=1, expected=gold(ref["iterations"]), pid=case["tid"],
                     tid=case["tid"], boot_id=case["boot_id"], status="error").items():
        require(type(row.get(k)) is type(v) and row[k] == v, "failure identity: "+k)
    require(type(row.get("errno")) is int and row["errno"] > 0 and
            isinstance(row.get("stage"), str) and row["stage"], "failure reason")
    if row["stage"] == "perf_open_instructions":
        g = row.get("group")
        require(ref["arm"] == "B" and row["before"]["cpu"] == 2 and row["before"]["cpu_mask"] == [2]
                and row["before"]["wall_ns"] > 0 and row["before"]["thread_cpu_ns"] > 0
                and all(row[k] is None for k in ("result", "work_start_ns", "outer_start_ns", "wall_ns"))
                and g["scope"] == "user" and g["instructions_config"] == 1 and g["type"] == 0
                and g["pid"] == 0 and g["cpu"] == -1 and g["exclude_hv"] and g["exclude_kernel"]
                and not g["exclude_user"] and g["read_words"] == []
                and all(g[k] is None for k in ("instructions_fd", "cycles_fd", "instructions_id",
                    "cycles_id", "read_bytes", "instructions", "cycles", "enabled_ns", "running_ns")),
                "invalid opening failure")


def consume(raw, ref, case, rows):
    from verify203 import parse_jsonl, validate
    require(raw.endswith(b"\n"), "truncated receipt")
    item = parse_jsonl(raw.decode())
    require("binary_sha256" not in item, "unexpected build key")
    if item.get("status") == "error":
        check_failure(item, ref, case)
    item["binary_sha256"] = case["binary"]
    validate(item, ref, gold(ref["iterations"]), case["binary"], case["tid"], case["boot_id"])
    if rows:
        require(rows[-1]["after"]["wall_ns"] <= item["before"]["wall_ns"], "overlap")
        require(rows[-1]["after"]["thread_cpu_ns"] <= item["before"]["thread_cpu_ns"], "thread clock")
    if item["arm"] == "B":
        seen = {i for prev in rows if prev["arm"] == "B" for i in prev["group"]["read_ids"]}
        require(not seen.intersection(item["group"]["read_ids"]), "reused IDs")
    rows.append(item)


def verdict(rows):
    result = assess(rows, references(), rows[0]["binary_sha256"])
    return dict(status="pass" if result["within_overhead"] else "overhead", assessment=result)


def failure(raw, exc):
    ret = dict(status="stop", reason=f"{type(exc).__name__}: {exc}")
    try:
        row = json.loads(raw)
        ret.update({k: row[k] for k in ("status", "stage", "errno") if k in row and k != "status"})
    except (ValueError, TypeError):
        pass
    return ret


def run(expected):
    locked = BASE/"sealed.json"
    require(sha(locked) == expected, "registration")
    data = get(locked)
    dest = BASE/data["build"]
    require(data["files"] == fingerprints(dest) and sha(PLAN) == PLAN_HASH, "unsealed input")
    require(data["plan"] == design()["rows"] and get(PLAN) == design(), "schedule")
    out = BASE/"attempt-01"
    out.mkdir()
    env = environment()
    put(out/"environment.json", env)
    require(2 in env["affinity"] and env["free"] >= 64*1024**2, "preflight")
    boot, binary = env["boot_id"], data["files"]["collector203"]
    rows, raw, sent = [], b"", 0
    with (out/"requests.txt").open("xb", buffering=0) as req, \
            (out/"raw.jsonl").open("xb", buffering=0) as receipts, \
            (out/"stderr.txt").open("xb") as err, \
            subprocess.Popen([str(dest/"collector203")], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=err, bufsize=0) as child:
        case = dict(tid=child.pid, boot_id=boot, binary=binary, registration=expected)
        put(out/"case.json", case)
        try:
            proc = Path("/proc")/str(child.pid)
            for ref in data["plan"]:
                raw = b""
                require(BOOT.read_text().strip() == boot and sha(proc/"exe") == binary
                        and len(list((proc/"task").iterdir())) == 1, "process identity")
                msg = request(ref)
                req.write(msg)
                sent += 1
                require(child.stdin.write(msg) == len(msg), "short write")
                raw = read_frame(child.stdout, receipts)
                consume(raw, ref, case, rows)
            outcome = verdict(rows)
        except Exception as exc:
            outcome = failure(raw, exc)
        finally:
            child.stdin.close()
            try:
                code = child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                code = child.wait()
            tail = child.stdout.read()
            if tail:
                receipts.write(tail)
            if tail or (code and outcome["status"] != "stop"):
                outcome = dict(status="stop", reason="unexpected output or exit")
    outcome.update(accepted=len(rows), requested=sent, remaining=24-sent, exit_code=code,
                   raw_sha256=sha(out/"raw.jsonl"), requests_sha256=sha(out/"requests.txt"),
                   release_eligible=False)
    try:
        require(data["files"] == fingerprints(dest) and BOOT.read_text().strip() == boot, "postflight")
    except (OSError, ValueError) as exc:
        outcome.update(status="stop", postflight_error=str(exc))
    put(out/"result.json", outcome)
    print(json.dumps(outcome))
    require("postflight_error" not in outcome, "postflight")


def replay():
    out = BASE/"attempt-01"
    case, env, result = [get(out/(s+".json")) for s in ("case", "environment", "result")]
    require(result["release_eligible"] is False and "postflight_error" not in result, "eligibility")
    reg = get(BASE/"sealed.json")
    require(case["registration"] == sha(BASE/"sealed.json") and sha(PLAN) == PLAN_HASH, "registration")
    require(reg["files"] == fingerprints(BASE/reg["build"]) and case["binary"] == reg["files"]["collector203"]
            and case["boot_id"] == env["boot_id"] and reg["plan"] == design()["rows"], "binding")
    raw = (out/"raw.jsonl").read_bytes().splitlines(keepends=True)
    req = (out/"requests.txt").read_bytes()
    require(sha(out/"raw.jsonl") == result["raw_sha256"] and sha(out/"requests.txt") == result["requests_sha256"],
            "receipt digest")
    require(1 <= len(raw) == result["requested"] <= 24 and result["remaining"] == 24-len(raw)
            and req == b"".join(request(ref) for ref in design()["rows"][:len(raw)]), "export length/order")
    rows = []
    for i, line in enumerate(raw):
        try:
            consume(line, design()["rows"][i], case, rows)
        except ValueError as exc:
            require(i+1 == len(raw), "continued after stop")
            outcome = failure(line, exc)
            break
    else:
        require(len(rows) == 24, "partial clean prefix")
        try:
            outcome = verdict(rows)
        except ValueError as exc:
            outcome = failure(raw[-1], exc)
    if outcome.get("stage"):
        from verify203 import parse_jsonl
        check_failure(parse_jsonl(raw[-1]), design()["rows"][len(raw)-1], case)
        require(result["exit_code"] == 1, "failed worker exit")
    else:
        require(result["exit_code"] == 0, "worker exit")
    require(result["accepted"] == len(rows) and all(result[k] == v for k, v in outcome.items()), "verdict")
    print("Reproduced:", json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["build", "seal", "run", "replay"])
    parser.add_argument("value", nargs="?")
    args = parser.parse_args()
    if args.action == "replay":
        replay()
    elif args.action == "run":
        run(args.value)
    else:
        require(re.fullmatch("build-[0-9]+", args.value), "build directory")
        (build if args.action == "build" else seal)(BASE/args.value)
