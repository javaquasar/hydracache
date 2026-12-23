"""Check the real source anchors and negative controls for startup evidence."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest

import analyze
import install


ARCHIVE = (install.REPO or Path.cwd()) / "target/od7-pipeline-075/section-161/source-plain-04/source.tar.gz"
BUFFER_03 = ARCHIVE.parents[2] / "section-162/buffer03-overlay.tar.gz"


def fixture():
    plan = {"order":[2,0,1],"delays_ms":[0,0,0],"only":True,
            "barrier":False,"omit_member":None,"omit_tick":None}
    spawns = [dict(ns=i, slot=slot, event=kind,
                   pid=10 + slot if kind == "spawn_return" else None)
              for i, (slot, kind) in enumerate((slot, kind) for slot in plan["order"]
                                               for kind in ("spawn_begin","spawn_return"))]
    vote = dict(type="MsgRequestPreVote", reject=False, term=1, **{"from":102,"to":100})
    members = {}
    for slot in range(3):
        bind = 100 if slot == 0 else 10
        points = [
            (8, "state", dict(local_id=100+slot, term=0)),
            (9, "first_tick", None), (bind, "bind_delay", {"ms":0}), (bind, "bind_begin", None),
            (bind+1,"bind_ok",None), (bind+2,"serve_polled_pending",None),
            (150, "state", dict(local_id=100+slot, term=1)),
            (151, "leader_observed", None), (160, "closed", None)]
        if slot == 2:
            points += [(11, "campaign_begin", None), (12, "vote_send_submit", vote),
                       (14, "vote_send_return", dict(vote=vote, connect_error=True, http_status=None))]
        members[slot] = [dict(slot=slot, pid=10+slot, seq=i, ns=ns, event=kind, data=data)
                         for i, (ns, kind, data) in enumerate(sorted(points))]
    return plan, spawns, members


class StartupTest(unittest.TestCase):
    def test_strict_connect_failure(self):
        plan, spawn, members = fixture()
        observed = analyze.audit(plan, spawn, members)
        self.assertEqual(len(observed["early_attempts"]), 1)
        self.assertEqual(observed["early_attempts"][0]["target_slot"], 0)
        self.assertEqual(observed["missing_evidence"], [])

    def test_status_without_transport_error_is_insufficient(self):
        plan, spawn, members = fixture()
        row = next(row for row in members[2] if row["event"] == "vote_send_return")
        row["data"]["connect_error"] = False
        observed = analyze.audit(plan, spawn, members)
        self.assertEqual(len(observed["early_attempts"]), 0)
        self.assertEqual(len(observed["ambiguous"]), 1)

    def test_missing_tick_and_member_reported(self):
        plan, spawn, members = fixture()
        row = next(row for row in members[2] if row["event"] == "first_tick")
        row["event"] = "other"
        members[1] = []
        observed = analyze.audit(plan, spawn, members)
        self.assertIn("slot_2_first_tick_missing", observed["missing_evidence"])
        self.assertIn("missing_member_1", observed["missing_evidence"])

    def test_strict_barrier(self):
        plan, spawn, members = fixture()
        plan["barrier"] = True
        with self.assertRaisesRegex(ValueError, "election before all serving witnesses"):
            analyze.audit(plan, spawn, members)

    def test_tampered_pid(self):
        plan, spawn, members = fixture()
        members[2][0]["pid"] += 1
        with self.assertRaisesRegex(ValueError, "process identity"):
            analyze.audit(plan, spawn, members)

    def test_synthetic_delay_has_lower_time_bound(self):
        plan, spawn, members = fixture()
        plan["delays_ms"] = [100, 0, 0]
        next(row for row in members[0] if row["event"] == "bind_delay")["data"]["ms"] = 100
        with self.assertRaisesRegex(ValueError, "shorter than assigned delay"):
            analyze.audit(plan, spawn, members)

    def test_incomplete_positive_claim_fails_even_with_a_proved_early_attempt(self):
        plan, spawn, members = fixture()
        next(row for row in members[2] if row["event"] == "campaign_begin")["event"] = "other"
        result = analyze.audit(plan, spawn, members)
        self.assertIn("slot_2_campaign_begin_missing", result["missing_evidence"])
        self.assertEqual(len(result["early_attempts"]), 1)
        scratch = install.REPO / "target/od7-pipeline-075/section-162/startup-dev"
        with tempfile.TemporaryDirectory(dir=scratch) as root:
            root = Path(root)
            for name, value in {
                "verdict.json": {"passed":True,"attempted_blocks":0},
                "startup-only.json":{"admitted":True,"planned_gets":0,
                                     "warmup_gets":0,"preload_operations":0}
            }.items():
                (root / name).write_text(json.dumps(value), encoding="utf-8")
            files = {path.name:install.sha(path.read_bytes()) for path in root.iterdir()}
            (root / "manifest.json").write_text(json.dumps({"files":files}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "lacks positive witnesses"):
                analyze.evidence(root, result)

    @unittest.skipUnless(ARCHIVE.is_file(), "requires archived §161 source")
    def test_exact_input_and_no_partial_install_on_anchor_miss(self):
        scratch = install.REPO / "target/od7-pipeline-075/section-162/startup-dev"
        scratch.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as root:
            work = Path(root)
            with tarfile.open(ARCHIVE) as archive:
                for name in install.INPUTS:
                    (work / name).parent.mkdir(parents=True, exist_ok=True)
                    (work / name).write_bytes(archive.extractfile(name).read())
            target = work / install.FIXTURE
            original = target.read_bytes()
            target.write_bytes(original + b"\n")
            with self.assertRaisesRegex(ValueError,"unrecognized"):
                install.install(work)
            self.assertFalse((work / install.STAMP).exists())
            self.assertEqual(install.sha((work / install.GRID).read_bytes()), install.INPUTS[install.GRID])
            target.write_bytes(original)
            done = install.install(work)
            self.assertEqual(len(done["outputs"]), 5)
            self.assertEqual(json.loads((work / install.STAMP).read_text("utf8")), done)
            with self.assertRaisesRegex(ValueError,"fresh"):
                install.install(work)

    @unittest.skipUnless(ARCHIVE.is_file(), "requires archived §161 source")
    def test_installer_copied_outside_repository_layout(self):
        scratch = install.REPO / "target/od7-pipeline-075/section-162/startup-dev"
        with tempfile.TemporaryDirectory(dir=scratch) as root:
            root = Path(root)
            kit, work = root / "kit", root / "tree"
            kit.mkdir()
            for name in ("install.py", "server.rs", "harness.rs"):
                shutil.copyfile(install.HERE / name, kit / name)
            with tarfile.open(ARCHIVE) as archive:
                for name in install.INPUTS:
                    (work / name).parent.mkdir(parents=True, exist_ok=True)
                    (work / name).write_bytes(archive.extractfile(name).read())
            command = [sys.executable, "-B", str(kit / "install.py"), str(work)]
            report = subprocess.run(command, capture_output=True, check=True, text=True)
            self.assertEqual(len(json.loads(report.stdout)["outputs"]), 5)

    @unittest.skipUnless(ARCHIVE.is_file() and BUFFER_03.is_file(), "requires frozen buffer03 and §161")
    def test_explicit_buffer03_then_startup_then_local(self):
        scratch = install.REPO / "target/od7-pipeline-075/section-162/startup-dev"
        with tempfile.TemporaryDirectory(dir=scratch) as root:
            root = Path(root)
            kit, work = root / "kit", root / "src"
            kit.mkdir()
            with tarfile.open(BUFFER_03) as archive:
                stamp = next(name for name in archive.getnames()
                             if name.endswith("/od7-local-buffer-overlay.json"))
                expected = archive.extractfile(stamp).read()
                self.assertEqual(install.sha(expected), install.BUFFER_03)
                pins = json.loads(expected)
                for name in ("install.py", "capture.rs", "capture_driver.rs", "capture_process.rs"):
                    member = next(path for path in archive.getnames() if path.endswith("/buffer/" + name))
                    (kit / name).write_bytes(archive.extractfile(member).read())
            with tarfile.open(ARCHIVE) as archive:
                for name in set(install.INPUTS) | set(pins["base"]):
                    (work / name).parent.mkdir(parents=True, exist_ok=True)
                    (work / name).write_bytes(archive.extractfile(name).read())
            def invoke(script, *args):
                return subprocess.run([sys.executable, "-B", str(script), *map(str, args)],
                                      capture_output=True, check=True, text=True)
            invoke(kit / "install.py", work)
            actual = (work / install.BUFFER_STAMP).read_bytes()
            self.assertIn(actual, (expected, expected.replace(b"\n", b"\r\n")))
            with self.assertRaisesRegex(ValueError, "forbids"):
                install.install(work)
            changed_path = next(name for name in pins["overlay"] if name != install.FIXTURE)
            prior = (work / changed_path).read_bytes()
            (work / changed_path).write_bytes(prior + b"\n")
            with self.assertRaisesRegex(ValueError, "unrecognized buffer03 output"):
                install.install(work, after_buffer03=True)
            self.assertFalse((work / install.STAMP).exists())
            (work / changed_path).write_bytes(prior)
            combo = invoke(install.HERE / "install.py", "--after-buffer03", work)
            self.assertEqual(json.loads(combo.stdout)["after_buffer_sha256"], install.sha(actual))
            invoke(install.HERE.parent / "install_local.py", work)
            fixture = (work / install.FIXTURE).read_text("utf8")
            for anchor in ("startup-only.json", "local-buffer-faults.json", "fn local_diagnostic"):
                self.assertEqual(fixture.count(anchor), 1)
            self.assertIn("async fn od7_local_162()", (work / install.DAEMONS).read_text("utf8"))


if __name__ == "__main__":
    unittest.main()
