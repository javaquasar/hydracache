"""Protocol controls with copied, explicitly synthetic post-preload views."""
from copy import deepcopy
from pathlib import Path
import json
import unittest

from export217 import pin, g
from guards217 import KEYS, ORDER, Pairs, check_capacity, check_populated, raw217


class Populated(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base = Path(__file__).resolve().parents[4] / "target/od7-pipeline-075/section-215/attempt-01"
        manifest = (base/"manifest.json").read_bytes()
        assert pin(manifest) == "a07d1c6600b7bb03157626a2d2d39cb0d6e9e41d6dec02835c0c473b182a94aa"
        raw = (base/"P/prefix.json").read_bytes()
        assert pin(raw) == json.loads(manifest)["P/prefix.json"]
        cls.empty, cls.final = json.loads(raw)["snapshots"]
        cls.versions = [100+i for i in range(271)]
        cls.kw = dict(empty_pin=pin(g._encode(cls.empty)), certified_versions=cls.versions,
                      versions_pin=pin(g._encode(cls.versions)))

    def setUp(self):
        self.current = deepcopy(self.final)
        for member in self.current["pages"]:
            for page in member:
                page["observation_sequence"] += 1
                for row in page["partitions"]:
                    row.update(state="healthy", certified_version=self.versions[row["id"]])

    def test_require_all_three_pagesets_and_external_acknowledged_version(self):
        result = check_populated(self.empty, self.current, **self.kw)
        self.assertEqual(result["partitions"], 271)
        self.assertFalse(result["measurement_allowed"])
        with self.assertRaises(ValueError):
            check_populated(self.empty, self.final, **self.kw)
        for state in ("moving", "empty", "under_replicated", "catching_up"):
            changed = deepcopy(self.current)
            changed["pages"][2][-1]["partitions"][-1]["state"] = state
            with self.assertRaisesRegex(ValueError, "prefix_changed"):
                check_populated(self.empty, changed, **self.kw)
        for member in self.current["pages"]:
            member[-1]["partitions"][-1]["certified_version"] += 1
        with self.assertRaisesRegex(ValueError, "prefix_changed"):
            check_populated(self.empty, self.current, **self.kw)

    def test_ownership_identity_and_page_integrity(self):
        for fault in ("role", "pid", "page", "sequence", "age", "time"):
            changed = deepcopy(self.current)
            first = changed["pages"][0][0]
            if fault == "role":
                row = first["partitions"][0]
                row["local_primary"] = not row["local_primary"]
            elif fault == "pid":
                changed["members"][0]["pid"] += 1
            elif fault == "page":
                changed["pages"][1].pop()
            elif fault == "sequence":
                first["observation_sequence"] += 1
            elif fault == "age":
                first["age_ms"] = 3001
            else:
                changed["start_ns"] = self.empty["end_ns"]
            with self.subTest(fault=fault), self.assertRaises(ValueError):
                check_populated(self.empty, changed, **self.kw)

    def test_reference_substitution(self):
        altered = dict(self.kw, certified_versions=[7]*271)
        with self.assertRaisesRegex(ValueError, "foreign_reference"):
            check_populated(self.empty, self.current, **altered)


class Protocol(unittest.TestCase):
    def test_short_registration_and_space(self):
        params = dict(remaining_ns=1801*g.SECOND, read_ladders_ns=80*g.SECOND,
                      overhead_ns=152*g.SECOND, available_bytes=12*1024**3,
                      retained_bytes=0, bytes_per_attempt=1024, extra_bytes=1000000)
        self.assertEqual(check_capacity(**params)["reservation_ns"], 1800*g.SECOND)
        for k,v in (("remaining_ns",120*g.SECOND), ("remaining_ns",1800*g.SECOND),
                    ("available_bytes",12*1024**3-1), ("bytes_per_attempt",2000),
                    ("retained_bytes",1), ("overhead_ns",0)):
            with self.subTest(k=k, v=v), self.assertRaises(ValueError):
                check_capacity(**dict(params, **{k:v}))

    def test_exact_ratio_edges_and_order(self):
        from guards217 import check_pair
        self.assertEqual(len(KEYS), 6)
        self.assertEqual(len(ORDER), 48)
        for i in range(0, 48, 2):
            self.assertEqual(ORDER[i][:2], ORDER[i+1][:2])
            self.assertEqual((ORDER[i][2], ORDER[i+1][2]), ("a","b"))
        for value in (950,1050):
            check_pair(1000,value)
        for value in (949,1051):
            with self.assertRaises(ValueError):
                check_pair(1000,value)

    @staticmethod
    def controlled(delta):
        from export217 import virtual_observations
        from test_independent217 import phase_fixture
        n = phase_fixture(True)
        o = virtual_observations(n["key"])
        # Exercise the recorded-input interface with synthetic values only.
        o["origin"] = "recorded"
        for name in ("windows", "observed_windows"):
            for k in n[name]:
                n[name][k] += delta
        for row in n["attempts"]:
            for field in g.TIMES:
                row[field] += delta
        o["warmup_start_ns"] += delta
        for name in ("connections_before","connections_after"):
            o[name]["observed_mono_ns"] += delta
        for name in o["clock"]["after"]:
            o["clock"]["after"][name] += delta
        o["expires_unix_ms"] = 250000
        a,b = g._encode(n),g._encode(o)
        receipt,_ = raw217.translate(a,pin(a),b,pin(b))
        return o["registration_sha256"], receipt, dict(
            native_bytes=a,source_pin=pin(a),observation_bytes=b,observation_pin=pin(b))

    def test_replay_prevents_p99_substitution_or_overlapping_pair(self):
        registration, a, args = self.controlled(0)
        _, b, second = self.controlled(40*g.SECOND)
        ledger = Pairs(registration)
        ledger.observe(ORDER[0], a, **args)
        with self.assertRaisesRegex(ValueError, "receipt_changed"):
            ledger.observe(ORDER[1], dict(b,diagnostic_p99_ns=b["diagnostic_p99_ns"]-1), **second)
        with self.assertRaisesRegex(ValueError, "latched_stop"):
            ledger.observe(ORDER[1], b, **second)
        ledger = Pairs(registration)
        ledger.observe(ORDER[0], a, **args)
        with self.assertRaisesRegex(ValueError, "overlapping_observations"):
            ledger.observe(ORDER[1], a, **args)
        ledger = Pairs(registration)
        ledger.observe(ORDER[0], a, **args)
        ledger.observe(ORDER[1], b, **second)
        with self.assertRaisesRegex(ValueError, "incomplete_controls"):
            ledger.close()

    def test_wrong_registration_or_virtual_origin_stops(self):
        from export217 import virtual_observations
        registration, a, args = self.controlled(0)
        with self.assertRaisesRegex(ValueError, "registration_changed"):
            Pairs(pin(b"other")).observe(ORDER[0],a,**args)
        o = virtual_observations(a["key"])
        b = g._encode(o)
        args.update(observation_bytes=b,observation_pin=pin(b))
        with self.assertRaisesRegex(ValueError, "receipt_changed"):
            Pairs(registration).observe(ORDER[0],a,**args)
