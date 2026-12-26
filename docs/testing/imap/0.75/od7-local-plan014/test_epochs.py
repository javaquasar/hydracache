import hashlib
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from epochs import LOG_NAME, SLOTS, STORE_NAME, audit


NODES = (907, 41, 553)
LEADER = 1
TEST_DIRECTORY = Path(__file__).parent
REMOVE_SLOT_0 = bytes((0x10, 0x01, 0x18, 0x8B, 0x07))


def digest(payload):
    return hashlib.sha256(payload.encode() if isinstance(payload, str) else payload).hexdigest()


class Fixture:
    def __init__(self):
        self.rows = {slot: [] for slot in SLOTS}

    def event(self, slot, event, kind, payload, result, **override):
        rows = self.rows[slot]
        previous = rows[-1] if rows else {"epoch": 0, "config": 0, "term": 1}
        before = previous["epoch"]
        row = {
            "run": "z14", "seq": len(rows) + 1,
            "us": (1000, 10, 5000)[slot] + 7 * len(rows),
            "node": NODES[slot], "term": previous["term"], "leader": NODES[LEADER],
            "role": "Leader" if slot == LEADER else "Follower",
            "epoch": before + (result == "changed"), "before": before,
            "config": previous["config"], "event": event, "source": 0,
            "kind": kind, "hash": digest(payload), "origin": "-",
            "index": 0, "entry_term": 0, "result": result,
        }
        row.update(override)
        rows.append(row)
        return row

    def submit(self, slot, kind, payload, result, index=0, **override):
        return self.event(
            slot, "submit", kind, payload, result, source=NODES[slot],
            origin="membership_leave" if kind == "leave" else "test_origin",
            index=index, entry_term=override.get("term", 1) if index else 0, **override,
        )

    def receive(self, source, kind, payload, result, index=0):
        return self.event(
            LEADER, "receive", kind, payload, result, source=NODES[source],
            index=index, entry_term=1 if index else 0,
        )

    def entry(self, index, kind, payload, result, slots=SLOTS, term=1):
        for slot in slots:
            self.event(slot, "append", kind, payload, "persisted", index=index,
                       entry_term=term, term=term)
            self.event(slot, "apply", kind, payload, result, index=index,
                       entry_term=term, term=term,
                       config=index if result == "config" else self.rows[slot][-1]["config"])

    def boot(self):
        self.entry(1, "empty", "", "empty")

    def store_reports(self):
        reports = []
        for slot, rows in self.rows.items():
            committed = 0
            snapshot_index = snapshot_term = 0
            retained = {}
            for row in rows:
                index = row["index"]
                if row["event"] == "append":
                    retained = {i: entry for i, entry in retained.items() if i < index}
                    types = {"conf": "EntryConfChange", "conf_v2": "EntryConfChangeV2"}
                    retained[index] = {
                        "index": index, "term": row["entry_term"], "hash": row["hash"],
                        "entry_type": types.get(row["kind"], "EntryNormal"),
                    }
                if row["event"] == "apply":
                    committed = index
                if row["event"] == "snapshot":
                    snapshot_index, snapshot_term = index, row["entry_term"]
                    committed = index
                    retained = {i: entry for i, entry in retained.items() if i > index}
            reports.append({
                "slot": slot, "commit": committed, "applied": committed,
                "snapshot_index": snapshot_index, "snapshot_term": snapshot_term,
                "entries": list(retained.values()),
            })
        return reports

    def write(self, directory, stores=None):
        for slot, rows in self.rows.items():
            lines = ["ordinary server message", *(
                "HYDRACACHE_M3_EPOCH " + json.dumps(row) for row in rows
            )]
            (directory / LOG_NAME.format(slot)).write_text("\n".join(lines) + "\n", encoding="utf-8")
        reports = self.store_reports() if stores is None else stores
        (directory / STORE_NAME).write_text(json.dumps(reports), encoding="utf-8")

    def audit(self, stores=None):
        with TemporaryDirectory(dir=TEST_DIRECTORY) as path:
            directory = Path(path)
            self.write(directory, stores)
            return audit(directory)


def codes(report):
    return {entry["code"] for entry in report["issues"]}


class EpochAudit(unittest.TestCase):
    def test_direct_and_forwarded_joins_use_separate_local_clocks(self):
        fixture = Fixture()
        fixture.boot()
        fixture.submit(LEADER, "start", "a", "assigned", 2)
        fixture.entry(2, "start", "a", "changed")
        forwarded = fixture.submit(0, "repair", "b", "forwarded")
        received = fixture.receive(0, "repair", "b", "assigned", 3)
        fixture.entry(3, "repair", "b", "changed")

        report = fixture.audit()
        self.assertEqual(report["status"], "complete")
        self.assertTrue(report["coverage_complete"])
        direct, remote = report["transitions"]
        self.assertEqual(direct["attribution"]["initiator"]["slot"], LEADER)
        cause = remote["attribution"]
        self.assertEqual(cause["initiator"]["slot"], 0)
        self.assertEqual(cause["assignment_candidates"], [{"slot": LEADER, "seq": received["seq"]}])
        self.assertLess(remote["applies"][LEADER]["us"], forwarded["us"])
        self.assertEqual(cause["leader_append"]["slot"], LEADER)
        self.assertEqual(cause["submit_to_apply_us"], 14)
        for member in report["members"]:
            expected = 21 if member["slot"] in (0, LEADER) else 14
            self.assertEqual(member["epoch_intervals"][0]["elapsed_us"], expected)

    def test_rejections_and_duplicates_are_preserved(self):
        fixture = Fixture()
        fixture.boot()
        fixture.submit(LEADER, "start", "a", "rejected")
        fixture.submit(LEADER, "start", "a", "duplicate")
        fixture.submit(LEADER, "start", "a", "assigned", 2)
        fixture.entry(2, "start", "a", "changed")
        fixture.submit(LEADER, "start", "a", "assigned", 3)
        fixture.entry(3, "start", "a", "duplicate")
        fixture.submit(0, "cancel", "b", "forwarded")
        fixture.receive(0, "cancel", "b", "rejected")

        report = fixture.audit()
        self.assertEqual(report["status"], "complete")
        self.assertEqual(report["proposal_counts"]["submit"], {
            "rejected": 1, "duplicate": 1, "assigned": 2, "forwarded": 1,
        })
        self.assertEqual(report["proposal_counts"]["receive"], {"rejected": 1})
        self.assertEqual([row["index"] for row in report["transitions"]], [2])
        self.assertEqual(report["other_applications"][-1]["applies"][0]["result"], "duplicate")
        self.assertEqual(report["repeated_payloads"][0]["entries"], [
            {"index": 2, "entry_term": 1}, {"index": 3, "entry_term": 1},
        ])

    def test_forwarded_attempt_is_ambiguous_with_identical_candidates(self):
        fixture = Fixture()
        fixture.boot()
        fixture.submit(0, "repair", "same", "forwarded")
        fixture.submit(0, "repair", "same", "forwarded")
        fixture.receive(0, "repair", "same", "assigned", 2)
        fixture.entry(2, "repair", "same", "changed")

        report = fixture.audit()
        self.assertEqual(report["status"], "incomplete")
        self.assertTrue(report["coverage_complete"])
        cause = report["transitions"][0]["attribution"]
        self.assertEqual(cause["status"], "ambiguous")
        self.assertEqual(cause["reason"], "multiple_forwarded_submits")
        self.assertEqual(len(cause["submit_candidates"]), 2)
        self.assertIsNone(cause["initiator"])
        self.assertIsNone(cause["submit_to_apply_us"])

    def test_forwarded_attempt_after_its_own_apply_cannot_have_caused_it(self):
        fixture = Fixture()
        fixture.boot()
        fixture.submit(0, "repair", "same", "forwarded")
        fixture.receive(0, "repair", "same", "assigned", 2)
        fixture.entry(2, "repair", "same", "changed")
        fixture.submit(0, "repair", "same", "forwarded")
        fixture.receive(0, "repair", "same", "duplicate")
        self.assertEqual(fixture.audit()["status"], "complete")

    def test_receive_without_forwarded_submit_cannot_prove_initiator(self):
        fixture = Fixture()
        fixture.boot()
        fixture.receive(2, "repair", "a", "assigned", 2)
        fixture.entry(2, "repair", "a", "changed")

        report = fixture.audit()
        self.assertEqual(report["status"], "incomplete")
        self.assertTrue(report["coverage_complete"])
        cause = report["transitions"][0]["attribution"]
        self.assertEqual(cause["reason"], "missing_forwarded_submit")
        self.assertIsNone(cause["initiator"])

    def test_submit_in_future_raft_term_cannot_have_caused_receive(self):
        fixture = Fixture()
        fixture.boot()
        fixture.submit(0, "repair", "same", "forwarded", term=2)
        fixture.receive(0, "repair", "same", "assigned", 2)
        fixture.entry(2, "repair", "same", "changed", (1, 2))
        fixture.event(0, "append", "repair", "same", "persisted", index=2, entry_term=1)
        fixture.event(0, "apply", "repair", "same", "changed", index=2, entry_term=1)

        report = fixture.audit()
        self.assertTrue(report["coverage_complete"])
        self.assertIn("epoch_attribution_incomplete", codes(report))
        self.assertEqual(report["transitions"][0]["attribution"]["submit_candidates"], [])

    def test_matching_hash_at_another_index_cannot_supply_assignment(self):
        fixture = Fixture()
        fixture.boot()
        fixture.submit(LEADER, "start", "same", "assigned", 3)
        fixture.entry(2, "start", "same", "changed")
        fixture.entry(3, "start", "same", "duplicate")

        report = fixture.audit()
        self.assertIn("epoch_attribution_incomplete", codes(report))
        self.assertEqual(report["transitions"][0]["attribution"]["reason"], "missing_assignment")

    def test_missing_and_conflicting_replicas_do_not_cover_epoch(self):
        fixture = Fixture()
        fixture.boot()
        fixture.submit(LEADER, "member", "a", "assigned", 2)
        fixture.entry(2, "member", "a", "changed", (0, LEADER))
        report = fixture.audit()
        self.assertIn("missing_member_apply", codes(report))
        self.assertFalse(report["transitions"][0]["three_member_coverage"])

        fixture.entry(2, "member", "another-member", "changed", (2,))
        report = fixture.audit()
        self.assertIn("inconsistent_member_apply", codes(report))
        self.assertEqual(len(report["transitions"]), 2)
        self.assertTrue(all(not row["three_member_coverage"] for row in report["transitions"]))

    def test_snapshot_is_not_a_substitute_for_apply(self):
        fixture = Fixture()
        fixture.boot()
        fixture.submit(LEADER, "repair", "a", "assigned", 2)
        fixture.entry(2, "repair", "a", "changed", (0, LEADER))
        fixture.event(2, "snapshot", "unknown", "snapshot-body", "installed",
                      index=2, entry_term=1, config=2, epoch=1)

        report = fixture.audit()
        self.assertIn("snapshot_does_not_prove_coverage", codes(report))
        self.assertIn("missing_member_apply", codes(report))
        self.assertEqual(report["members"][2]["snapshots"][0]["epoch"], 1)
        self.assertFalse(report["coverage_complete"])

    def test_missing_append_and_apply_sequence_gap_break_coverage(self):
        fixture = Fixture()
        fixture.boot()
        fixture.submit(LEADER, "member", "a", "assigned", 2)
        fixture.entry(2, "member", "a", "changed")
        fixture.submit(LEADER, "start", "b", "assigned", 3)
        fixture.entry(3, "start", "b", "changed")
        stores = fixture.store_reports()
        del fixture.rows[2][2:4]

        report = fixture.audit(stores)
        self.assertFalse(report["coverage_complete"])
        self.assertTrue({"sequence_gap", "append_gap", "apply_gap", "epoch_discontinuity",
                         "missing_member_apply"} <= codes(report))

    def test_local_interval_is_unknown_across_clock_regression(self):
        fixture = Fixture()
        fixture.boot()
        fixture.submit(LEADER, "member", "a", "assigned", 2)
        fixture.entry(2, "member", "a", "changed")
        fixture.submit(LEADER, "start", "b", "assigned", 3)
        fixture.entry(3, "start", "b", "changed")
        fixture.rows[0][-2]["us"] = 0

        report = fixture.audit()
        self.assertIn("clock_regressed", codes(report))
        self.assertIsNone(report["members"][0]["epoch_intervals"][0]["elapsed_us"])
        self.assertEqual(report["members"][2]["epoch_intervals"][0]["elapsed_us"], 14)

    def test_departing_member_final_conf_is_reported_as_a_limited_exception(self):
        fixture = Fixture()
        fixture.boot()
        fixture.submit(0, "leave", "self", "forwarded")
        fixture.receive(0, "leave", "self", "assigned", 2)
        fixture.entry(2, "leave", "self", "changed")
        fixture.submit(LEADER, "conf", REMOVE_SLOT_0, "assigned", 3)
        fixture.entry(3, "conf", REMOVE_SLOT_0, "config", (1, 2))
        report = fixture.audit()
        self.assertEqual(report["status"], "complete")
        self.assertEqual(report["final_configuration_without_slot_0"], 3)
        self.assertTrue(report["transitions"][0]["three_member_coverage"])

        fixture.entry(4, "empty", "", "empty", (1, 2))
        report = fixture.audit()
        self.assertIsNone(report["final_configuration_without_slot_0"])
        self.assertIn("missing_member_apply", codes(report))

    def test_empty_replaces_duplicate_removal_and_can_remain_unapplied_on_slot_zero(self):
        fixture = Fixture()
        fixture.boot()
        fixture.submit(0, "leave", "self", "forwarded")
        fixture.receive(0, "leave", "self", "assigned", 2)
        fixture.entry(2, "leave", "self", "changed")
        fixture.submit(0, "conf", REMOVE_SLOT_0, "forwarded")
        fixture.submit(LEADER, "conf", REMOVE_SLOT_0, "assigned", 3)
        fixture.entry(3, "conf", REMOVE_SLOT_0, "config")
        fixture.receive(0, "conf", REMOVE_SLOT_0, "assigned", 4)
        fixture.entry(4, "empty", "", "empty", (1, 2))
        fixture.event(0, "append", "empty", "", "persisted", index=4, entry_term=1)

        report = fixture.audit()
        self.assertEqual(report["status"], "complete")
        self.assertEqual(report["departure_tail"]["index"], 4)
        self.assertEqual(report["departure_tail"]["status"], "empty_retained_without_apply_on_slot_0")
        self.assertEqual(report["departure_tail"]["remove_slot_0_index"], 3)
        self.assertEqual(report["members"][0]["store"]["applied"], 3)
        self.assertEqual(report["members"][0]["store"]["last_index"], 4)
        attempt = next(row for row in report["attempts"] if row["index"] == 4)
        self.assertEqual(attempt["assignment"]["status"], "configuration_replaced_by_empty")
        self.assertEqual(attempt["assignment"]["append"]["kind"], "empty")
        self.assertEqual(report["repeated_payloads"], [])

        stores = fixture.store_reports()
        stores[0]["entries"].pop()
        report = fixture.audit(stores)
        self.assertIsNone(report["departure_tail"])
        self.assertIn("append_without_store_entry", codes(report))

    def test_final_configuration_for_other_node_is_not_a_departure_exception(self):
        fixture = Fixture()
        fixture.boot()
        fixture.submit(0, "leave", "self", "forwarded")
        fixture.receive(0, "leave", "self", "assigned", 2)
        fixture.entry(2, "leave", "self", "changed")
        other_removal = bytes((0x10, 0x01, 0x18, NODES[1]))
        fixture.submit(LEADER, "conf", other_removal, "assigned", 3)
        fixture.entry(3, "conf", other_removal, "config", (1, 2))

        report = fixture.audit()
        self.assertIsNone(report["departure_tail"])
        self.assertIn("missing_member_apply", codes(report))

    def test_leader_duplicate_removal_can_follow_forwarded_removal(self):
        fixture = Fixture()
        fixture.boot()
        fixture.submit(0, "leave", "self", "forwarded")
        fixture.receive(0, "leave", "self", "assigned", 2)
        fixture.entry(2, "leave", "self", "changed")
        fixture.submit(0, "conf", REMOVE_SLOT_0, "forwarded")
        fixture.receive(0, "conf", REMOVE_SLOT_0, "assigned", 3)
        fixture.entry(3, "conf", REMOVE_SLOT_0, "config")
        fixture.submit(LEADER, "conf", REMOVE_SLOT_0, "assigned", 4)
        fixture.entry(4, "empty", "", "empty", (1, 2))
        fixture.event(0, "append", "empty", "", "persisted", index=4, entry_term=1)

        report = fixture.audit()
        self.assertEqual(report["status"], "complete")
        tail = report["departure_tail"]
        self.assertEqual(tail["status"], "empty_retained_without_apply_on_slot_0")
        self.assertEqual(tail["remove_slot_0_attribution"]["initiator"]["slot"], 0)
        self.assertEqual(tail["suppressed_submit"]["slot"], LEADER)

    def test_common_missing_tail_is_detected_by_independent_store(self):
        fixture = Fixture()
        fixture.boot()
        fixture.submit(LEADER, "repair", "common", "assigned", 2)
        fixture.entry(2, "repair", "common", "changed")
        stores = fixture.store_reports()
        for rows in fixture.rows.values():
            del rows[2:]

        report = fixture.audit(stores)
        self.assertFalse(report["coverage_complete"])
        for code in ("store_entry_without_append", "store_applied_entry_without_apply"):
            self.assertEqual({row["slot"] for row in report["issues"] if row["code"] == code},
                             set(SLOTS))
        self.assertEqual(report["transitions"], [])

    def test_store_rejects_mismatched_hash_term_and_entry_type(self):
        fixture = Fixture()
        fixture.boot()
        stores = fixture.store_reports()
        stores[0]["entries"][0]["hash"] = digest("other")
        stores[1]["entries"][0]["term"] = 2
        stores[2]["entries"][0]["entry_type"] = "EntryConfChangeV2"

        report = fixture.audit(stores)
        for code in ("store_append_mismatch", "store_apply_mismatch"):
            self.assertEqual({row["slot"] for row in report["issues"] if row["code"] == code},
                             set(SLOTS))

    def test_duplicate_and_missing_store_slots_are_incomplete(self):
        fixture = Fixture()
        fixture.boot()
        stores = fixture.store_reports()
        stores[2]["slot"] = 0
        report = fixture.audit(stores)
        self.assertTrue({"duplicate_store_slot", "missing_store_slot"} <= codes(report))
        self.assertEqual(report["status"], "incomplete")

    def test_missing_store_report_is_incomplete(self):
        fixture = Fixture()
        fixture.boot()
        with TemporaryDirectory(dir=TEST_DIRECTORY) as path:
            directory = Path(path)
            fixture.write(directory)
            (directory / STORE_NAME).unlink()
            report = audit(directory)
        self.assertEqual(report["status"], "incomplete")
        self.assertEqual(codes(report), {"unreadable_store_report"})

    def test_assigned_nonconfiguration_without_same_payload_append_is_incomplete(self):
        fixture = Fixture()
        fixture.boot()
        fixture.submit(LEADER, "repair", "a", "assigned", 2)
        fixture.entry(2, "empty", "", "empty")
        report = fixture.audit()
        self.assertTrue(report["coverage_complete"])
        self.assertIn("assigned_append_mismatch", codes(report))
        self.assertEqual(report["attempts"][0]["assignment"]["status"], "append_mismatch")
        self.assertEqual(report["transitions"], [])

    def test_uncommitted_suffix_can_be_replaced_by_a_higher_term(self):
        fixture = Fixture()
        fixture.boot()
        for slot in SLOTS:
            fixture.event(slot, "append", "repair", "stale", "persisted", index=2, entry_term=1)
        fixture.submit(LEADER, "repair", "current", "assigned", 2, term=2)
        fixture.entry(2, "repair", "current", "changed", term=2)
        self.assertEqual(fixture.audit()["status"], "complete")

    def test_bad_shape_and_mixed_run_are_rejected_without_echoing_payload_or_path(self):
        fixture = Fixture()
        fixture.boot()
        fixture.rows[2][0]["run"] = "different"
        fixture.rows[2][1]["node"] = NODES[0]
        fixture.submit(LEADER, "member", "a", "rejected")
        fixture.rows[1][-1]["origin"] = "10.0.0.55:9000"
        with TemporaryDirectory(dir=TEST_DIRECTORY) as path:
            directory = Path(path)
            fixture.write(directory)
            with (directory / LOG_NAME.format(0)).open("a", encoding="utf-8") as stream:
                stream.write('HYDRACACHE_M3_EPOCH { "address": "10.0.0.55:9000"\n')
            command = [sys.executable, "-B", str(Path(__file__).with_name("epochs.py")), path]
            result = subprocess.run(command, capture_output=True, text=True, check=False)

        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr, "")
        self.assertNotIn("10.0.0.55", result.stdout)
        self.assertNotIn(path, result.stdout)
        self.assertTrue({"invalid_field", "invalid_json", "multiple_run_labels",
                         "multiple_nodes_in_slot"} <= codes(json.loads(result.stdout)))

    def test_member_without_markers_is_incomplete(self):
        fixture = Fixture()
        fixture.boot()
        fixture.rows[0].clear()
        report = fixture.audit()
        self.assertIn("no_markers", codes(report))
        self.assertIn("missing_member_apply", codes(report))


if __name__ == "__main__":
    unittest.main()
