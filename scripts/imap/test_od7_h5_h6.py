import copy
from hashlib import sha256
import io
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import od7_h5_h6 as h


VALUE = "ca" * 32
ROSTER = [
    {"slot": i, "role": "leader" if i == 1 else "follower", "raft_id": str(i + 10),
     "generation": 75001 + i, "grid_cpu": i + 1}
    for i in range(3)
]


def event(kind, stamp, fields, context=h.ZERO_CONTEXT, slot=0):
    return {"event": kind, "server_mono_ns": stamp, "fields": fields, "context": context, "slot": slot}


def marked_fixture():
    clients, traces, releases, reaps, marks, plan = [], [], [], [], [], {"slots": []}
    for i in range(2):
        context = f"{i + 1:032x}"
        origin = 1000 + i * 120
        start = i * 120
        clients.append({"id": i, "owner_slot": 0, "endpoint_slot": 0, "issue": None,
                        "key_return_ns": None, "restore": None, "observed_value_sha256": VALUE,
                        "scheduled_ns": start, "released_ns": start + 5, "permit_ns": start + 6,
                        "worker_start_ns": start + 7, "key_ready_ns": start + 8,
                        "primary": {"issue": None, "start_ns": start + 9, "reply_ns": start + 110},
                        "done_ns": start + 120})
        traces.append({"id": i, "generation": 75001, "correlation": i + 1,
                       "invoke_submit_ns": start + 10, "grpc_request_stream_poll_ns": start + 11,
                       "grpc_decoded_response_ns": start + 108, "invoke_done_ns": start + 109})
        releases.append({"id": i, "decision_ns": start + 3, "wake_ns": None, "wake_kind": "closed"})
        reaps.append({"id": i, "reaped_ns": start + 121})
        plan["slots"].append({"id": i, "owner": 0, "endpoint": 0, "partitions": [3]})
        invocation = ["75001", str(i + 1)]
        marks.extend([
            event("hc2_dispatch", origin, invocation + [""]),
            event("send_started", origin + 11, ["MsgReadIndex", "10", "11", ""], context),
            event("send_cancelled", origin + 31, ["MsgReadIndex", "10", "11", "20"], context),
            event("index_done", origin + 50, ["40"], context),
            event("h2_get_read_index_context", origin + 51, invocation + [context]),
            event("hc2_read_quorum", origin + 52, invocation + ["42"]),
            event("owner_read", origin + 55, ["true", "50", "1", "42", "1", "1", "1"], context),
            event("hc2_dispatch_done", origin + 56, invocation + [""]),
            event("hc2_reply_grpc_poll", origin + 60, invocation),
        ])
    # Unbound same-process interval intersects only the first measured GET.
    marks.append(event("index_done", 1010, ["15"], "f" * 32))
    marks.append(event("send_started", 1001, ["MsgReadIndex", "10", "11", ""], "f" * 32))
    measurement = {"phase": {"attempts": clients, "elapsed_ns": 245, "planned": 2, "first_failure_id": None,
                             "peak_active": 1},
                   "transport": {"rows": traces, "tcp_wire": None, "repeated_stages": 0},
                   "releases": releases, "reaps": reaps, "passed": True, "window_end_ns": 232,
                   "clock": {"bridge_before_ns": 5000, "bridge_after_ns": 5010,
                             "start_mono_ns": 5005, "start_lead_ns": 0}}
    return {"index": 1, "measurement": measurement, "server_marks": {"rows": marks, "receipts": []}}, plan


class ObservationTests(unittest.TestCase):
    def inspect(self, data, plan, details=None):
        return h.inspect_block(data, ROSTER, plan, 2, "c1", VALUE, details)

    def test_partition_of_same_id_with_independent_clocks(self):
        data, plan = marked_fixture()
        details = io.StringIO()
        samples, stats = self.inspect(data, plan, details)
        self.assertEqual(samples[0].parts, (11, 37, 10, 40, 5, 1, 4, 2, 10))
        self.assertEqual((samples[0].reply, samples[0].done, samples[0].sdk_reply), (110, 120, 101))
        self.assertEqual(stats["completed_in_window"], 1)
        self.assertEqual(stats["matched_get_send_event_counts"]["MsgReadIndex.cancelled"], 2)
        self.assertEqual(stats["unbound_send_event_counts"]["MsgReadIndex.started"], 1)
        self.assertEqual(stats["unpaired_send_multiplicity"], {"joined_get": 0, "unbound": 1})
        self.assertEqual([x.readiness_proxy for x in samples], [True, False])
        packed = list(map(json.loads, details.getvalue().splitlines()))
        self.assertEqual(packed[0]["control_ids"], [1])
        self.assertEqual(packed[0]["raft_send_marks"][1]["event"], "send_cancelled")
        # A different clock origin leaves durations invariant.
        for marker in data["server_marks"]["rows"]:
            marker["server_mono_ns"] += 8_000_000_000
        translated, _ = self.inspect(data, plan)
        self.assertEqual(samples[0].parts, translated[0].parts)

    def test_missing_and_duplicate_id(self):
        data, plan = marked_fixture()
        rows = data["measurement"]["transport"]["rows"]
        second = rows.pop()
        with self.assertRaisesRegex(ValueError, "missing or excess ID"):
            self.inspect(data, plan)
        # Reordering input records is immaterial once the explicit ID is joined.
        rows.insert(0, second)
        self.inspect(data, plan)
        rows[1]["id"] = rows[0]["id"]
        with self.assertRaisesRegex(ValueError, "duplicate ID"):
            self.inspect(data, plan)

    def test_duplicate_and_missing_server_stage(self):
        data, plan = marked_fixture()
        marks = data["server_marks"]["rows"]
        marks.append(marks[0].copy())
        with self.assertRaisesRegex(ValueError, "duplicate server hc2_dispatch"):
            self.inspect(data, plan)
        marks.pop()
        marks.pop(0)
        with self.assertRaisesRegex(ValueError, "missing server stages"):
            self.inspect(data, plan)

    def test_wrong_and_reused_read_index_context(self):
        data, plan = marked_fixture()
        binds = [x for x in data["server_marks"]["rows"] if x["event"] == "h2_get_read_index_context"]
        for context, expected in (("9" * 32, "missing"), (binds[0]["fields"][2], "reused")):
            binds[1]["fields"][2] = context
            with self.assertRaisesRegex(ValueError, expected):
                self.inspect(data, plan)

    def test_other_ids_existing_invocation_is_rejected(self):
        data, plan = marked_fixture()
        traces = data["measurement"]["transport"]["rows"]
        traces[0]["correlation"] = traces[1]["correlation"]
        with self.assertRaisesRegex(ValueError, "reused invocation"):
            self.inspect(data, plan)

    def test_client_generation_routed_role_and_payload_integrity(self):
        for row_type, field, changed, expected in (
            ("traces", "generation", 75002, "routed owner or generation"),
            ("calls", "owner_slot", 1, "routed owner or generation"),
            ("calls", "observed_value_sha256", "9" * 64, "outcome or payload"),
        ):
            with self.subTest(field=field):
                data, plan = marked_fixture()
                m = data["measurement"]
                rows = m["transport"]["rows"] if row_type == "traces" else m["phase"]["attempts"]
                rows[0][field] = changed
                with self.assertRaisesRegex(ValueError, expected):
                    self.inspect(data, plan)

    def test_client_and_server_clock_order_and_cross_clock_residual(self):
        data, plan = marked_fixture()
        client = data["measurement"]["transport"]["rows"][0]
        client["grpc_decoded_response_ns"] = 10
        with self.assertRaisesRegex(ValueError, "client: invalid monotonic"):
            self.inspect(data, plan)
        client["grpc_decoded_response_ns"] = 52
        with self.assertRaisesRegex(ValueError, "shorter than same-ID"):
            self.inspect(data, plan)
        client["grpc_decoded_response_ns"] = 108
        index_done = next(x for x in data["server_marks"]["rows"] if x["event"] == "index_done")
        index_done["fields"][0] = "60"
        with self.assertRaisesRegex(ValueError, "server within owner process"):
            self.inspect(data, plan)

    def test_send_belongs_to_correct_sender_role_and_context_owner(self):
        data, plan = marked_fixture()
        send = data["server_marks"]["rows"][1]
        send["slot"] = 2
        with self.assertRaisesRegex(ValueError, "sender/target"):
            self.inspect(data, plan)
        send["slot"] = 0
        send["fields"][2] = "12"
        with self.assertRaisesRegex(ValueError, "leader target"):
            self.inspect(data, plan)
        send["slot"], send["fields"] = 2, ["MsgReadIndex", "12", "11", ""]
        with self.assertRaisesRegex(ValueError, "different owner"):
            self.inspect(data, plan)

    def test_valid_repeated_heartbeats_remain_distinct(self):
        data, plan = marked_fixture()
        context = data["server_marks"]["rows"][1]["context"]
        for i in range(2):
            # Rows may appear out of timestamp order when separate threads write.
            data["server_marks"]["rows"].insert(0, event(
                "send_started", 888 - i, ["MsgHeartbeat", "11", "12", ""], context, slot=1))
            data["server_marks"]["rows"].insert(0, event(
                "send_finished", 890 - i, ["MsgHeartbeat", "11", "12", "true", "1"], context, slot=1))
        _, stats = self.inspect(data, plan)
        self.assertEqual(stats["matched_get_send_event_counts"]["MsgHeartbeat.started"], 2)
        self.assertEqual(stats["matched_get_send_event_counts"]["MsgHeartbeat.finished_ok"], 2)

    def test_tokio_and_linux_decisions_can_precede_schedule(self):
        schedule = 573005
        client = {"id": 1, "scheduled_ns": schedule, "released_ns": 620000}
        h.validate_release(client, {"decision_ns": 500000, "wake_ns": 610000, "wake_kind": "slept"},
                           "tokio", 0, {})
        start = 10_000_000
        release = {"decision_ns": 500000, "wake_ns": 590000, "wake_kind": "slept",
                   "deadline_mono_ns": start + schedule, "decision_mono_ns": start + 500000,
                   "wake_mono_ns": start + 590000, "producer_release_mono_ns": start + 599000,
                   "producer_release_ns": 599000, "ticket_receive_ns": 610000}
        clock = {"start_mono_ns": start, "bridge_after_ns": start - 5_000_000, "start_lead_ns": 5_000_000}
        h.validate_release(client, release, "linux", 0, clock)
        release["ticket_receive_ns"] = 598999
        with self.assertRaisesRegex(ValueError, "Linux ticket clock bridge"):
            h.validate_release(client, release, "linux", 0, clock)


class ProvenanceTests(unittest.TestCase):
    def test_manifest_digest_rejects_replaced_bytes_or_size(self):
        path = Path("manifest.json")
        original = b'{"ok":true}'
        digest = sha256(original).hexdigest()
        with patch.object(Path, "read_bytes", return_value=original):
            self.assertEqual(h.read_json(path, digest, len(original)), {"ok": True})
        with patch.object(Path, "read_bytes", return_value=b'{"ok":false}'):
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                h.read_json(path, digest)
        with patch.object(Path, "open", return_value=io.BytesIO(b'{"ok":false}')):
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                h.digest_file(path, digest)

    def test_cannot_reseal_summary_at_an_alternate_root(self):
        with patch.object(Path, "read_bytes", return_value=b'{"qualification":false}') as read:
            with self.assertRaisesRegex(ValueError, "summary-data.json: SHA-256"):
                h.replay(Path("restored"))
            self.assertEqual(read.call_count, 1)

    def test_writer_receipts_allow_filtered_rows_and_reject_drops_or_contradictions(self):
        raw = {"marked": True, "server_off": None, "server_marks": {
            "epoch": 3, "errors": [], "scope": "process_relative_monotonic_ns",
            "rows": [{"slot": i} for i in range(3)],
            "receipts": [{"written": 2, "dropped": 0, "total_file_bytes": 10} for _ in range(3)]}}
        frozen = {"server_marks": {"complete": True, "joined": 2, "expected": 2,
                                   "missing_joins": 0, "collector_errors": []},
                  "server_marker_boundary": {"written": [2, 2, 2], "total_file_bytes": [10, 10, 10]}}
        self.assertEqual(h.receipt_boundary(raw, frozen, (1, [0, 0, 0]), 2), (3, [10, 10, 10]))
        for key, value in (("written", 0), ("dropped", 1), ("total_file_bytes", 0)):
            invalid = copy.deepcopy(raw)
            invalid["server_marks"]["receipts"][1][key] = value
            with self.assertRaisesRegex(ValueError, "contradictory marker receipt at slot 1"):
                h.receipt_boundary(invalid, frozen, (1, [0, 0, 0]), 2)
        raw["server_marks"]["receipts"][1]["written"] = 3
        with self.assertRaisesRegex(ValueError, "disagrees with frozen H4 analysis"):
            h.receipt_boundary(raw, frozen, (1, [0, 0, 0]), 2)


class SensitivityTests(unittest.TestCase):
    def test_nearest_stratum_controls_exclude_self_and_resolve_ties(self):
        samples = [h.Sample(1, i, 0, i, i, i, (i,)) for i in range(20)]
        samples.extend(h.Sample(1, i + 50, 1, i, i, i, (i,)) for i in range(20))
        samples.extend(h.Sample(2, i, 0, i, i, i, (i,)) for i in range(20))
        controls = h.choose_controls(samples)
        self.assertEqual([row.id for row in controls[1, 9]], [8, 10, 7, 11])
        self.assertEqual([row.id for row in controls[1, 0]], [7, 8, 9, 10, 11])
        self.assertEqual([row.id for row in controls[2, 9]], [8, 10, 7, 11])
        self.assertEqual([row.id for row in controls[1, 59]], [58, 60, 57, 61])
        self.assertEqual(h.choose_controls(samples[:1])[1, 0], [])
        self.assertEqual(h.median_twice([10, 11]), 21)

    def test_overlap_exclusion_occurs_after_fixing_the_original_rank_window(self):
        samples = [h.Sample(1, i, 0, i, i, i, (i,)) for i in range(20)]
        for i in (7, 9):
            samples[i].readiness_proxy = True
        initial = h.choose_controls(samples)
        filtered = h.choose_controls(samples, exclude_overlap=True)
        self.assertEqual([x.id for x in initial[1, 0]], [7, 8, 9, 10, 11])
        self.assertEqual([x.id for x in filtered[1, 0]], [8, 10, 11])

    def test_overlap_sensitivity_keeps_other_target_slice_and_full_arm_denominator(self):
        limit = h.LIMITS[0]
        parts = (0,) * h.READ_INDEX_PART + (10,) + (0,) * (len(h.PARTS) - h.READ_INDEX_PART - 1)
        sample = h.Sample(1, 0, 0, limit + 5, limit + 5, 0, parts, readiness_proxy=True,
                          control_count=1, control_twice=tuple(2 * p for p in parts),
                          alternate_read_index_twice=5, proxy_control_removed=1)
        other = h.Sample(1, 1, 0, limit + 5, limit + 5, 0, parts)
        summary = h.readiness_control_sensitivity([sample, other], "reply", limit)
        overlap = summary["target_slices"]["visible_overlap_targets"]
        self.assertEqual((summary["arm_n"], summary["before"], overlap["targets_with_changed_control_selection"]),
                         (2, 2, 1))
        self.assertEqual((overlap["whole_arm_after_original_control"], overlap["whole_arm_after_filtered_control"]),
                         (2, 1))
        self.assertEqual(summary["target_slices"]["other_targets"]["whole_arm_after_filtered_control"], 2)

    def test_threshold_duplicates_band_edges_and_same_id_replacement(self):
        limit = h.LIMITS[0]
        parts = (12, 0, 0, 0, 0, 0, 0, 0, 20)
        rows = [h.Sample(1, i, 0, limit + shift, limit + shift + 20, 0, parts,
                         control_count=1, control_twice=(19,) + (0,) * 8)
                for i, shift in enumerate((-h.BAND, 0, 1, h.BAND, h.BAND + 1))]
        stats = h.sensitivity(rows, "reply", limit, 12)
        self.assertEqual((stats["n"], stats["before"], stats["nearest_rank_allowance"]), (5, 3, 0))
        cohorts = stats["target_cohorts"]
        self.assertEqual([cohorts[key]["target_ids"] for key in h.COHORTS], [5, 4, 1, 3])
        stage = cohorts["over_limit"]["one_segment_at_a_time"][h.PARTS[0]]
        self.assertEqual(stage["after_control"], 2)
        self.assertEqual(stage["whole_arm_after_control_in_this_group"], 11)
        self.assertEqual(stage["after_ideal_zero"], 2)
        self.assertNotIn("reply_to_done", cohorts["over_limit"]["one_segment_at_a_time"])
        completion = h.sensitivity(rows, "done", limit, 12)
        self.assertEqual(completion["target_cohorts"]["over_limit"]["one_segment_at_a_time"]["reply_to_done"]
                         ["after_ideal_zero"], 3)
        self.assertEqual(49152 - h.rank(49152, 99), 491)


if __name__ == "__main__":
    unittest.main()
