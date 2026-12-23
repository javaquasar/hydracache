"""Independent offline checks for the native exports and controller lifecycle."""

from copy import deepcopy
from functools import lru_cache
import os
from pathlib import Path
import sys
import unittest

from independent218 import (CYCLE_EDGES, PARTITIONS, ROOT, SEED, audit_handoff, cycles, digest,
                            keys_for, read_map, require)


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "local217"))
from independent217 import audit, decode
from controller218 import Controller
from fixture218 import Fixture, encoded, run, sealed


SECOND = 1_000_000_000
TARGET = ROOT / "target/od7-pipeline-075"
PHASES = {"c1_a": (128, 200, None), "c1_b": (128, 234, None),
          "r8": (4096, 268, (500, 1))}


@lru_cache(maxsize=1)
def reference():
    primary, generations = read_map()
    return primary, generations, cycles(primary, generations)


def expected_positions():
    keys = [f"{size}-{mode}" for size in (128, 4096)
            for mode in ("inflight_1", "util_50", "util_80")]
    return [(key, pair, arm) for pair in range(1, 5)
            for key in (keys if pair % 2 else keys[::-1]) for arm in ("a", "b")]


def route_rows(phase, cycle):
    seen = set()
    for row in phase["attempts"]:
        ordinal = row["id"]
        require(ordinal not in seen, "duplicate_route_id")
        seen.add(ordinal)
        expected = cycle[ordinal % PARTITIONS]
        require(row["slot"] == row["owner_slot"] == expected["slot"]
                and row["connection_generation"] == expected["generation"], "route_mismatch")
    require(set(CYCLE_EDGES) <= seen, "missing_route_boundary")


def callback_rows(phase, evidence):
    rows = evidence["rows"]
    entries = evidence["observed_entries"]
    observed = {row["id"]: row["at_ns"] for row in entries}
    require(len(observed) == len(entries), "duplicate_callback_id")
    by_id = {row["id"]: row for row in rows}
    require(len(by_id) == len(rows) == len(phase["attempts"]) and by_id.keys() == observed.keys(),
            "callback_coverage")
    for row in phase["attempts"]:
        require(row["id"] in by_id, "missing_callback_id")
        item = by_id[row["id"]]
        require(item["disposition"] == "replied" and item["callback_ns"] is not None
                and row["permit_ns"] <= row["sdk_start_ns"] <= item["callback_ns"]
                == observed[row["id"]] <= row["reply_ns"] <= row["done_ns"]
                and item["callback_ns"] < phase["windows"]["release_end_ns"],
                "callback_time_or_disposition")


class ReferenceTests(unittest.TestCase):
    def test_primary_slots_read_from_two_pinned_archived_snapshots(self):
        primary, generations, _ = reference()
        self.assertEqual([list(primary.values()).count(slot) for slot in range(3)], [91, 90, 90])
        self.assertEqual(generations, (75001, 75002, 75003))

    def test_wrap_boundaries_for_two_sizes(self):
        _, _, plans = reference()
        for size in (128, 4096):
            with self.subTest(size=size):
                cycle = plans[size]
                self.assertEqual(len(set(row["key_sha256"] for row in cycle)), PARTITIONS)
                self.assertEqual([(cycle[i % PARTITIONS]["partition"], cycle[i % PARTITIONS]["slot"])
                                  for i in CYCLE_EDGES], [(51, 1), (113, 2), (51, 1), (113, 2)])
        self.assertNotEqual(plans[128][0]["key_sha256"], plans[4096][0]["key_sha256"])
        self.assertNotEqual(plans[128][0]["value_sha256"], plans[4096][0]["value_sha256"])

    def test_registration_reference_has_four_adjacent_pairs_for_all_six_cells(self):
        positions = expected_positions()
        self.assertEqual(len(set(positions)), 48)
        for first, second in zip(positions[::2], positions[1::2]):
            self.assertEqual(first[:2], second[:2])
            self.assertEqual((first[2], second[2]), ("a", "b"))
        for offset in range(0, 36, 12):
            self.assertEqual([p[0] for p in positions[offset:offset+12:2]],
                             [p[0] for p in positions[offset+12:offset+24:2]][::-1])
        self.assertEqual((len(positions) + 1) * 32, 1568)


class NativeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = os.environ.get("OD7_TESTER218_NATIVE")
        if not directory:
            raise unittest.SkipTest("OD7_TESTER218_NATIVE missing")
        cls.path = Path(directory)
        cls.raw = (cls.path / "owner.json").read_bytes()
        cls.owner = decode(cls.raw)

    def test_plans_match_independently_rebuilt_keys_values_routes_and_generations(self):
        primary, generations, plans = reference()
        self.assertEqual(self.owner["seed"], SEED)
        self.assertEqual(self.owner["owner_slots"], [primary[p] for p in range(PARTITIONS)])
        self.assertEqual(tuple(self.owner["generations"]), generations)
        for size, reference_cycle in plans.items():
            native = self.owner["plans"][str(size)]
            self.assertEqual(native["cycle"], reference_cycle)
            cell = native["cell_plan"]
            plan_raw = (self.path / f"owner.plan-{size}.json").read_bytes()
            self.assertEqual(decode(plan_raw), cell)
            self.assertEqual(digest(plan_raw), native["plan_sha256"])
            self.assertEqual([cell[k] for k in ("seed", "family", "route", "phase", "payload_bytes")],
                             [SEED, "read", "owner", "planned", size])
            keys = keys_for(size)
            self.assertEqual(cell["keys"], [[keys[p]] for p in range(PARTITIONS)])
            for ordinal, (slot, expected) in enumerate(zip(cell["slots"], reference_cycle, strict=True)):
                self.assertEqual(slot, dict(id=ordinal, owner=expected["slot"], endpoint=expected["slot"],
                                            partitions=[expected["partition"]], operation="get",
                                            use_index=0, predecessors=[]))

    def test_native_timing_and_route_for_every_issued_id(self):
        _, generations, plans = reference()
        for name, (size, origin, rate) in PHASES.items():
            with self.subTest(phase=name):
                phase = self.owner["phases"][name]
                self.assertEqual(phase["windows"]["warmup_start_ns"], origin * SECOND)
                key = "4096-util_50" if rate else "128-inflight_1"
                receipt = audit(phase, generations=generations, expected_key=key, expected_rate=rate,
                                ladder_origin=8 * SECOND)
                self.assertEqual(receipt["status"], "complete")
                self.assertEqual((receipt["issued"], receipt["warmup_starts"],
                                  receipt["scored_starts"], receipt["rank"]),
                                 (16000, 1000, 15000, 14850))
                self.assertEqual(receipt["diagnostic_p99_ns"], 1_000_000 if rate else 2_000_000)
                self.assertEqual(receipt["peak_active"], 2 if rate else 1)
                self.assertEqual(receipt["reordered_completions"], bool(rate))
                route_rows(phase, plans[size])
                callback_rows(phase, self.owner["callback_evidence"][name])

    def test_a_valid_generation_for_the_wrong_primary_is_rejected_at_each_wrap(self):
        _, generations, plans = reference()
        for name in ("c1_a", "r8"):
            size = PHASES[name][0]
            for index in CYCLE_EDGES:
                with self.subTest(phase=name, ordinal=index):
                    phase = deepcopy(self.owner["phases"][name])
                    row = next(item for item in phase["attempts"] if item["id"] == index)
                    wrong = (row["slot"] + 1) % 3
                    row.update(slot=wrong, owner_slot=wrong, connection_generation=generations[wrong])
                    with self.assertRaisesRegex(ValueError, "route_mismatch"):
                        route_rows(phase, plans[size])

    def test_callback_before_sdk_marker_rejected(self):
        name = "c1_a"
        phase = self.owner["phases"][name]
        evidence = deepcopy(self.owner["callback_evidence"][name])
        evidence["rows"][0]["callback_ns"] = phase["attempts"][0]["sdk_start_ns"] - 1
        with self.assertRaisesRegex(ValueError, "callback_time_or_disposition"):
            callback_rows(phase, evidence)

    def test_217_native_export_byte_identical(self):
        archived = TARGET / "section-217/rust-03/native.json"
        self.assertTrue((self.path / "native.json").read_bytes() == archived.read_bytes())

    def test_handoff_five_stop_scenarios_from_primary_rows(self):
        handoff = decode((self.path / "handoff.json").read_bytes())
        cases = {
            "before_permit": ([], [], None, None),
            "after_marker": ([], ["cancelled_before_callback"], None, 1_002_000_000),
            "after_marker_unresolved": ([], ["unresolved"], None, None),
            "in_callback": ([dict(id=0, at_ns=SECOND)], ["replied"], 1_002_000_000, 1_002_000_000),
            "in_callback_unresolved": ([dict(id=0, at_ns=SECOND)], ["unresolved"], None, None),
        }
        self.assertEqual(handoff.keys(), cases.keys())
        for name, (calls, dispositions, reply, done) in cases.items():
            with self.subTest(case=name):
                phase, evidence = (handoff[name][k] for k in ("phase", "callback_evidence"))
                issued = len(dispositions)
                self.assertEqual(phase["issued"], issued)
                self.assertEqual(phase["expected_count"], 16000)
                self.assertEqual(phase["stop_reason"], "external_stop")
                self.assertEqual(phase["first_stop_ns"], SECOND + issued * 1_000_000)
                self.assertEqual(evidence["observed_entries"], calls)
                self.assertEqual(evidence["rows"], [dict(id=0, callback_ns=SECOND if calls else None,
                                                         disposition=d) for d in dispositions])
                self.assertEqual([row["id"] for row in phase["attempts"]], list(range(issued)))
                if issued:
                    row = phase["attempts"][0]
                    self.assertEqual((row["permit_ns"], row["sdk_start_ns"]), (SECOND, SECOND))
                    self.assertEqual((row["reply_ns"], row["done_ns"]), (reply, done))
                    self.assertEqual(row["outcome"], "ok" if reply else None)
                if name.endswith("_unresolved"):
                    self.assertIsNone(phase["windows"]["drain_end_ns"])
                self.assertEqual(audit_handoff(phase, evidence),
                                 dict(status="stopped", issued=issued, callbacks=len(calls),
                                      settled=int(done is not None),
                                      unresolved=[0] if name.endswith("_unresolved") else [], rank=None))

    def test_handoff_after_marker_requires_sidecar_and_consistent_disposition(self):
        handoff = decode((self.path / "handoff.json").read_bytes())["after_marker"]
        phase = handoff["phase"]
        original = handoff["callback_evidence"]
        with self.assertRaisesRegex(ValueError, "handoff_sidecar_missing"):
            audit_handoff(phase, None)
        evidence = deepcopy(original)
        evidence["rows"][0]["disposition"] = "replied"
        with self.assertRaisesRegex(ValueError, "handoff_disposition"):
            audit_handoff(phase, evidence)
        evidence = deepcopy(original)
        evidence["rows"][0]["callback_ns"] = phase["attempts"][0]["sdk_start_ns"]
        with self.assertRaisesRegex(ValueError, "handoff_callback_mismatch"):
            audit_handoff(phase, evidence)
        evidence = deepcopy(original)
        evidence["observed_entries"].append(dict(id=0, at_ns=phase["attempts"][0]["sdk_start_ns"]))
        with self.assertRaisesRegex(ValueError, "handoff_callback_mismatch"):
            audit_handoff(phase, evidence)


class ControllerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = os.environ.get("OD7_TESTER218_NATIVE")
        if not directory:
            raise unittest.SkipTest("OD7_TESTER218_NATIVE missing")
        cls.raw = (Path(directory) / "owner.json").read_bytes()
        cls.pin = digest(cls.raw)
        cls.owner = decode(cls.raw)

    def test_managed_prefix_and_refusal_reports(self):
        result = run(self.raw, self.pin)
        self.assertEqual(result["recorded"]["refusals"], ["insufficient_registration"])
        self.assertEqual(result["empty_control"]["issued_gets"], 0)
        report = result["managed"]
        self.assertEqual(report["registered_order"], expected_positions())
        self.assertEqual([row["size"] for row in report["ladders"]], [128, 4096])
        self.assertEqual([(row["exchanges"], len(row["finishes_ns"])) for row in report["r9"]],
                         [(6, 3), (12, 3), (10002, 3)])
        self.assertEqual(report["capacity"]["fixed_ns"], 1568 * SECOND)
        self.assertEqual(len(report["windows"]), 2)
        self.assertEqual((report["issued"], report["confirmed"]), (32000, 32000))
        self.assertEqual(result["r8"]["route_ids_checked"], 16000)
        self.assertEqual(report["refusals"], ["q4_departure_unproved"])
        self.assertEqual(report["status"], "stopped")
        self.assertFalse(report["release_eligible"])

    def rejects_window(self, owner, expected, observation_change=None):
        fixture = Fixture()
        native_raw, native_pin = encoded(owner)
        gate = fixture.prepare(native_raw, native_pin)
        obs = fixture.observations(owner, "c1_a")
        if observation_change:
            observation_change(obs)
        with self.assertRaisesRegex(ValueError, f"^{expected}$"):
            fixture.window(gate, owner, "c1_a", expected_positions()[0], observations=obs)
        self.assertEqual(gate.report["windows"], [])
        self.assertEqual(gate.report["issued"], 0)
        with self.assertRaisesRegex(ValueError, "^latched_stop$"):
            fixture.window(gate, self.owner, "c1_a", expected_positions()[0])

    def test_missing_and_repeated_observed_entries(self):
        for expected in ("callback_coverage", "callback_entry_changed"):
            with self.subTest(expected=expected):
                owner = deepcopy(self.owner)
                entries = owner["callback_evidence"]["c1_a"]["observed_entries"]
                entries.pop(1)
                if expected == "callback_entry_changed":
                    entries.append(dict(entries[0]))
                self.rejects_window(owner, expected)

    def test_actual_callback_exactly_at_cutoff(self):
        owner = deepcopy(self.owner)
        case = owner["phases"]["c1_a"]
        cutoff = case["windows"]["release_end_ns"]
        evidence = owner["callback_evidence"]["c1_a"]
        evidence["rows"][-1]["callback_ns"] = cutoff
        evidence["observed_entries"][-1]["at_ns"] = cutoff
        self.rejects_window(owner, "callback_changed")

    def test_substituted_registration_and_late_clock(self):
        for name, change in (
                ("phase_identity_changed", lambda obs: obs.update(registration_sha256="b" * 64)),
                ("phase_clock_changed", lambda obs: obs["clock"]["after"].update(unix_ns=1))):
            with self.subTest(reason=name):
                self.rejects_window(self.owner, name, change)

    def test_unpinned_versions_and_missing_preload_confirmation(self):
        for reason in ("observation_pin", "preload_confirmation_missing"):
            with self.subTest(reason=reason):
                fixture = Fixture()
                gate = Controller()
                fixture.begin(gate)
                receipts = fixture.put_receipts(self.owner)
                if reason == "preload_confirmation_missing":
                    receipts[128][0]["confirmed"].pop()
                    receipts[128] = sealed(receipts[128][0])
                versions, version_pin = sealed(fixture.versions)
                if reason == "observation_pin":
                    versions = list(versions)
                    versions[270] += 1
                with self.assertRaisesRegex(ValueError, f"^{reason}$"):
                    gate.preload(self.raw, self.pin, receipts=receipts, versions=versions,
                                 versions_pin=version_pin, populated=fixture.map_at(4 * SECOND))

    def test_missing_r9_finish_fails_before_first_window(self):
        fixture, gate = Fixture(), Controller()
        fixture.begin(gate)
        fixture.preload(gate, self.raw, self.pin)
        fixture.ladders(gate)
        for sequence in (0, 1):
            fixture.r9(gate, sequence)
        with self.assertRaisesRegex(ValueError, "^idle_r9_incomplete$"):
            fixture.r9(gate, 2, omit=1)
        self.assertEqual(gate.report["windows"], [])
        self.assertEqual(gate.report["issued"], 0)

    def test_r9_primary_inputs_have_all_ids_and_three_distinct_finishes(self):
        fixture = Fixture()
        for sequence, count in enumerate((6, 12, 10002)):
            with self.subTest(sequence=sequence):
                command, published, results = fixture.r9_inputs(sequence)
                self.assertEqual(set(results), {"0", "1", "2"})
                samples = {}
                for slot, result in results.items():
                    self.assertEqual(result["slot"], int(slot))
                    self.assertLess(published, result["start_ns"])
                    self.assertLess(result["start_ns"], result["finish_ns"])
                    for row in result["series"]["samples"]:
                        self.assertEqual(row["from"], int(slot))
                        self.assertNotEqual(row["from"], row["to"])
                        self.assertNotIn(row["id"], samples)
                        self.assertEqual(row["received_ns"] - row["sent_ns"], 200_000)
                        self.assertLessEqual(command["start_ns"] + row["received_ns"], result["finish_ns"])
                        samples[row["id"]] = row
                self.assertEqual(set(samples), set(range(count)))
                edges = {(row["from"], row["to"]) for row in samples.values()}
                self.assertEqual(len(edges), 6)

    def test_owner_change_with_fresh_map_pin(self):
        fixture, gate = Fixture(), Controller()
        fixture.begin(gate)
        current, _ = fixture.map_at(4 * SECOND)
        rows = [pages[0]["partitions"][0] for pages in current["pages"]]
        original = next(row for row in rows if row["local_primary"])
        substitute = next(row for row in rows if not row["local_primary"] and not row["local_backup"])
        original["local_primary"], substitute["local_primary"] = False, True
        with self.assertRaisesRegex(ValueError, "^owner_changed$"):
            fixture.preload(gate, self.raw, self.pin, populated=sealed(current))

    def test_authority_and_volume_reserve_before_preload(self):
        for reason in ("offline_authority", "insufficient_volume_reserve"):
            with self.subTest(reason=reason):
                fixture, gate = Fixture(), Controller()
                if reason == "insufficient_volume_reserve":
                    fixture.capacity["volume_free"]["private"] = 64 * 1024**2 - 1
                with self.assertRaisesRegex(ValueError, f"^{reason}$"):
                    fixture.begin(gate, authorized=reason != "offline_authority")
                self.assertFalse(gate.report["registered_order"])
                self.assertEqual(gate.report["issued"], 0)


if __name__ == "__main__":
    unittest.main()
