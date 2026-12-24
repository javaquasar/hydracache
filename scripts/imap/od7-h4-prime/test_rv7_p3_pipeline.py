"""Rehearse fixed V2 supervision with copied V3 evidence and inert Linux processes."""

from collections import Counter
from dataclasses import replace
import gzip
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

import rv7_v3 as v3
import rv7_observer as counters
import rv7_p3 as fixed
from rv7_supervisor import FORCED_END
from rv7_v2_export import RESERVE, inventory
from read_grid import canonical, read
from test_rv7_v2_export import edit


HERE = Path(__file__).resolve().parent
READBACK = HERE.parents[2] / "target/od7-pipeline-075/v3-scout-01/results-01-readback"


def fixture_plan(archive):
    source = archive / "export"
    grid = read(source / "grid.json")
    measurement, _ = (source / "build.txt").read_text(encoding="ascii").splitlines()
    registration = dict(
        id=uuid4().hex,
        not_before_unix_ms=grid["not_before_unix_ms"],
        expires_unix_ms=grid["expires_unix_ms"],
        build_sha256=list(bytes.fromhex(grid["build_sha256"])),
        members=[dict(node_id=m["node_id"], generation=m["generation"], address=m["cluster_addr"],
                      tls_name=m["tls_name"], leaf_sha256=list(bytes.fromhex(m["tls_leaf_sha256"])))
                 for m in grid["members"]],
    )
    return dict(run_id=registration["id"], registration_sha256=hashlib.sha256(canonical(registration)).hexdigest(),
                member_binary_sha256=grid["build_sha256"], measurement_binary_sha256=measurement.split()[0],
                measurement_binary=sys.executable)


def bind_export(root, archive, run_id, registration, pids, *, rebind=None):
    ignored = ["128-saturation*"]
    if rebind is not None:
        ignored.append("build.txt")
    shutil.copytree(archive / "export", root, dirs_exist_ok=True, ignore=shutil.ignore_patterns(*ignored))
    grid = read(root / "grid.json")
    old_registration = grid["registration_sha256"].encode("ascii")
    grid.update(registration_id=run_id, registration_sha256=registration)
    for slot, member in enumerate(grid["members"]):
        pid = pids[slot]
        member.update(pid=pid)
        member["s2_listener"].update(pid=pid, registration_sha256=registration)
        for name in (f"listeners/ready-{slot}", f"results/ready-{slot}", *(f"results/{i}-{slot}" for i in range(3))):
            edit(root / f"{name}.json", lambda row: row.update(pid=pid, registration_sha256=registration))
        edit(root / f"commands/{slot}.json", lambda row: row.update(registration_sha256=registration))
    if rebind is not None:
        rebind(grid)
    (root / "grid.json").write_bytes(canonical(grid))
    for phase in fixed.LOADS:
        for name in ("admission", "phase"):
            path = root / f"i5-native/128-{phase}/{name}.json"
            path.write_bytes(path.read_bytes().replace(old_registration, registration.encode("ascii")))
    return grid


def fixed_events(source, grid):
    """Keep archived timing and outcomes, subtract the excluded SDK prefix."""
    excluded = [dict(submitted=0, completed=0) for _ in range(3)]
    with source.open(encoding="utf-8") as lines:
        for row in map(json.loads, lines):
            if row.get("phase", "").startswith("saturation-"):
                if row["event"] == "drained":
                    excluded = row["sdk"]
                continue
            if row["event"] == "identity":
                row.update(run_id=grid["registration_id"], registration_sha256=grid["registration_sha256"],
                           member_pids=[m["pid"] for m in grid["members"]])
            if row["event"] == "status":
                row["pid"] = grid["members"][row["slot"]]["pid"]
            for entry, offset in zip(row.get("sdk", ()), excluded):
                for key in ("submitted", "completed"):
                    entry[key] -= offset[key]
            yield row


def expects_ack(event):
    return event["event"] in ("identity", "preload_end", "drained", "complete") or (
        event["event"] == "status" and event["label"] == "native-before" and event["slot"] == 2)


def admin_body(state, mode, slot, *, clients=None, late=False):
    if clients is not None:
        return json.dumps(dict(schema_version=1, data=dict(
            clients, schema_version=1, protocols=[dict(clients, protocol="hc2")])))
    direct = state["direct"][slot] + int(late)
    imap = dict(zip(counters.IMAP_FIELDS, (direct, 0, 0, 0)))
    p3 = dict.fromkeys(counters.P3_FIELDS, 0)
    p3.update(enabled=int(mode == "p3"))
    if slot == 0:
        p3.update(admitted_pairs_total=state["pairs"], completed_pairs_total=state["pairs"],
                  started_followers_before_head_ready_total=state["pairs"], serial_busy_total=state["fallback"])
    body = [f"hydracache_imap_{key} {n}" for key, n in imap.items()]
    body.extend(f"{counters.P3_PREFIX}{key} {n}" for key, n in p3.items())
    body.extend(f'{counters.P3_PREFIX}{counters.P3_REASON_FIELD}{{reason="{key}"}} 0' for key in counters.P3_REASONS)
    return "\n".join(body)


def simulate_worker(*, bind=bind_export, acknowledge=None):
    env = os.environ
    root = Path(env["OD7_RV7_V3_ROOT"])
    pids = tuple(map(int, env["OD7_RV7_V3_MEMBER_PIDS"].split(",")))
    archive = Path(env["OD7_P3_READBACK"])
    fault = env["RV7_TEST_FAULT"]
    mode = env["OD7_RV7_V3_COMPARISON"]
    profile = read(root / "comparison.json")
    if mode != profile["mode"] or env["OD7_RV7_V3_REGISTRATION_SHA256"] != profile["registration_sha256"]:
        raise ValueError("measurement environment differs from comparison")
    grid = bind(root, archive, profile["run_id"], profile["registration_sha256"], pids)
    source = root / "private/readback-events.jsonl"
    shutil.copyfile(archive / "scout/events.jsonl", source)
    events = list(fixed_events(source, grid))
    if fault == "terminal":
        last_terminal = max(i for i, event in enumerate(events) if event["event"] == "terminal")
        del events[last_terminal]

    # Derive the simulated admin counts from the standalone plans, independently of SDK totals.
    puts = Counter(row["primary"] for row in grid["owners"])
    gets = {label: Counter(row["endpoint"] for row in read(root / f"i5-native/128-{label}/plan.json")["slots"])
            for label in fixed.LOADS}
    direct = Counter()
    pairs = fallback = 0
    with socket.socket(socket.AF_UNIX) as channel:
        channel.settimeout(30)
        channel.connect(str(root / "private/v2.sock"))
        with channel.makefile("rwb") as stream:
            for event in events:
                kind = event["event"]
                barrier = expects_ack(event)
                if barrier:
                    if kind == "preload_end":
                        direct.update(puts)
                    if kind == "drained":
                        direct.update(gets[event["phase"]])
                        if mode == "p3" and event["phase"] in fixed.LOADS[1:]:
                            pairs += 1
                            fallback += int(fault == "fallback")
                    pending = root / "private/.admin.json"
                    pending.write_bytes(canonical(dict(
                        kind=kind, direct=[direct[s] for s in range(3)], pairs=pairs, fallback=fallback)))
                    pending.replace(root / "private/admin.json")
                stream.write(canonical(event) + b"\n")
                if barrier:
                    stream.flush()
                    if acknowledge is None:
                        ok = stream.readline() == b"OK\n"
                    else:
                        ok = acknowledge(channel, event, time.monotonic_ns())
                    if not ok:
                        raise SystemExit(75)
                    if kind == "preload_end" and fault == "crash":
                        raise SystemExit(73)
            if fault == "no-eof":
                time.sleep(120)
            if fault == "late-eof":
                time.sleep(0.65)
    if fault == "mode":
        edit(root / "comparison.json", lambda row: row.update(mode="sequential"))
    if fault == "no-exit":
        time.sleep(120)


def retained_journal(path):
    """Retain the supervisor decisions without copying the archive or full receipts."""
    with path.open(encoding="utf-8") as source:
        for row in map(json.loads, source):
            safe = {key: row[key] for key in ("event", "slot", "pid", "returncode", "signal", "signal_sent")
                    if key in row}
            if "receipt" in row:
                receipt = row["receipt"]
                safe["receipt"] = {key: receipt[key] for key in ("issued", "terminal", "files", "release_eligible")}
                safe["receipt"]["phases"] = [p["label"] for p in receipt["phases"]]
            yield safe


def retain_artifact(case, summary, base):
    folder = os.environ.get("RV7_INTEGRATION_ARTIFACT")
    if folder:
        path = Path(folder) / "p3-pipeline"
        path.mkdir(parents=True, exist_ok=True)
        output = Path(tempfile.mkdtemp(prefix=case + "-", dir=path))
        v3.write_new(output / "summary.json", summary)
        for name in ("owner.jsonl", "barriers.json", "public-manifest.json", "watch.jsonl",
                     "final-counters.json", "disconnected.json"):
            if (base / name).is_file():
                shutil.copyfile(base / name, output / name)
        # The stream holds synthetic identities, archived timing/status and operation IDs.
        if (base / "events.jsonl").is_file():
            with (base / "events.jsonl").open("rb") as source, gzip.open(output / "events.jsonl.gz", "xb", compresslevel=1) as target:
                shutil.copyfileobj(source, target)


@unittest.skipUnless(sys.platform == "linux" and hasattr(os, "pidfd_open")
                     and hasattr(signal, "pidfd_send_signal"), "requires Linux pidfds")
class FixedPipelineTests(unittest.TestCase):
    def setUp(self):
        self.archive = Path(os.environ.get("OD7_P3_READBACK", READBACK)).resolve()
        for name in ("export/grid.json", "scout/events.jsonl"):
            if not (self.archive / name).is_file():
                if "OD7_P3_READBACK" in os.environ:
                    self.fail(f"OD7_P3_READBACK is missing {name}")
                self.skipTest("local V3 scout readback unavailable")

    def run_scenario(self, position, fault="", reason=""):
        with tempfile.TemporaryDirectory(prefix="rv7p3-", dir="/tmp") as scratch:
            base = Path(scratch)
            root, dest = base / "run", base / "copy"
            for path in (root / "private/s2", root / "private/cluster"):
                path.mkdir(parents=True, mode=0o700)
            plan = fixture_plan(self.archive)
            profile = fixed.registration(plan, position)
            mode = profile["mode"]
            v3.write_new(root / "comparison.json", profile)
            (root / "comparison.json").chmod(0o600)
            owner = v3.Owner(run_id=plan["run_id"], registration_sha256=plan["registration_sha256"],
                             disposable_synthetic=True, journal=base / "owner.jsonl", comparison=profile)
            launch = [v3.Command([sys.executable, "-B", "-c", "import time; time.sleep(120)"],
                                 {"HC_OD7_P3_MODE": mode}, base / f"member-{i}.log") for i in range(3)]
            self.exercise(base, root, dest, plan, launch, owner, profile, fault, reason)

    def exercise(self, base, root, dest, plan, launch, owner, profile, fault, reason):
        mode = profile["mode"]
        grid = read(self.archive / "export/grid.json")
        ports = [int(member["admin_addr"].rsplit(":", 1)[1]) for member in grid["members"]]
        worker, statvfs, send_signal = v3.worker, os.statvfs, signal.pidfd_send_signal
        job_path = base / "measure.log"
        sample = dict(begin_ns=time.monotonic_ns(), private_inode=1, psched="000003e8 00000040 000f4240 3b9aca00",
                      effective_delay_ns=100000, drops=0, bytes=0, packets=0)
        sample["end_ns"] = time.monotonic_ns()
        watch = v3.Watch(base, dest, {"private_inode": 1, "initial": sample}, 2**63)

        def inert_worker(binary, directory, operation, **fields):
            job = worker(binary, directory, operation, **fields)
            self.assertEqual(job.env["OD7_RV7_V3_COMPARISON"], mode)
            return replace(job, argv=[sys.executable, "-B", str(HERE / Path(__file__).name), "--simulate-fixed"],
                           env=dict(job.env, OD7_P3_READBACK=str(self.archive), RV7_TEST_FAULT=fault), log=job_path)

        def get(port, path, headers):
            slot = ports.index(port)
            state = read(root / "private/admin.json")
            if path == counters.CLIENT_PATH:
                self.assertEqual(headers, counters.READ_HEADERS)
                closed = owner._measurement.returncode == 0
                totals = counters.CLOSED if closed else counters.OPEN
                return admin_body(state, mode, slot, clients=totals)
            self.assertEqual((path, headers), ("/metrics", {}))
            if fault == "stop" and state["kind"] == "preload_end":
                (root / "stop").touch(mode=0o600)
            return admin_body(state, mode, slot, late=fault == "late" and slot == 0 and dest.is_dir())

        def verify_network(setup, samples, windows, observed_ports):
            self.assertIn(len(windows), (1, 4))
            self.assertEqual(observed_ports, v3.PORTS[:3])
            self.assertTrue(all(start < end for start, end in windows))
            if fault == "copy" and len(windows) == 4:
                (dest / "comparison.json").write_text("{}", encoding="ascii")
            return {"windows": len(windows), "simulated": True}

        def simulated_space(path):
            if Path(path).is_relative_to(base):
                reduced = fault == "reserve" and (base / "final-counters.json").is_file()
                return SimpleNamespace(f_bavail=RESERVE - 1 if reduced else 4 << 30, f_frsize=1)
            return statvfs(path)

        def send_owned(fd, sig):
            self.assertIn(fd, [m.pidfd.fileno() for m in owner._members if not m.pidfd.closed])
            self.assertEqual(sig, signal.SIGKILL)
            send_signal(fd, sig)

        def network_sample():
            return dict(sample, begin_ns=time.monotonic_ns(), end_ns=time.monotonic_ns())

        record = owner._record

        def inject(event, **fields):
            record(event, **fields)
            if event == "termination_authorized":
                if fault == "manifest":
                    (base / "public-manifest.json").write_bytes(b"[]\n")
                if fault == "watch":
                    original = base / "watch.jsonl"
                    # Preserve the name and bytes but disconnect the monitor's file descriptor.
                    original.rename(base / "original-watch.jsonl")
                    shutil.copyfile(base / "original-watch.jsonl", original)
                if fault == "events":
                    (base / "events.jsonl").write_bytes(b"{}\n")
            if event == "member_termination" and fields["slot"] == 0:
                if fault == "second-copy":
                    (dest / "comparison.json").write_bytes(b"{}\n")
                if fault == "second-stop":
                    (root / "stop").touch(mode=0o600)

        try:
            with patch.object(v3, "check_launch") as checked, patch.object(v3, "worker", inert_worker), \
                    patch.object(v3, "grid_threads", return_value=[]), patch.object(v3, "owned_endpoints"), \
                    patch.object(v3.netns, "sample", network_sample), patch.object(v3.netns, "_check_sample"), \
                    patch.object(v3.netns, "verify", verify_network), patch.object(counters, "_http_get", get), \
                    patch.object(os, "statvfs", simulated_space), \
                    patch.object(owner, "_record", inject), \
                    patch.object(v3, "EXIT_TIMEOUT", 0.3 if fault in ("no-eof", "no-exit", "late-eof") else v3.EXIT_TIMEOUT), \
                    patch.object(signal, "pidfd_send_signal", side_effect=send_owned) as sender:
                result = v3.execute(root, plan, launch, dest, watch, owner)
                signals = sender.call_count
            journal_path = base / "owner.jsonl"
            journal = list(retained_journal(journal_path)) if journal_path.exists() else []
            receipt = next((row["receipt"] for row in journal if row["event"] == "termination_authorized"), None)
            outcomes = [m.process.poll() for m in owner._members]
            stopped = all(path.is_file() for path in (root / "stop", root / "private/s2/stop"))
            barriers = read(base / "barriers.json") if (base / "barriers.json").is_file() else []
            retain_artifact(f"{mode}-{fault or 'accepted'}", dict(
                mode=mode, fault=fault, outcome=result["outcome"], signals=signals,
                before_cleanup=outcomes, stop_files=stopped, receipt=receipt,
                barriers=[dict(event=b["event"], phase=b.get("phase")) for b in barriers],
                archived_stream=True, simulated_runtime=True), base)
            diagnostic = str(result) + (job_path.read_text()[-1500:] if job_path.exists() else "")
            checked.assert_called_once_with(root, plan, launch, owner)
            roster = read(root / "private/s2/roster.json")
            self.assertEqual(tuple(m["pid"] for m in roster["members"]), owner.member_pids)
            self.assertEqual(len(owner.member_pids), 3)
            if fault:
                self.assertEqual(result["outcome"], v3.Q4, diagnostic)
                self.assertIn(reason, result["reason"], diagnostic)
                partial = int(fault.startswith("second-"))
                self.assertEqual(signals, partial)
                self.assertEqual(outcomes, [-9] * partial + [None] * (3 - partial))
                self.assertTrue(stopped)
                self.assertIn("preload_end", [b["event"] for b in barriers])
                self.assertIn("q4", [row["event"] for row in journal])
                self.assertEqual(sum(row["event"] == "member_termination" for row in journal), partial)
            else:
                self.assertEqual(result["outcome"], FORCED_END, diagnostic)
                self.assertEqual(signals, 3)
                self.assertEqual(outcomes, [-9, -9, -9])
                self.assertEqual([row["returncode"] for row in result["termination"]], outcomes)
                self.assertFalse(stopped)
                self.assertEqual(receipt, dict(issued=30000, terminal=30000, files=46,
                                               release_eligible=False, phases=list(fixed.LOADS)))
                self.assertEqual(len(inventory(dest)), 46)
                self.assertEqual(inventory(base / "public"), inventory(dest))
                self.assertEqual(read(dest / "comparison.json"), profile)
                self.assertEqual(len(barriers), 9)
                self.assertEqual([row["submitted"] for row in barriers[-1]["sdk"]], [10353, 10236, 10224])
                self.assertEqual(read(base / "idle-network.json")["windows"], 1)
                self.assertEqual(read(base / "network.json")["windows"], 4)
                self.assertEqual(read(base / "disconnected.json")["event"], "disconnected")
        finally:
            for process in [*(m.process for m in owner._members), owner._measurement]:
                if process is not None:
                    if process.poll() is None:
                        process.kill()
                    process.wait(timeout=5)
            for member in owner._members:
                if member.pidfd is not None:
                    member.pidfd.close()

    def test_sequential(self):
        self.run_scenario(1)

    def test_p3(self):
        self.run_scenario(3)

    def test_refusals(self):
        for fault, reason in (("crash", "truncated measurement stream"), ("terminal", "incomplete drain"),
                              ("mode", "comparison"), ("copy", "export differs from source"),
                              ("fallback", "unexpected serial fallback"), ("reserve", "reserve"),
                              ("stop", "stop requested"), ("late", "slot 0 IMap"),
                              ("no-eof", "missing EOF after complete"), ("no-exit", "measurement did not exit after EOF")):
            with self.subTest(fault=fault):
                self.run_scenario(3, fault, reason)

    def test_late_revocation(self):
        for fault, reason in (("late-eof", "missing EOF"), ("manifest", "owner evidence changed"),
                              ("events", "owner evidence changed"), ("watch", "watch journal changed"),
                              ("second-copy", "evidence changed during termination"),
                              ("second-stop", "stop requested")):
            with self.subTest(fault=fault):
                self.run_scenario(3, fault, reason)


if __name__ == "__main__":
    if sys.argv[1:] == ["--simulate-fixed"]:
        simulate_worker()
    else:
        unittest.main()
