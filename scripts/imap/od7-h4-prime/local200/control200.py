"""§200. One local C1 OFF calibration, exclusive evidence paths and no retries."""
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

BASE = Path("target/od7-pipeline-075/section-200")
TEST = "imap_od7::i5::local189::local194::cpu198::loaded200::local200_processes"
PLAN = "42af1c5fc58577e836e3c01d7f2399510669ae553ba6a60fd86a0764449c003f"
SERVER_PIN = "ad05b39e312dc47fd9d409c5a5bc3c135c57b8ea0d3eefca9f6744163c27f005"
ARGS = [str(BIN), TEST, "--exact", "--ignored", "--nocapture", "--test-threads=1"]
LIMIT = 150
REFERENCE = BASE.with_name("section-199") / "attempt-02/evidence/cpu-198/preflight.json"
REFERENCE_PIN = "6047b07dd52c756d395245bb2e9fcd43ef81f86cb3661890012700eabe56e05d"


def identity():
    files = [HERE / "loaded200.py", HERE / "control200.py"]
    for folder, names in (("local199", ("idle199",)), ("local195", ("place", "control")), ("local194", ("reader",)),
                          ("local198", ("observer198",)), ("local197", ("anchors197", "snapshot197", "edges197"))):
        files.extend(HERE.parent / folder / (name + ".py") for name in names)
    return {p.relative_to(HERE.parent).as_posix(): sha(p) for p in files}


def space():
    result = {}
    for folder, kind in [(BASE, None), (Path("/dev/shm"), "tmpfs"), (Path("/var/tmp"), "ext4")]:
        fs = output("findmnt", "-n", "-o", "FSTYPE", "-T", str(folder.resolve()))
        free = shutil.disk_usage(folder).free
        storage(fs, free, kind or fs, 0 if kind == "tmpfs" else 256 * 1024**2)
        result[str(folder)] = [fs, free]
    return result


def wait_child(child, helper, root, started, cancelled):
    try:
        while child.poll() is None:
            if cancelled or helper.poll() not in (0, None) or time.monotonic() - started > LIMIT:
                break
            time.sleep(0.05)
    finally:
        finish_child(child, root)


def finish_child(child, root):
    if child.poll() is None:
        try:
            (root / "stop").touch()
        except OSError as error:
            print("cannot publish stop:", error, file=sys.stderr)
        try:
            child.wait(timeout=20)
        except sp.TimeoutExpired:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait()


def launch(args, env, root, dest, cancelled=()):
    with (root / "fixture.log").open("xb") as log, (root / "placement.log").open("xb") as plog:
        started = time.monotonic()
        require(not cancelled, "cancelled before launch")
        child = sp.Popen(args, env=env, stdout=log, stderr=sp.STDOUT, start_new_session=True)
        helper = None
        try:
            helper = sp.Popen([sys.executable, "-B", str(HERE.parent / "local195/place.py"),
                               str(root), "--controller-pid", str(child.pid)],
                              env=env, stdout=plog, stderr=sp.STDOUT)
            wait_child(child, helper, root, started, cancelled)
        finally:
            finish_child(child, root)
            if helper is not None and helper.poll() is None:
                try:
                    helper.wait(timeout=2)
                except sp.TimeoutExpired:
                    helper.kill()
                    helper.wait()
            write(dest / "exit.json", dict(pid=child.pid, fixture=child.returncode,
                  placement=helper.returncode if helper else None, cancelled=cancelled, duration_s=time.monotonic()-started))
    require(not cancelled and child.returncode == helper.returncode == 0, "process or placement failed")


def run_once(args, env, root, diag, dest, *, start=launch, transfer=export):
    require(args == [str(BIN), TEST, "--exact", "--ignored", "--nocapture", "--test-threads=1"]
            and env.get("OD7_200_MODE") == "cpu200"
            and not any(k.startswith(("OD7_194_", "OD7_198_", "OD7_199_", "OD7_LOCAL_189_")) for k in env),
            "single calibration entry only")
    reg = root / "cpu200-registration.json"
    require(sha(reg) == env.get("OD7_200_PIN") == sha(dest / "registration.json"), "registration pin")
    spec = json.loads(reg.read_bytes())
    require(spec["blocks"] == ["OFF"] and spec["position"] == "cpu200"
            and spec["release_eligible"] is False, "ordinary series not permitted")
    write(dest / "started.json", dict(utc_ns=time.time_ns(), input_sha256=sha(reg)))
    try:
        start(args, env, root, dest)
    finally:
        pin = transfer(root, diag, dest)
        require(pin is None and not (root / "h6-series.json").exists(), "unexpected workload series")
    require((root / "calibration200.json").is_file() and not (root / "stop").exists()
            and [p.name for p in root.glob("block-*")] == ["block-001"]
            and not (root / "cpu-198/index.json").exists()
            and (root / "cpu-198/calibration-index.json").is_file(),
            "missing or extra block, stopped fixture or foreign index")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--helper-pin", required=True)
    parser.add_argument("--fixture", required=True)
    parser.add_argument("--inner", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    os.umask(0o077)
    suffix = "01"
    dest = BASE / ("attempt-" + suffix)
    root = Path("/var/tmp/od7-local-200") / ("run-" + suffix)
    diag = Path("/dev/shm/od7-local-200-run-" + suffix)
    require(not any(p.exists() for p in (dest, root, diag)), "attempt exists")
    if not args.inner:
        os.environ["OD7_OUTER_NET"] = str(os.stat("/proc/self/ns/net").st_ino)
        os.execvp("unshare", ["unshare", "-Urn", sys.executable, "-B", *sys.argv, "--inner"])
    require(os.sched_getaffinity(0) == set(range(8)), "unexpected CPUs")
    capacity = space()
    require(sha(BIN) == args.fixture and sha(SERVER) == SERVER_PIN, "binary mismatch")
    require(TEST + ": test" in output(str(BIN), "--list", "--ignored").splitlines(), "missing entry")
    sources = identity()
    require(sources["local200/loaded200.py"] == args.helper_pin, "observer differs from tested file")
    require(sha(REFERENCE) == REFERENCE_PIN, "idle reference changed")
    net, state = network()
    config = dict(OD7_200_ROOT=str(root), OD7_200_MODE="cpu200", OD7_156_DIR=str(diag),
                  OD7_LOCAL_190_TRACE="1", OD7_LOCAL_SCOPE="role191", OD7_LOCAL_191_LEADER="2",
                  HYDRACACHE_RUN_DAEMON_PROCESS_E2E="1")
    record = dict(schema_version=1, scope="cpu200", position="cpu200", blocks=["OFF"],
                  timeout_ms=5000, deadline_s=LIMIT, lead_ms=20, warmup_s=2, window_s=30,
                  thresholds_ms=dict(init=1000, prepared=20, before=20, after=20, flush=10,
                                     post_gap=16, pre_gap=40, sweep=16),
                  limits=dict(max_sweep_ns=16_000_000, max_extra_ns=40_000_000),
                  clock="CLOCK_MONOTONIC", placement="C", s2=True, leader=2, term=1, map_sha256=R11,
                  space=capacity, reserve_mib=64, reference_sha256=REFERENCE_PIN, net=net, environment=config, argv=ARGS,
                  fixture_sha256=args.fixture, server_sha256=SERVER_PIN, plan_sha256=PLAN,
                  boot_sha256=sha(Path("/proc/sys/kernel/random/boot_id")),
                  helper=str(HERE / "loaded200.py"), helper_sha256=sources["local200/loaded200.py"],
                  sources=sources, seed=75007, value_bytes=128, release_eligible=False, utc_ns=time.time_ns())
    dest.mkdir()
    root.mkdir(parents=True)
    diag.mkdir()
    write(dest / "registration.json", record)
    shutil.copyfile(dest / "registration.json", root / "cpu200-registration.json")
    shutil.copyfile(REFERENCE, root / "reference199.json")
    config["OD7_200_PIN"] = sha(dest / "registration.json")
    (root / "net-start.txt").write_text(state)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OD7_", "HYDRACACHE_", "PYTHON"))}
    cancelled = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda signum, frame: cancelled.append(signum))
    try:
        run_once(ARGS, {**env, **config}, root, diag, dest,
                 start=lambda *values: launch(*values, cancelled=cancelled))
    finally:
        (dest / "net-end.txt").write_text(net_state())
        write(dest / "space-end.json", space())
    require(identity() == sources and sha(BIN) == args.fixture and sha(SERVER) == SERVER_PIN, "drift")
    print("one calibration exported", dest.name, sha(dest / "source.json"))


if __name__ == "__main__":
    main()
