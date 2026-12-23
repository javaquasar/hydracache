import json
from pathlib import Path
import tempfile
import unittest

from capture import InvalidCapture, read_trace
from replay import Health, analyze, raft_node_id


CONTEXT = "ab" * 16
ACK_CONTEXT = "cd" * 16
BOOT = "8a9400b5-214b-479a-aa48-bc6aa2b895f9"
NAMESPACE = "time:[4026531834]"
OWNER, OTHER, LEADER = [raft_node_id(f"grid-{slot}") for slot in range(3)]


def trace_rows(pid, node, rows):
    def row(ns, kind, context, *fields, block=1):
        return "\t".join(map(str, (ns, block, kind, context, pid * 10, *fields))) + "\n"

    return (
        f"od7-h6-v1\t{pid}\t{node}\t{BOOT}\t{NAMESPACE}\n"
        + row(0, "clock_origin", "-", 10000, 10010, block=0)
        + row(100, "clock_begin", "-", 10100, 10110)
        + "".join(row(*entry) for entry in rows)
        + row(1000, "clock_end", "-", 11000, 11010)
        + row("-", "block_end", "-", 2, len(rows), 0)
    )


def fixture(root):
    diag = root / "diag"
    diag.mkdir()
    raw = root / "fixture"
    raw.mkdir()
    roster = [{"pid": 41 + slot, "slot": slot, "node_id": f"grid-{slot}", "connection_generation": 75001 + slot}
              for slot in range(3)]

    def write(path, obj):
        path.write_text(json.dumps(obj), encoding="utf-8")

    write(raw / "run.json", {"members": roster})
    write(raw / "plan.json", {"slots": [{"id": 0, "owner": 0, "partitions": [42]}],
                             "placement": {"leader": {"node_id": "grid-2"}}})
    marks = {"epoch": 2, "errors": [], "rows": [
        {"slot": 0, "event": kind, "fields": ["75001", "99", CONTEXT], "server_mono_ns": ns}
        for ns, kind in [(210, "hc2_dispatch"), (419, "h2_get_read_index_context"),
                         (470, "hc2_dispatch_done"), (490, "hc2_reply_grpc_poll")]
    ]}
    client = {"id": 0, "generation": 75001, "correlation": 99,
              "grpc_request_stream_poll_ns": 200, "grpc_decoded_response_ns": 520}
    attempt = {"id": 0, "owner_slot": 0, "endpoint_slot": 0, "issue": None,
               "primary": {"issue": None, "reply_ns": 530},
               "scheduled_ns": 180, "done_ns": 540}
    block = {"index": 0, "marked": True, "arm": "B", "server_marks": marks,
             "measurement": {"transport": {"repeated_stages": 0, "rows": [client]},
                             "phase": {"attempts": [attempt]}}}
    write(raw / "block-000.json", block)
    for epoch in (1, 2):
        write(diag / f"h4-gate-{epoch:03}.json", {"epoch": epoch, "enabled": epoch == 1, "issue": None})
    window = {"block_index": 0, "marked": True,
              "clock_identity": {"clock": "CLOCK_MONOTONIC", "boot_id": BOOT, "time_namespace": NAMESPACE},
              "clock": {"bridge_before_ns": 9990, "bridge_after_ns": 10000, "start_lead_ns": 10}}
    write(diag / "window-000-measurement.json", window)
    forward = ("MsgReadIndex", OWNER, LEADER, 0, 0)
    reply = ("MsgReadIndexResp", LEADER, OWNER, 7, 29)
    owner_rows = [
        (80, "health_baseline", "-", 1, 60, 75, 80, 90, 12, "ready"),
        (220, "owner_wait_invocation", CONTEXT, 75001, 99),
        (225, "raft_read_begin", CONTEXT, OWNER, LEADER, 7, 12),
        (230, "ready_persisted_message", CONTEXT, *forward, 7),
        (240, "http_send_submit", CONTEXT, *forward, 0),
        (255, "proof_wait_start", CONTEXT),
        (265, "health_start", "-", 2),
        (400, "http_envelope_received", CONTEXT, *reply, 0),
        (403, "raft_read_step", CONTEXT, *reply, 7),
        (405, "ready_read_state", CONTEXT, OWNER, 7, 29),
        # Publication and wake return may be emitted in another physical file order.
        (410, "proof_wait_resumed", CONTEXT, "true"),
        (409, "proof_release", CONTEXT, 7, 29, 30, "true"),
        (411, "owner_wait_return", CONTEXT, "index_done"),
        (412, "owner_proof_received", CONTEXT, 42, 12, 100),
        (420, "value_prefix_start", CONTEXT, 29),
        (425, "value_prefix_finish", CONTEXT, "ok", 12, 4, 4),
        (430, "lookup_start", CONTEXT, "false"),
        (435, "lookup_finish", CONTEXT, "true"),
        (440, "owner_read_finish", CONTEXT, "true"),
        (456, "health_publish", "-", 2, 265, 450, 456, 457, 12, "ready"),
    ]
    leader_rows = [
        (270, "http_envelope_received", CONTEXT, *forward, 0),
        (275, "raft_read_step", CONTEXT, *forward, 7),
        (310, "heartbeat_ack_step", ACK_CONTEXT, 1, OTHER, LEADER, 7),
        (320, "quorum_response_generated", CONTEXT, 1, LEADER, OWNER, 7, 29, ACK_CONTEXT),
        (321, "ready_message", CONTEXT, *reply, 7),
        (340, "http_send_submit", CONTEXT, *reply, 0),
        (800, "heartbeat_ack_step", ACK_CONTEXT, 2, OTHER, LEADER, 7),
    ]
    for pid, node, rows in [(41, OWNER, owner_rows), (42, OTHER, []), (43, LEADER, leader_rows)]:
        (diag / f"h6-{pid}.tsv").write_text(trace_rows(pid, node, rows), encoding="utf-8")
    return raw, diag, block, window, leader_rows


class H6Replay(unittest.TestCase):
    def setup_fixture(self, temp):
        return fixture(Path(temp))

    def test_exact_batched_ack_and_last_request(self):
        with tempfile.TemporaryDirectory() as temp:
            raw, diag, *_ = self.setup_fixture(temp)
            rows = []
            summary = analyze(raw, diag, rows.append)
            self.assertEqual(summary["blocks"][0]["coverage"], {"follower": 1})
            [row] = rows
            self.assertEqual(row["decisive_ack"]["id"], 1)
            self.assertEqual(row["decisive_ack"]["context"], ACK_CONTEXT)
            self.assertFalse(row["decisive_ack"]["same_context"])
            self.assertEqual(row["readiness_at_owner_wait"]["age_ns"], 140)
            self.assertEqual(row["health_probe_overlap_with_wait"]["owner"], [{"probe": 2, "overlap_ns": 146}])
            self.assertIsNone(row["same_session"]["next"])
            self.assertIn("successful_socket_read", row["unobserved"])
            self.assertEqual(row["intervals"]["owner.proof_release:owner.proof_wait_resumed"]["hi_ns"], 1)

    def test_missing_ack_does_not_choose_repeat(self):
        with tempfile.TemporaryDirectory() as temp:
            raw, diag, _, _, leader = self.setup_fixture(temp)
            leader = [row for row in leader if not (row[1] == "heartbeat_ack_step" and row[3] == 1)]
            (diag / "h6-43.tsv").write_text(trace_rows(43, LEADER, leader), encoding="utf-8")
            rows = []
            summary = analyze(raw, diag, rows.append)
            self.assertEqual(summary["blocks"][0]["coverage"], {"unresolved": 1})
            self.assertEqual(rows[0]["issue"], "decisive Raft ACK missing")
            self.assertNotIn("intervals", rows[0])

    def test_leader_uses_local_read_state_and_local_clock(self):
        with tempfile.TemporaryDirectory() as temp:
            raw, diag, block, *_ = self.setup_fixture(temp)
            plan_path = raw / "plan.json"
            plan = json.loads(plan_path.read_text())
            plan["slots"][0]["owner"] = 2
            plan_path.write_text(json.dumps(plan))
            for row in block["server_marks"]["rows"]:
                row["slot"] = 2
                row["fields"][0] = "75003"
            block["measurement"]["transport"]["rows"][0]["generation"] = 75003
            attempt = block["measurement"]["phase"]["attempts"][0]
            attempt["owner_slot"] = attempt["endpoint_slot"] = 2
            (raw / "block-000.json").write_text(json.dumps(block))
            old_owner = read_trace(diag / "h6-41.tsv")
            omitted = {"clock_begin", "clock_end", "block_end", "ready_persisted_message",
                       "http_envelope_received", "http_send_submit", "raft_read_step"}
            override = {"owner_wait_invocation": (75003, 99),
                        "raft_read_begin": (LEADER, LEADER, 7, 12),
                        "ready_read_state": (LEADER, 7, 29)}
            rows = [(row.ns, row.kind, row.context, *override.get(row.kind, row.fields))
                    for row in old_owner.events[1] if row.kind not in omitted]
            rows.extend([(310, "heartbeat_ack_step", ACK_CONTEXT, 1, OTHER, LEADER, 7),
                         (320, "quorum_read_state_generated", CONTEXT, 1, LEADER, 7, 29, ACK_CONTEXT)])
            (diag / "h6-43.tsv").write_text(trace_rows(43, LEADER, rows), encoding="utf-8")
            (diag / "h6-41.tsv").write_text(trace_rows(41, OWNER, []), encoding="utf-8")
            output = []
            self.assertEqual(analyze(raw, diag, output.append)["blocks"][0]["coverage"], {"leader": 1})
            self.assertEqual(output[0]["intervals"]["owner.quorum_read_state_generated:owner.ready_read_state"],
                             {"lo_ns": 85, "hi_ns": 85, "order_independently_proved": True})

    def test_conflicting_clock_witnesses_are_retained(self):
        with tempfile.TemporaryDirectory() as temp:
            _, diag, *_ = self.setup_fixture(temp)
            file = diag / "h6-41.tsv"
            file.write_text(file.read_text().replace("11000\t11010", "11100\t11110"))
            with self.assertRaises(InvalidCapture) as failed:
                read_trace(file)
            self.assertEqual(failed.exception.witnesses["lower"]["event"], "clock_end")
            self.assertEqual(failed.exception.witnesses["upper"]["event"], "clock_origin")

    def test_incompatible_time_namespace(self):
        with tempfile.TemporaryDirectory() as temp:
            raw, diag, _, window, _ = self.setup_fixture(temp)
            window["clock_identity"]["time_namespace"] = "time:[100]"
            (diag / "window-000-measurement.json").write_text(json.dumps(window))
            with self.assertRaisesRegex(InvalidCapture, "incompatible generator clock"):
                analyze(raw, diag, lambda _: None)

    def test_duplicate_identity_rejected_before_path(self):
        with tempfile.TemporaryDirectory() as temp:
            raw, diag, block, *_ = self.setup_fixture(temp)
            block["measurement"]["transport"]["rows"] *= 2
            (raw / "block-000.json").write_text(json.dumps(block))
            with self.assertRaisesRegex(InvalidCapture, "duplicate fixture identity"):
                analyze(raw, diag, lambda _: None)

    def test_unknown_health_and_bad_loss_receipt(self):
        self.assertEqual(Health([]).at(123, 1), {"status": "unobserved"})
        with tempfile.TemporaryDirectory() as temp:
            _, diag, *_ = self.setup_fixture(temp)
            file = diag / "h6-42.tsv"
            file.write_text(file.read_text().replace("\t2\t0\t0", "\t2\t0\t1"))
            with self.assertRaisesRegex(InvalidCapture, "incomplete H6 block"):
                read_trace(file)

    def test_late_publication_retains_boundary_witness(self):
        with tempfile.TemporaryDirectory() as temp:
            _, diag, *_ = self.setup_fixture(temp)
            path = diag / "h6-42.tsv"
            with path.open("a", encoding="utf-8") as file:
                file.write("997\t1\tlate_event\t-\t420\thealth_publish\t3\t990\t994\t997\t1002\t12\tready\n")
            with self.assertRaisesRegex(InvalidCapture, "after its block receipt") as failed:
                read_trace(path)
            self.assertEqual(failed.exception.witnesses["fields"],
                             ["health_publish", "3", "990", "994", "997", "1002", "12", "ready"])


if __name__ == "__main__":
    unittest.main()
