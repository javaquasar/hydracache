"""Linux-only V3 adapter controls. No daemon, traffic, live metrics or network changes."""
import json
import os
from pathlib import Path
import signal
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch

import rv7_v3 as v3
import rv7_firstread as first
import rv7_observer as counters
from test_rv7_v2_export import ARCHIVE, project, edit
from read_grid import read, NODES


def rows(root):
    """Emit a simulated private stream with historical issue/reap times."""
    grid = read(root / "grid.json")
    totals = [0, 0, 0]

    def sdk():
        return [dict(submitted=n, completed=n, failed=0, cancelled=0, late=0, pending=0)
                for n in totals]

    def status(label):
        for slot, row in enumerate(read(root / (label + ".json"))["status"]):
            yield dict(event="status", at_ns=row["at_ns"], slot=slot, label=label, row=row,
                       pid=grid["members"][slot]["pid"], member=NODES[slot], sdk=sdk())

    yield dict(event="identity", at_ns=1, run_id=grid["registration_id"],
               registration_sha256=grid["registration_sha256"],
               member_pids=[m["pid"] for m in grid["members"]], sdk=sdk())
    for name in first.SNAPSHOTS[:3]:
        yield from status(name)
    for label in first.LADDER[:5] + first.LOADS:
        folder = root / f"i5-native/128-{label}"
        measurement = read(folder / "phase.json")["measurement"]
        start = measurement["clock"]["start_mono_ns"]
        yield dict(event="preload_start", phase=label, at_ns=start - 2)
        for owner in grid["owners"]:
            totals[owner["primary"]] += 1
        yield dict(event="preload_end", phase=label, at_ns=start - 1, confirmed=271, sdk=sdk())
        ledger, dispatch = measurement["ledger"], measurement["dispatch"]
        events = []
        for attempt in ledger["attempts"]:
            totals[attempt["endpoint_slot"]] += 1
            events.append((attempt["permit_ns"], 0, dict(event="issued", id=attempt["id"])))
        for reap in dispatch["reaps"]:
            events.append((reap["reaped_ns"], 1, dict(event="terminal", id=reap["id"], outcome="ok")))
        events.append((dispatch["window_end_ns"], 2, dict(event="closed")))
        for offset, _, event in sorted(events, key=lambda x: x[:2]):
            yield dict(event, phase=label, at_ns=start + offset)
        yield dict(event="drained", phase=label, at_ns=start + ledger["elapsed_ns"], active=0, sdk=sdk())
    yield from status("native-after")
    yield dict(event="complete", at_ns=read(root / "native-after.json")["status"][-1]["at_ns"] + 1,
               sdk=sdk())


def simulate_worker():
    root = Path(os.environ["OD7_RV7_V3_ROOT"])
    pids = tuple(map(int, os.environ["OD7_RV7_V3_MEMBER_PIDS"].split(",")))
    project(root, pids=pids)
    # Historical inputs predate the terminal R8 sample. Only the simulator supplies it.
    for label in first.LOADS[1:]:
        edit(root / f"i5-native/128-{label}/phase.json",
             lambda row: row["measurement"]["timer"]["thread"].update(affinity_after=[7]))
    registration = read(root / "grid.json")["registration_sha256"]
    for seq in range(3):
        edit(root / f"commands/{seq}.json", lambda data: data.update(registration_sha256=registration))
    if os.environ.get("TEST_BAD_IDLE"):
        edit(root / "results/2-1.json", lambda row: row.update(bridge_after_ns=row["bridge_before_ns"]+1000001))
    with socket.socket(socket.AF_UNIX) as channel:
        channel.connect(str(root / "private/v2.sock"))
        with channel.makefile("rwb") as stream:
            for event in rows(root):
                stream.write(json.dumps(event).encode() + b"\n")
                if event["event"] in ("identity", "preload_end", "drained", "complete") or (
                        event["event"] == "status" and event["label"] == "native-before"
                        and event["slot"] == 2):
                    stream.flush()
                    if stream.readline() != b"OK\n":
                        raise SystemExit(75)
                    if os.environ.get("TEST_ABORT"):
                        raise SystemExit(73)


class StreamTests(unittest.TestCase):
    def setUp(self):
        self.pids = (5, 6, 7)
        self.grid = dict(registration_id="run", registration_sha256="b" * 64,
                         members=[dict(node_id=n, pid=p) for n, p in zip(NODES, self.pids)])
        self.stream = first.FirstReadStream("run", "b"*64, self.pids, self.grid)
        self.identity = dict(event="identity", at_ns=1, run_id="run", registration_sha256="b"*64,
                             member_pids=list(self.pids))

    def test_identity(self):
        for k, value in (("run_id", "foreign"), ("member_pids", [7, 6, 5]),
                         ("registration_sha256", "d" * 64)):
            with self.assertRaises(ValueError):
                self.stream.event(dict(self.identity, **{k: value}))

    def test_wrong_admin_slot(self):
        self.stream.event(self.identity)
        with self.assertRaisesRegex(ValueError, "unbound status"):
            self.stream.event(dict(event="status", label="idle-before", slot=0, member=NODES[1],
                                   pid=5, at_ns=2))

    def test_issue_before_idle_and_short_stream(self):
        self.stream.event(self.identity)
        for kind in ("issued", "preload_start", "complete"):
            with self.assertRaises(ValueError):
                self.stream.event(dict(event=kind, at_ns=2))

    def test_no_duplicate_outcomes_or_extra_issues(self):
        phase = first.StreamPhase("util_80", 1, 2)
        with self.assertRaises(ValueError):
            phase.event(dict(event="issued", phase=phase.label, id=1), 3)
        phase.event(dict(event="issued", phase=phase.label, id=0), 4)
        terminal = dict(event="terminal", phase=phase.label, id=0, outcome="ok")
        with self.assertRaises(ValueError):
            phase.event(dict(terminal, outcome="failed"), 5)
        phase.event(terminal, 6)
        with self.assertRaises(ValueError):
            phase.event(terminal, 7)
        with self.assertRaises(ValueError):
            phase.event(dict(event="closed", phase=phase.label), 8)

    @unittest.skipUnless(sys.platform == "linux", "SO_PEERCRED")
    def test_channel_peer_and_partial_record(self):
        a, b = socket.socketpair()
        with a, b, tempfile.TemporaryFile() as raw:
            with self.assertRaisesRegex(ValueError, "wrong measurement peer"):
                first.receive(a, os.getpid()+1, self.stream, raw, None, None)
            b.sendall(b'{"event":')
            b.shutdown(socket.SHUT_WR)
            with self.assertRaisesRegex(ValueError, "truncated"):
                first.receive(a, os.getpid(), self.stream, raw, None, lambda: None)
            raw.seek(0)
            self.assertEqual(raw.read(), b'{"event":')

    def test_missing_admission_cannot_start(self):
        with patch.object(sys, "argv", ["rv7_v3.py", "execute", "/unused", __file__, __file__]), \
                patch.object(os, "umask"), \
                patch.object(v3, "prepare") as prep, patch.object(v3.netns, "setup") as setup, \
                patch("argparse.ArgumentParser.error", side_effect=ValueError("admission")):
            with self.assertRaisesRegex(ValueError, "admission"):
                v3.main()
            prep.assert_not_called()
            setup.assert_not_called()

    def test_watch_loss(self):
        watch = v3.Watch(Path("."), Path("out"), {}, 0)
        with self.assertRaisesRegex(ValueError, "monitor gap"):
            watch.check()

    def test_inadequate_reserve(self):
        watch = v3.Watch(Path("."), Path("out"), {}, 0)
        with patch.object(os, "statvfs", create=True) as statfs:
            statfs.return_value.f_bavail = 65535
            statfs.return_value.f_frsize = 1024
            with self.assertRaisesRegex(ValueError, "reserve"):
                watch.reserve()

    def test_reserve_loss_survives_monitor_close_before_log_verification(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            watch = v3.Watch(base, base / "out", {}, 2**63)
            # The last guard may enter verify_log after a successful check and
            # after the monitor has already closed the file on the next sample.
            with patch.object(watch, "reserve", side_effect=ValueError("reserve below 64 MiB")):
                watch._monitor()
            self.assertTrue(watch._log.closed)
            with self.assertRaisesRegex(ValueError, "reserve below 64 MiB"):
                watch.verify_log()

    def test_prelaunch_space_includes_both_copies(self):
        with patch.object(os, "statvfs", create=True) as statfs:
            statfs.return_value.f_frsize = 1
            for available in (first.RESERVE + 4096, first.RESERVE + (2048 << 20)):
                statfs.return_value.f_bavail = available
                with self.assertRaisesRegex(ValueError, "allowance"):
                    v3.capacity(Path("."), Path("out"))

    def test_missing_or_changed_final_timer_mask(self):
        phase = first.StreamPhase(first.LOADS[1], 1)
        clock = dict(start_mono_ns=1, bridge_before_ns=0, bridge_after_ns=1)
        for thread in (dict(affinity=[4]), dict(affinity=[4], affinity_after=[3])):
            fixture = dict(measurement=dict(clock=clock, timer=dict(thread=thread)))
            with patch.object(first, "read", return_value=fixture), self.assertRaisesRegex(
                    ValueError, "affinity_after"):
                phase.reconcile(Path("."), 4)

    def test_external_stop_revokes_both_workers(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            (base / "run/private/s2").mkdir(parents=True)
            watch = v3.Watch(base, base / "out", {}, 2**63)
            watch._enabled()
            v3.request_stop(base / "run")
            with self.assertRaisesRegex(ValueError, "stop requested"):
                watch._enabled()
            self.assertTrue((base / "run/private/s2/stop").exists())

    def test_only_attested_reactor_is_pinned(self):
        def contents(path):
            return "hydracache-grid" if path.name == "comm" else "(grid) " + "1 " * 20

        def mark(path):
            slot = int(path.stem[-1])
            return dict(pid=20+slot, slot=slot, tid=30+slot)

        with patch.object(v3, "read", mark), patch.object(Path, "read_text", contents), \
                patch.object(os, "sched_setaffinity", create=True) as pin, \
                patch.object(os, "sched_getaffinity", create=True, side_effect=[{1}, {2}, {3}]):
            lanes = v3.grid_threads(Path("."), [20, 21, 22], pin=True)
            self.assertEqual([c.args[0] for c in pin.call_args_list], [30, 31, 32])
            self.assertEqual([lane[2] for lane in lanes], [30, 31, 32])


class MockWatch:
    minimum = first.RESERVE
    setup = {}
    samples = []

    def start(self):
        pass

    def close(self):
        pass

    def check(self):
        pass

    def reserve(self):
        pass


@unittest.skipUnless(sys.platform == "linux" and (ARCHIVE / "grid.json").is_file(),
                     "requires Linux and §189/04")
class PipelineTests(unittest.TestCase):
    def run_scenario(self, fault=None):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            root = base / "run"
            private = root / "private"
            (private / "s2").mkdir(parents=True)
            (private / "excluded").write_bytes(b"fixture-only")
            dest = base / "copy"
            grid = read(ARCHIVE / "grid.json")
            plan = dict(run_id=grid["registration_id"], registration_sha256=grid["registration_sha256"],
                        measurement_binary=sys.executable)
            owner = v3.Owner(run_id=plan["run_id"], registration_sha256=plan["registration_sha256"],
                             disposable_synthetic=True, journal=base / "owner.jsonl")
            launch = [v3.Command([sys.executable, "-B", "-c", "import time; time.sleep(120)"],
                                 {}, base / f"member-{i}.log") for i in range(3)]

            def worker(binary, root, mode, **fields):
                job = v3.Command([binary, "-B", str(Path(__file__).resolve()), "--simulate"],
                                 {"OD7_RV7_V3_" + k: str(v) for k, v in fields.items()}, base / "job.log")
                job.env["OD7_RV7_V3_ROOT"] = str(root)
                if fault == "crash":
                    job.env["TEST_ABORT"] = "1"
                if fault == "idle":
                    job.env["TEST_BAD_IDLE"] = "1"
                return job

            def sample(observer, record):
                lifecycle = counters.CLOSED if record["event"] == "disconnected" else counters.OPEN
                later = int(fault == "late" and dest.is_dir())
                slots = [dict(imap=dict(zip(counters.IMAP_FIELDS, (n + later, 0, 0, 0))),
                              clients={"hc2": lifecycle, "total": lifecycle})
                         for n in observer._expected]
                record["samples"].append({"slots": slots})
                return slots

            original = first.copy_public

            def copy(src, target, names, guard):
                if target == dest and fault == "copy":
                    raise OSError("copy interrupted")
                original(src, target, names, guard)

            def verify_network(setup, samples, windows, ports):
                if fault == "flat":
                    raise ValueError("no delayed packet and byte growth")
                return {"windows": len(windows)}

            try:
                with patch.object(v3, "worker", worker), patch.object(v3, "TIMER", 7), \
                        patch.object(v3, "grid_threads", return_value=[]), \
                        patch.object(v3, "owned_endpoints"), patch.object(v3.netns, "verify", verify_network), \
                        patch.object(counters.Observer, "_sample", sample), patch.object(first, "copy_public", copy), \
                        patch.object(signal, "pidfd_send_signal", wraps=signal.pidfd_send_signal) as sender:
                    result = v3.execute(root, plan, launch, dest, MockWatch(), owner)
                    roster = read(private / "s2/roster.json")
                    self.assertEqual([m["pid"] for m in roster["members"]], list(owner.member_pids))
                    if "RV7_INTEGRATION_ARTIFACT" in os.environ:
                        folder = Path(os.environ["RV7_INTEGRATION_ARTIFACT"]) / "firstread"
                        folder.mkdir(parents=True, exist_ok=True)
                        out = Path(tempfile.mkdtemp(prefix=self._testMethodName + "-", dir=folder))
                        first.write_new(out / "case.json", dict(
                            result=result, supervisor_signals=sender.call_count,
                            before_cleanup=[m.process.poll() for m in owner._members],
                            simulated_network=True, simulated_runtime=True, synthetic_stream=True))
                        for name in ("owner.jsonl", "public-manifest.json", "barriers.json",
                                     "disconnected.json", "job.log", "idle.json", "final-counters.json"):
                            if (base / name).is_file():
                                (out / name).write_bytes((base / name).read_bytes())
                    diagnostic = str(result) + (base / "job.log").read_text()[-500:]
                    if fault:
                        self.assertEqual(result["outcome"], v3.Q4, diagnostic)
                        self.assertEqual(sender.call_count, 0)
                        self.assertTrue(all(m.process.poll() is None for m in owner._members))
                        self.assertTrue((root / "stop").exists())
                        self.assertTrue((base / "placement-before.json").is_file())
                        if fault in ("idle", "flat"):
                            self.assertNotIn(b"preload_start", (base / "events.jsonl").read_bytes())
                        if fault == "late":
                            def direct(name):
                                return read(base / name)["samples"][0]["slots"][0]["imap"]["direct_total"]
                            self.assertEqual(direct("final-counters.json"), direct("disconnected.json") + 1)
                        self.assertIn({"crash": "truncated", "copy": "copy interrupted",
                                       "flat": "no delayed packet", "idle": "clock",
                                       "late": "slot 0 IMap"}[fault], result["reason"])
                    else:
                        self.assertEqual(result["outcome"], "forced end of a disposable group", diagnostic)
                        self.assertEqual(sender.call_count, 3)
                        self.assertEqual(len(first.inventory(dest)), 76)
                        self.assertFalse((dest / "private").exists())
                        self.assertEqual(len(read(base / "barriers.json")), 19)
                        self.assertEqual(read(base / "idle-network.json")["windows"], 1)
                        self.assertEqual(read(base / "disconnected.json")["event"], "disconnected")
            finally:
                for m in owner._members:
                    if m.process.poll() is None:
                        m.process.kill()
                    m.process.wait(timeout=5)
                    if m.pidfd is not None:
                        m.pidfd.close()
                if owner._measurement is not None:
                    owner._measurement.wait(timeout=10)

    def test_complete_ordered_stream(self):
        self.run_scenario()

    def test_loss_of_measurer(self):
        self.run_scenario("crash")

    def test_copy_failure_after_seal(self):
        self.run_scenario("copy")

    def test_bad_idle_before_preload(self):
        self.run_scenario("idle")

    def test_idle_without_network_growth_refuses_preload(self):
        self.run_scenario("flat")

    def test_foreign_issue_after_disconnect(self):
        self.run_scenario("late")


if __name__ == "__main__":
    if "--simulate" in sys.argv:
        simulate_worker()
    else:
        unittest.main()
