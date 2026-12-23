"""Exercise prefix joining with copies of historical H6 events."""

from copy import deepcopy
from dataclasses import replace
from pathlib import Path
import os
import unittest

from h6_prefix import check_block, load_block, model_prefix, replay


DEFAULT = "target/od7-pipeline-075/section-193/h6/inputs"


def measurement(case):
    return case.block["measurement"]


def mutable_prefix(full, count):
    case = model_prefix(full, count)
    marks = case.block["server_marks"]
    marks["rows"] = deepcopy(marks["rows"])
    phase = measurement(case)["phase"]
    transport = measurement(case)["transport"]
    phase["attempts"] = deepcopy(phase["attempts"])
    transport["rows"] = deepcopy(transport["rows"])
    return case


def change_event(case, pid, match, operation):
    process = case.processes[pid]
    rows = process.events[case.epoch].copy()
    i = next(i for i, row in enumerate(rows) if match(row))
    operation(rows, i)
    case.processes[pid] = replace(process, events={**process.events, case.epoch: rows})


class TestH6(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.full = load_block(Path(os.environ.get("OD7_H6_INPUTS", DEFAULT)), 1)
        full = cls.full
        case = model_prefix(full, 64)
        cls.first = measurement(case)["transport"]["rows"][0]
        slot = full.plan["slots"][0]["owner"]
        cls.owner = full.roster[slot]["pid"]
        cls.context = next(r["fields"][2] for r in case.block["server_marks"]["rows"]
                           if r["event"] == "h2_get_read_index_context"
                           and r["slot"] == slot and tuple(map(int, r["fields"][:2])) ==
                           (cls.first["generation"], cls.first["correlation"]))

    def reject(self, case, reason, *, count=64):
        captured = []
        with self.assertRaisesRegex(ValueError, reason):
            check_block(case, captured.append, issued_count=count)
        self.assertEqual(captured, [])

    def mutate(self, case, kind, modify, *, leader=False):
        pid = case.leader_pid if leader else self.owner
        change_event(case, pid, lambda event: event.kind == kind and event.context == self.context, modify)

    def test_strict_reader_keeps_full_id_requirement(self):
        full = self.full
        case = model_prefix(full, 64)
        with self.assertRaisesRegex(ValueError, "incomplete fixture GET IDs"):
            replay.replay_block(case.block, case.plan, case.roster, case.processes, case.diag,
                                case.leader_pid, self.fail)

    def test_model_keeps_later_context_acks(self):
        case = model_prefix(self.full, 5000)
        rows = []
        report = check_block(case, rows.append, issued_count=5000)
        self.assertEqual(report["coverage"], {"follower": 3407, "leader": 1593})
        self.assertEqual(report["later_context_acks"], 2)
        self.assertEqual([r["id"] for r in rows if not r["decisive_ack"]["same_context"]], [1959, 4941])
        self.assertTrue(all(r["http_pair_ns"] > 0 for r in rows if r["role"] == "follower"))

    def test_missing_and_duplicate_operation(self):
        for duplicate in (False, True):
            with self.subTest(duplicate=duplicate):
                case = mutable_prefix(self.full, 64)
                attempts = measurement(case)["phase"]["attempts"]
                if duplicate:
                    attempts.append(deepcopy(attempts[0]))
                else:
                    attempts.pop()
                self.reject(case, "duplicate fixture identity" if duplicate else "issued prefix")

    def test_suffix_client(self):
        case = mutable_prefix(self.full, 64)
        measurement(case)["transport"]["rows"].append(measurement(self.full)["transport"]["rows"][64])
        self.reject(case, "unexpected issued prefix")

    def test_suffix_native_stage(self):
        case = mutable_prefix(self.full, 64)
        client = measurement(self.full)["transport"]["rows"][64]
        marker = next(r for r in self.full.block["server_marks"]["rows"] if r["event"] == "hc2_dispatch"
                      and tuple(map(int, r["fields"][:2])) == (client["generation"], client["correlation"]))
        case.block["server_marks"]["rows"].append(marker)
        self.reject(case, "native request outside issued prefix")

    def test_suffix_h6_event(self):
        case = mutable_prefix(self.full, 64)
        original = self.full.processes[self.owner]
        issued = {r.context for r in case.processes[self.owner].events[case.epoch]}
        extra = next(r for r in original.events[case.epoch] if r.kind == "owner_wait_invocation"
                     and r.fields != ("-", "-") and r.context not in issued)
        case.processes[self.owner].events[case.epoch].append(extra)
        self.reject(case, "H6 invocation missing, repeated or outside issued prefix")

    def test_suffix_partial_h6_path(self):
        for kind, pid in (("lookup_finish", self.owner),
                          ("quorum_response_generated", self.full.leader_pid)):
            with self.subTest(kind=kind):
                case = mutable_prefix(self.full, 64)
                present = case.processes[pid].events[case.epoch]
                issued = {r.context for r in present}
                extra = next(r for r in self.full.processes[pid].events[case.epoch]
                             if r.kind == kind and r.context not in issued)
                present.append(extra)
                self.reject(case, "H6 event outside issued prefix")

    def test_wrong_generation_and_correlation(self):
        for field in ("generation", "correlation"):
            with self.subTest(field=field):
                case = mutable_prefix(self.full, 64)
                client = measurement(case)["transport"]["rows"][0]
                client[field] += 100000
                self.reject(case, "generation disagrees" if field == "generation" else "missing native request")

    def test_swap_unique_client_ids_within_slot(self):
        case = mutable_prefix(self.full, 64)
        clients = measurement(case)["transport"]["rows"]
        second = next(row for row in clients[1:] if row["generation"] == clients[0]["generation"])
        clients[0]["id"], second["id"] = second["id"], clients[0]["id"]
        self.reject(case, "client stages disagree with dispatch interval")

    def test_missing_or_duplicate_native_mark(self):
        for duplicate in (False, True):
            with self.subTest(duplicate=duplicate):
                case = mutable_prefix(self.full, 64)
                marks = case.block["server_marks"]["rows"]
                i = next(i for i, row in enumerate(marks) if row["event"] == "hc2_dispatch")
                if duplicate:
                    marks.append(marks[i].copy())
                else:
                    marks.pop(i)
                self.reject(case, "duplicate native stage" if duplicate else "missing native request stage")

    def test_alien_context(self):
        case = mutable_prefix(self.full, 64)
        stage = next(row for row in case.block["server_marks"]["rows"]
                     if row["event"] == "h2_get_read_index_context" and row["fields"][2] == self.context)
        stage["fields"][2] = "f" * 32
        self.reject(case, "H6 invocation missing, repeated or outside issued prefix")

    def test_wrong_http_direction(self):
        case = mutable_prefix(self.full, 64)

        def reverse(rows, i):
            r = rows[i]
            rows[i] = replace(r, fields=(r.fields[0], r.fields[2], r.fields[1], *r.fields[3:]))

        self.mutate(case, "http_envelope_received", reverse, leader=True)
        self.reject(case, "missing or ambiguous H6 stage")

    def test_wrong_decisive_ack(self):
        case = mutable_prefix(self.full, 64)

        def change_ack(rows, i):
            rows[i] = replace(rows[i], fields=(str(int(rows[i].fields[0]) + 987654), *rows[i].fields[1:]))

        self.mutate(case, "quorum_response_generated", change_ack, leader=True)
        self.reject(case, "decisive Raft ACK missing")

    def test_duplicate_decisive_ack(self):
        case = mutable_prefix(self.full, 64)
        self.mutate(case, "heartbeat_ack_step", lambda rows, i: rows.append(rows[i]), leader=True)
        self.reject(case, "duplicate ACK sequence")

    def test_missing_raft_event(self):
        case = mutable_prefix(self.full, 64)
        self.mutate(case, "proof_release", lambda rows, i: rows.pop(i))
        self.reject(case, "missing or ambiguous H6 stage")

    def test_indeterminate_cross_process_clock(self):
        case = mutable_prefix(self.full, 64)
        process = case.processes[case.leader_pid]
        original = process.bounds[case.epoch]
        wider = replace(original, lo=original.lo - 2_000_000, hi=original.hi + 2_000_000)
        case.processes[case.leader_pid] = replace(process, bounds={**process.bounds, case.epoch: wider})
        self.reject(case, "unproved H6 clock order")


if __name__ == "__main__":
    unittest.main()
