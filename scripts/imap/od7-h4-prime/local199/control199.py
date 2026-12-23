"""§199. One explicitly selected local idle test. No path to a data workload."""
import argparse
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess as sp
import sys
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "local195"))
from control import BIN, SERVER, export, sha, write, require, output, network, net_state, storage
from place import R11

BASE = Path("target/od7-pipeline-075/section-199")
TEST = "imap_od7::i5::local189::local194::cpu198::idle199::local199_processes"
PLAN = "42af1c5fc58577e836e3c01d7f2399510669ae553ba6a60fd86a0764449c003f"
SERVER_PIN = "ad05b39e312dc47fd9d409c5a5bc3c135c57b8ea0d3eefca9f6744163c27f005"
ARGS = [str(BIN), TEST, "--exact", "--ignored", "--nocapture", "--test-threads=1"]
LIMIT = 150


def identity():
    files = [HERE / "idle199.py", HERE / "control199.py"]
    for folder, names in (("local195", ("place", "control")), ("local194", ("reader",)),
                          ("local198", ("observer198",)), ("local197", ("anchors197", "snapshot197", "edges197"))):
        files.extend(HERE.parent / folder / (name + ".py") for name in names)
    return {p.relative_to(HERE.parent).as_posix(): sha(p) for p in files}


def space():
    result = {}
    for folder, kind in [(BASE, None), (Path("/dev/shm"), "tmpfs"), (Path("/var/tmp"), "ext4")]:
        fs = output("findmnt", "-n", "-o", "FSTYPE", "-T", str(folder.resolve()))
        free = shutil.disk_usage(folder).free
        storage(fs, free, kind or fs, 0 if kind == "tmpfs" else 128 * 1024**2)
        result[str(folder)] = [fs, free]
    return result


def launch(args, env, root, dest):
    with (root / "fixture.log").open("xb") as log, (root / "placement.log").open("xb") as plog:
        started = time.monotonic()
        child = sp.Popen(args, env=env, stdout=log, stderr=sp.STDOUT, start_new_session=True)
        helper = None
        try:
            helper = sp.Popen([sys.executable, "-B", str(HERE.parent / "local195/place.py"),
                               str(root), "--controller-pid", str(child.pid)],
                              env=env, stdout=plog, stderr=sp.STDOUT)
            while child.poll() is None:
                if helper.poll() not in (0, None) or time.monotonic() - started > LIMIT:
                    (root / "stop").touch()
                    break
                time.sleep(0.05)
            child.wait(timeout=12)
        finally:
            if child.poll() is None:
                os.killpg(child.pid, signal.SIGKILL)
                child.wait()
            if helper is not None and helper.poll() is None:
                try:
                    helper.wait(timeout=2)
                except sp.TimeoutExpired:
                    helper.kill()
                    helper.wait()
            write(dest / "exit.json", dict(pid=child.pid, fixture=child.returncode,
                  placement=helper.returncode if helper else None, duration_s=time.monotonic()-started))
    require(child.returncode == helper.returncode == 0, "process or placement failed")


def run_idle(args, env, root, diag, dest, *, start=launch, transfer=export):
    require(args == [str(BIN), TEST, "--exact", "--ignored", "--nocapture", "--test-threads=1"]
            and env.get("OD7_199_MODE") == "idle199"
            and not any(k.startswith(("OD7_194_", "OD7_198_", "OD7_LOCAL_189_")) for k in env),
            "idle entry only")
    try:
        start(args, env, root, dest)
    finally:
        pin = transfer(root, diag, dest)
        require(pin is None and not (root / "h6-series.json").exists(), "unexpected workload series")
    require((root / "idle199.json").is_file() and not (root / "stop").exists()
            and not any((root / "commands").iterdir()) and not any((root / "i5-native").iterdir())
            and not list(root.glob("block-*")) and not (root / "cpu-198/index.json").exists()
            and {p.name for p in (root / "results").iterdir()} == {f"ready-{i}.json" for i in range(3)},
            "unexpected workload evidence or missing idle receipt")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--attempt", required=True, type=int, choices=range(1, 100))
    parser.add_argument("--fixture", required=True)
    parser.add_argument("--inner", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    os.umask(0o077)
    suffix = f"{args.attempt:02}"
    dest = BASE / ("attempt-" + suffix)
    root = Path("/var/tmp/od7-local-199") / ("run-" + suffix)
    diag = Path("/dev/shm/od7-local-199-run-" + suffix)
    require(not any(p.exists() for p in (dest, root, diag)), "attempt exists")
    if not args.inner:
        os.environ["OD7_OUTER_NET"] = str(os.stat("/proc/self/ns/net").st_ino)
        os.execvp("unshare", ["unshare", "-Urn", sys.executable, "-B", *sys.argv, "--inner"])
    require(os.sched_getaffinity(0) == set(range(8)), "unexpected CPUs")
    capacity = space()
    require(sha(BIN) == args.fixture and sha(SERVER) == SERVER_PIN, "binary mismatch")
    require(TEST + ": test" in output(str(BIN), "--list", "--ignored").splitlines(), "missing entry")
    net, state = network()
    sources = identity()
    config = dict(OD7_199_ROOT=str(root), OD7_199_MODE="idle199", OD7_156_DIR=str(diag),
                  OD7_LOCAL_190_TRACE="1", OD7_LOCAL_SCOPE="role191", OD7_LOCAL_191_LEADER="2",
                  HYDRACACHE_RUN_DAEMON_PROCESS_E2E="1")
    record = dict(schema_version=1, scope="idle199", repeats=8, timeout_ms=5000, deadline_s=LIMIT,
                  lead_ms=20, idle_ms=1000, order=["before", "idle", "after", "flush"],
                  limits=dict(max_sweep_ns=1_000_000_000, max_extra_ns=2_000_000_000),
                  clock="CLOCK_MONOTONIC", placement="C", s2=True, leader=2, term=1, map_sha256=R11,
                  space=capacity, reserve_mib=64, net=net, environment=config, argv=ARGS,
                  fixture_sha256=args.fixture, server_sha256=SERVER_PIN, plan_sha256=PLAN,
                  boot_sha256=sha(Path("/proc/sys/kernel/random/boot_id")),
                  helper=str(HERE / "idle199.py"), helper_sha256=sources["local199/idle199.py"],
                  sources=sources, issued=0, release_eligible=False, utc_ns=time.time_ns())
    dest.mkdir()
    root.mkdir(parents=True)
    diag.mkdir()
    write(dest / "registration.json", record)
    shutil.copyfile(dest / "registration.json", root / "idle-registration.json")
    config["OD7_199_PIN"] = sha(dest / "registration.json")
    (root / "net-start.txt").write_text(state)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OD7_", "HYDRACACHE_", "PYTHON"))}
    try:
        run_idle(ARGS, {**env, **config}, root, diag, dest)
    finally:
        (dest / "net-end.txt").write_text(net_state())
        write(dest / "space-end.json", space())
    require(identity() == sources and sha(BIN) == args.fixture and sha(SERVER) == SERVER_PIN, "drift")
    print("idle probe exported", dest.name, sha(dest / "source.json"))


if __name__ == "__main__":
    main()
