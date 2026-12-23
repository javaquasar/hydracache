"""Additional independent controls for the virtual/native boundary."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

import clock212
from binding212 import ACTIVE_LIMIT, Evidence, phase_report
from fractions import Fraction
from i5_examples import PLACEMENT
from test_binding212 import export_controller_get
from independent212 import recount
from native212 import crosscheck, match_cpu, match_ladders
from passport212 import encode, example, pin


class Crosschecks(unittest.TestCase):
    def test_cpu_placement_conflict(self):
        plan, _ = example(pin("pilot"))
        roles = plan["roles"]
        d1 = {"cpu": 7}
        timer = {"thread": {"affinity": [8]}}
        match_cpu(roles, d1, timer, "128-util_50")
        for key in ("128-util_50", "128-util_80", "4096-util_50", "4096-util_80"):
            with self.assertRaisesRegex(ValueError, "foreign R8"):
                match_cpu(roles, d1, {"thread": {"affinity": [0]}}, key)
        with self.assertRaisesRegex(ValueError, "foreign D1"):
            match_cpu(roles, {"cpu": 8}, timer, "128-util_80")

    def test_clock_alias_is_not_identity(self):
        reg = clock212.example_registration()
        grid = dict(registration_sha256=reg["registration_sha256"],
                    build_sha256=reg["executable_sha256"], term=1, epoch=3, leader_slot=2,
                    map_sha256=reg["r11"]["owners_sha256"], not_before_unix_ms=1000,
                    expires_unix_ms=reg["expires_ns"]//10**6,
                    members=[dict(slot=m["slot"], pid=m["pid"], generation=m["generation"],
                                  tls_leaf_sha256=m["certificate_sha256"], quickack_variant="E",
                                  hc2_connections=1) for m in reg["roster"]])
        params = (dict(route="owner", candidate="E", clock=dict(mono_ns=10**9, unix_ns=10**9)),
                  dict(events=[dict(observed_ns=2*10**9)]), dict(finished_mono_ns=2*10**9))
        crosscheck(grid, reg, *params)
        for key, value in (("scope", "expanded"), ("route", "non_owner"), ("rtt_us", 500)):
            with self.assertRaisesRegex(ValueError, "wrong route"):
                crosscheck(grid, {**reg, key: value}, *params)
        for field in ("pid", "generation", "tls_leaf_sha256", "hc2_connections"):
            changed = deepcopy(grid)
            changed["members"][2][field] = -1
            with self.assertRaisesRegex(ValueError, "slot identity"):
                crosscheck(changed, reg, *params)

    def test_one_ns_ladder_change(self):
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            events = [dict(label="idle/preflight", start_ns=122*10**9)]
            for size in (128, 4096):
                label = f"read-{size}"
                start = (2 if size == 128 else 42)*10**9
                rows = clock212.make_ladder(label, start, None)
                events.append(dict(label="ladder/"+label, end_ns=rows[-1][2], body=rows))
                for level, begin, end, samples, errors, _ in rows:
                    path = folder / "i5-native" / f"{size}-saturation-{level}"
                    path.mkdir(parents=True)
                    (path/"level.json").write_bytes(encode(dict(
                        workers=level, started_ns=begin, ended_ns=end, completed=samples, failures=errors,
                        decision="below_gain" if level == 4 else "continue")))
            match_ladders(folder, dict(events=events))
            events[1]["body"][-1][2] -= 1
            with self.assertRaisesRegex(ValueError, "ladder disagree"):
                match_ladders(folder, dict(events=events))

    def test_boundary_and_late_drain_are_ranked(self):
        reg = clock212.example_registration()
        for change in ("get_reply_at_boundary", "get_reply_during_drain"):
            raw = clock212.model(reg, {"read-4096-util_50/get": change})
            result = recount(raw, reg)
            self.assertEqual(result, clock212.verify(raw, reg))
            self.assertEqual(result["cells"]["4096-util_50"]["samples"], 15000)
            event = next(e for e in raw["events"] if e["label"] == "read-4096-util_50/get")
            native = dict(registration_id=reg["registration_sha256"], placement=PLACEMENT, seed=75007)
            with tempfile.TemporaryDirectory() as name:
                root = Path(name)
                (root/"i5-native").mkdir()
                export_controller_get(root, native, pin("source"), {}, "4096-util_50", event, 500.0)
                profile = dict(run_id=native["registration_id"], placement=PLACEMENT,
                               payload_bytes=4096, seed=75007)
                row = phase_report(Evidence(root), profile, "util_50", 15000,
                                   ACTIVE_LIMIT, Fraction(500))
                for field in ("successful", "p99_ns", "drained_elapsed_ns"):
                    self.assertEqual(row[field], result["cells"]["4096-util_50"]["get"][field])
