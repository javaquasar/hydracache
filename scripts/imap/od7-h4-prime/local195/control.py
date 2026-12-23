"""Local-only §195. One registered C series, no automatic retries or ON support."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess as sp
import sys
import time

from place import R11, require

HERE = Path(__file__).resolve().parent
DATA = Path("target/od7-pipeline-075/section-195")
PREV = DATA.parent / "section-194"
KIT = Path("docs/testing/imap/0.75/od7-local-194/verification.json")
BASE = Path("/var/tmp/od7-local-188-target/release")
SERVER = BASE / "hydracache-server"
BIN = BASE / "deps/hc2_daemon_process-9b868ee8c1e2c32f"
TEST = "imap_od7::i5::local189::local189_processes"
ARGS = [str(BIN), TEST, "--exact", "--ignored", "--nocapture", "--test-threads=1"]
PORTS = [18525, 26211, 24747]
RESERVE = 64 * 1024**2
LIMIT = 600


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def write(path, data):
    with path.open("x", encoding="utf-8") as f:
        json.dump(data, f, indent=2, sort_keys=True)
        f.write("\n")


def output(*args):
    return sp.check_output(args, text=True).strip()


def storage(kind, free, expected, extra=0):
    require(kind == expected, f"need {expected}, found {kind}")
    require(free >= RESERVE + extra, f"space below reserve plus {extra}")


def capacity():
    result = {}
    for path, kind, extra in [(Path("/var/tmp"), "ext4", 512 * 1024**2),
                              (Path("/dev/shm"), "tmpfs", 0), (DATA, None, 512 * 1024**2)]:
        free = shutil.disk_usage(path).free
        actual = output("findmnt", "-n", "-o", "FSTYPE", "-T", str(path.resolve()))
        storage(actual, free, kind or actual, extra)
        result[str(path)] = [actual, free]
    return result


def network():
    require(os.getuid() == 0 and os.stat("/proc/self/ns/net").st_ino !=
            int(os.environ["OD7_OUTER_NET"]), "need isolated namespace")
    require(len(output("ip", "-o", "link").splitlines()) == 1
            and ": lo:" in output("ip", "-o", "link"), "loopback only")
    commands = ["ip link set lo up",
                "tc qdisc add dev lo root handle 1: prio bands 3 priomap" + " 0" * 16,
                "tc qdisc add dev lo parent 1:3 handle 30: netem delay 100us"]
    for port in PORTS:
        for direction in ("sport", "dport"):
            commands.append("tc filter add dev lo protocol ip parent 1: prio 1 u32 "
                            f"match ip protocol 6 0xff match ip {direction} {port} 0xffff flowid 1:3")
    for cmd in commands:
        sp.run(cmd.split(), check=True)
    state = net_state()
    require(("delay 100us" in state or "delay 99us" in state) and state.count("flowid 1:3") == 6, "netem setup")
    return commands, state


def net_state():
    return output("tc", "-s", "qdisc", "show", "dev", "lo") + "\n" + output(
        "tc", "filter", "show", "dev", "lo") + "\n"


def manifest(root):
    result = {}
    for folder, dirs, names in os.walk(root, onerror=raise_error):
        if "private" in dirs:
            dirs.remove("private")
        for name in dirs + names:
            path = Path(folder) / name
            require(not path.is_symlink(), "unexpected link")
        for name in names:
            path = Path(folder) / name
            require(path.is_file() and path.suffix not in {".pem", ".key", ".p12"}
                    and name not in {"cluster-token", "r9-registration.json"}, "unexpected file")
            result[path.relative_to(root).as_posix()] = [path.stat().st_size, sha(path)]
    return result


def raise_error(error):
    raise error


def export(root, diag, dest):
    sources = {"diag": diag, "evidence": root}
    before = {name: manifest(path) for name, path in sources.items()}
    pin = before["evidence"].get("h6-series.json", [0, None])[1]
    write(dest / "source.json", {"series_sha256": pin, "files": before})
    for name, path in sources.items():
        target = dest / name
        target.mkdir()
        for rel, (size, _) in before[name].items():
            storage("local", shutil.disk_usage(dest).free, "local", size)
            (target / rel).parent.mkdir(exist_ok=True, parents=True)
            shutil.copyfile(path / rel, target / rel)
        require(manifest(target) == before[name] == manifest(path), "transfer differs: " + name)
    write(dest / "export.json", {"series_sha256": pin, "verified": True,
                                "source_sha256": sha(dest / "source.json")})
    return pin


def identity():
    old = json.loads(KIT.read_bytes())
    expected = json.loads((PREV / "coordinator/before.json").read_bytes())
    expected.update({k: v["after"] for k, v in old["rust_files"].items()})
    rust = {p.as_posix(): sha(p) for p in Path("crates").rglob("*.rs")}
    require(rust == expected, "different Rust inputs since §194")
    binaries = {str(p): sha(p) for p in (SERVER, BIN)}
    for path in (SERVER, BIN):
        require(binaries[str(path)] == old["binaries"][path.name]["sha256"], "binary changed")
    files = [Path("Cargo.toml"), Path("Cargo.lock"), KIT, *Path("crates").rglob("Cargo.toml")]
    for folder in (HERE, HERE.parent / "local194", HERE.parent / "local193",
                   HERE.parents[1] / "od7-h56/h6"):
        files.extend(p.relative_to(Path.cwd()) for p in folder.glob("*.py"))
    return {"rust": rust, "builds": binaries, "inputs": {str(p): sha(p) for p in files}}


def execute(dest, root, diag, env):
    with (root / "fixture.log").open("xb") as log, (root / "place.log").open("xb") as helper:
        started = time.monotonic()
        child = sp.Popen(ARGS, env=env, stdout=log, stderr=sp.STDOUT, start_new_session=True)
        try:
            place = sp.run([sys.executable, "-B", str(HERE / "place.py"), str(root),
                            "--controller-pid", str(child.pid)], env=env,
                           stdout=helper, stderr=sp.STDOUT, timeout=100)
            code = child.wait(timeout=max(1, LIMIT - (time.monotonic() - started)))
            write(dest / "exit.json", {"placement": place.returncode, "fixture": code,
                                       "pid": child.pid, "duration_s": time.monotonic() - started})
            return code or place.returncode
        finally:
            if child.poll() is None:
                (root / "stop").touch()
                try:
                    child.wait(timeout=10)
                except sp.TimeoutExpired:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["check", "aa"])
    parser.add_argument("--attempt", type=int, default=1, choices=range(1, 100))
    parser.add_argument("--inner", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    os.umask(0o077)
    suffix = f"{args.attempt:02}"
    root = Path("/var/tmp/od7-local-195") / ("run-" + suffix)
    diag = Path("/dev/shm/od7-local-195-run-" + suffix)
    dest = DATA / ("attempt-" + suffix)
    require(not any(p.exists() for p in (dest, root, diag)), "attempt already exists")
    if "--inner" not in sys.argv:
        os.environ["OD7_OUTER_NET"] = str(os.stat("/proc/self/ns/net").st_ino)
        os.execvp("unshare", ["unshare", "-Urn", sys.executable, "-B", *sys.argv, "--inner"])
    require(os.sched_getaffinity(0) == set(range(8)), "expected CPUs 0-7")
    space = capacity()
    commands, state = network()
    print(state, flush=True)
    require(TEST + ": test" in output(str(BIN), "--list", "--ignored").splitlines(), "test entry")
    inputs = identity()
    config = {"OD7_LOCAL_190_TRACE": "1", "OD7_LOCAL_191_LEADER": "2",
              "OD7_LOCAL_189_ROOT": str(root), "OD7_LOCAL_SCOPE": "role191",
              "HYDRACACHE_RUN_DAEMON_PROCESS_E2E": "1", "OD7_194_POSITION": "aa",
              "OD7_156_DIR": str(diag)}
    record = {"inputs": inputs, "argv": ARGS, "net": commands, "timeout_s": LIMIT,
              "environment": config, "R11": R11, "leader": 2, "seed": 75007, "value_bytes": 128,
              "slots": 100000, "warmup_s": 2, "window_s": 30, "blocks": ["OFF"] * 8,
              "pairs": [[1, 2], [3, 4], [5, 6], [7, 8]], "tolerance_percent": 5,
              "machine": sha(Path("/etc/machine-id")), "boot": sha(Path("/proc/sys/kernel/random/boot_id")),
              "space": space, "utc_ns": time.time_ns(), "release_eligible": False}
    if args.action == "check":
        print(json.dumps({**record, "inputs": inputs["builds"]}, indent=2))
        return 0
    dest.mkdir()
    root.mkdir(parents=True)
    diag.mkdir()
    write(dest / "registration.json", record)
    (root / "net-start.txt").write_text(state)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OD7_", "HYDRACACHE_"))}
    try:
        code = execute(dest, root, diag, {**env, **config})
    finally:
        try:
            (root / "net-end.txt").write_text(net_state())
        finally:
            pin = export(root, diag, dest)
            print("exported", dest, "series", pin)
    require(inputs == identity(), "source or binary drift")
    require(code == 0 and pin is not None, "failed fixture or absent series")
    return 0


if __name__ == "__main__":
    sys.exit(main())
