import copy
import hashlib
import os
from pathlib import Path
import tempfile
import unittest

from verify_native import location_rows, outcomes, spec_for
from verify_sidecars import clock_identity, resource_interval, verify_marker_tsv, verify_window


IDENTITY = {"clock": "CLOCK_MONOTONIC", "boot_id": "ea25b18b-51b0-4cdf-88e8-cdd8ec303cdf",
            "time_namespace": "time:[4026531834]"}


def snapshot(clock, ticks, incarnation=4):
    counters = {"user_ticks": ticks, "system_ticks": ticks, "start_ticks": 1}
    task = {"counters": {"Ok": {**counters, "start_ticks": incarnation}}, "tid": 3,
            "read_begin_mono_ns": clock + 1, "read_end_mono_ns": clock + 2,
            "voluntary": {"Ok": ticks}, "involuntary": {"Ok": ticks}}
    return {"process": {"pid": 2, "role": "generator", "slot": None},
            "usage": {"Ok": counters}, "read_begin_mono_ns": clock,
            "read_end_mono_ns": clock + 1, "threads": {"Ok": [task]}}


class FixtureTests(unittest.TestCase):
    def test_registration(self):
        self.assertEqual(spec_for("one", "linux", "calibration", "instrumented")["order"], "ABBA")
        for generator in ("c1", "linux", "tokio"):
            for profile in ("plain", "instrumented"):
                spec = spec_for("two", generator, "observation", profile)
                self.assertEqual((spec["order"], spec["operations_per_block"]), ("ABBABAAB", 12_288))
                self.assertFalse(spec["arm_a"]["marked"])
                self.assertTrue(spec["arm_b"]["marked"])
        with self.assertRaises(ValueError):
            spec_for("three", "c1", "calibration", "plain")

    def test_peer_refusal_and_unissued_ids(self):
        refusal = {"kind": "sdk", "peer_refused": True, "code": "Unavailable",
                   "mutation_outcome_unproven": False}
        row = {"id": 0, "permit_ns": 10, "issue": None, "restore": None, "primary": {"issue": refusal}}
        phase = {"phase": {"attempts": [row]}, "releases": [{"id": 0}], "reaps": [{"id": 0}]}
        counts, good = outcomes(phase, 2, "test")
        self.assertEqual((counts["peer_refusals"], counts["unissued"], good),
                         ({"Unavailable": 1}, 1, []))
        phase["reaps"].append({"id": 0})
        with self.assertRaisesRegex(ValueError, "reaped IDs"):
            outcomes(phase, 2, "test")
        phase["phase"]["attempts"].append(row)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            outcomes(phase, 2, "test")

    def test_actual_poll_neighbors_keep_ties_and_last_request(self):
        plan = {"slots": [{"owner": 0, "partitions": [i], "id": i} for i in range(4)]}
        rows = [{"id": i, "generation": 75001, "correlation": i + 1,
                 "grpc_request_stream_poll_ns": stamp} for i, stamp in enumerate([20, 10, 10, 30])]
        phase = {"transport": {"rows": rows}}
        context = "f" * 32
        marks = {"epoch": 5, "rows": [{"slot": 0, "event": "h2_get_read_index_context",
                                      "fields": ["75001", "1", context]}]}
        result = {row["id"]: row for row in location_rows(phase, plan, 2, "B", 4, marks)}
        self.assertEqual(result[0]["actual"]["previous"], {"ids": [1, 2], "gap_ns": 10})
        self.assertEqual((result[0]["h4_close_epoch"], result[0]["read_index_context"]), (5, context))
        self.assertIsNone(result[1]["read_index_context"])
        self.assertEqual(result[1]["actual"]["same_timestamp_ids"], [2])
        self.assertIsNone(result[3]["actual"]["next"])
        self.assertIsNone(result[3]["planned_next_gap_ids"])
        self.assertNotEqual(result[0]["planned_previous_gap_ids"], result[0]["actual"]["previous"])
        phase["transport"]["rows"].append(rows[0])
        with self.assertRaisesRegex(ValueError, "duplicate"):
            list(location_rows(phase, plan, 2, "B", 4))

    def test_thread_incarnation_and_tick_deltas(self):
        start, window, end = snapshot(1, 3), snapshot(10, 5), snapshot(20, 8, 5)
        window_sample = resource_interval(start, window, start, window, 8, 100, "test")
        self.assertEqual(window_sample["matched_tid_totals"],
                         {"user_ticks": 2, "system_ticks": 2, "voluntary": 2, "involuntary": 2})
        drain_sample = resource_interval(window, end, window, end, 2, 100, "test")
        self.assertIsNone(drain_sample["matched_tid_totals"])
        self.assertEqual(drain_sample["unmatched_before"], [(3, 4)])
        self.assertEqual(drain_sample["unmatched_after"], [(3, 5)])
        self.assertTrue(drain_sample["duration_below_tick_quantum"])

    def test_incompatible_window_bridge_and_time_namespace(self):
        start, window, end = snapshot(1, 3), snapshot(12, 4), snapshot(22, 6)
        clock = {"bridge_before_ns": 4, "bridge_after_ns": 5, "start_lead_ns": 0}
        phase = {"clock": clock, "window_end_ns": 6, "phase": {"elapsed_ns": 14},
                 "resources": {"before": [start], "window_end": [{**window, "threads": None}],
                               "after": [end]}}
        side = {"schema_version": 1, "block_index": 0, "phase": "measurement", "marked": False,
                "clock": clock, "clock_identity": IDENTITY, "window_end_ns": 6, "elapsed_ns": 14,
                "window_end_observed_mono_ns": 11, "drain_completed_observed_mono_ns": 21,
                "resources": {**phase["resources"], "window_end_threads": [window]}}
        run = {"processes": [window["process"]], "clk_tck": 100}
        self.assertEqual(verify_window(side, phase, 0, "measurement", False, run)["clock_identity"], IDENTITY)
        side["window_end_observed_mono_ns"] = 9
        with self.assertRaises(ValueError):
            verify_window(side, phase, 0, "measurement", False, run)
        with self.assertRaisesRegex(ValueError, "clock identity"):
            clock_identity({**IDENTITY, "time_namespace": "[4026531834]"})

    def test_raw_marker_seams_reject_changed_bytes_and_drops(self):
        payload = b"1\tunknown\n2\tnative\n"
        receipt = {"total_file_bytes": len(payload), "written": 2, "dropped": 0}
        gates = [{"epoch": 1, "enabled": False, "receipts": [receipt], "prior_total_file_bytes": [0]}]
        export = {"bytes": len(payload), "rows": 2, "complete_last_row": True,
                  "sha256": hashlib.sha256(payload).hexdigest(), "matches_final_ack": True,
                  "last_ack": {"epoch": 1, "enabled": False, "receipt": receipt}}
        with tempfile.TemporaryDirectory(dir=os.environ.get("OD7_156_TEST_DIR")) as work:
            path = Path(work) / "h4-member-0.tsv"
            path.write_bytes(payload)
            verify_marker_tsv(path, export, gates, 0, True)
            bad = copy.deepcopy(gates)
            bad[0]["receipts"][0]["dropped"] = 1
            with self.assertRaisesRegex(ValueError, "dropped"):
                verify_marker_tsv(path, export, bad, 0, True)
            path.write_bytes(payload.replace(b"native", b"change"))
            with self.assertRaisesRegex(ValueError, "hash"):
                verify_marker_tsv(path, export, gates, 0, True)


if __name__ == "__main__":
    unittest.main()
