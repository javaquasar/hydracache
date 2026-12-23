"""H2 checker regressions, with optional negative controls against real evidence.

Set OD7_H2_TEST_MATRIX to a diagnostic matrix containing the source scenarios
to run the artifact mutation tests. The original evidence is opened read-only.
"""

from contextlib import contextmanager, redirect_stdout
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from dataclasses import replace

import od7_verify_h2 as h2


DEFAULT_WORK = Path(__file__).resolve().parents[2] / "target" / "od7-pipeline-075" / "checker"
WORK = Path(os.environ.get("OD7_H2_TEST_WORK", DEFAULT_WORK))
MATRIX = os.environ.get("OD7_H2_TEST_MATRIX")
EXTENSION = os.environ.get("OD7_H2_TEST_EXTENSION")
MONOTONIC_CASE = os.environ.get("OD7_H2_TEST_MONOTONIC_CASE")


@contextmanager
def scratch():
    WORK.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=WORK, prefix="negative-") as path:
        yield Path(path)


def manifest():
    return {"seed": 75007, "qualification": False, "selected": None, "failed": [],
            "planned": list(h2.CASES), "completed": list(h2.CASES),
            "case_accounting": [{"case": name, "points": [], "verdict": "passed"} for name in h2.CASES]}


def mutate_events(folder, change):
    path = folder / "process-verdict.json"
    raw = h2.read_json(path)
    change(raw["events"])
    path.write_text(json.dumps(raw), encoding="utf-8")


def event(rows, name):
    return next(row for row in rows if row["event"] == name)


class VerifyH2(unittest.TestCase):
    def test_strict_monotonic_deadline_uses_original_anchor_exactly(self):
        rows = [h2.Trace(1, False, line, 200 + line, stage, session=104, remaining=remaining, sample_mono_ns=sample)
                for line, stage, sample, remaining in ((1, "h2_write_effective_deadline", 110, 990),
                                                        (2, "h2_ack_remaining", 120, 980),
                                                        (3, "h2_proposal_remaining", 180, 920),
                                                        (4, "h2_lane_wait_expired", 1100, 0))]
        self.assertEqual(h2.verify_monotonic_deadlines(rows)["status"], "verified")
        for index, forged in ((0, replace(rows[0], remaining=991)), (2, replace(rows[2], remaining=921)),
                              (3, replace(rows[3], sample_mono_ns=1099))):
            samples = list(rows)
            samples[index] = forged
            with self.subTest(stage=forged.stage), self.assertRaisesRegex(h2.Rejected, "original monotonic deadline"):
                h2.verify_monotonic_deadlines(samples)
        with self.assertRaisesRegex(h2.Incomplete, "missing original deadline anchor"):
            h2.verify_monotonic_deadlines(rows[1:])

    def test_launch_can_reuse_one_member_name_with_independent_evidence(self):
        first = h2.LaunchEvidence(frozenset({"a", "b", "c"}), 100, 200, "first", frozenset({"read-a"}),
                                  frozenset({("a", "req", "k", "v", 120, 150)}), frozenset({("a", 145)}))
        second = h2.LaunchEvidence(frozenset({"a", "d", "e"}), 130, 230, "second", frozenset({"read-b"}),
                                   frozenset({("a", "req", "k", "v", 155, 175)}), frozenset({("a", 166)}))
        self.assertIsNone(first.reuse(second))

    def test_inventory_requires_real_scenario_directories_and_complete_manifest(self):
        with scratch() as root:
            for name in h2.CASES[:-1]:
                (root / name).mkdir()
            (root / "process-verdict.json").write_text(json.dumps(manifest()), encoding="utf-8")
            with self.assertRaisesRegex(h2.Incomplete, h2.CASES[-1]):
                h2.verify_inventory(root)
            (root / h2.CASES[-1]).mkdir()
            for name in h2.CASES:
                row = {"case": name, "points": [], "verdict": "passed", "client_outcomes": [], "certified_effects": []}
                (root / name / "process-verdict.json").write_text(json.dumps(row), encoding="utf-8")
            h2.verify_inventory(root)
            report = h2.verify_tree(root)
            self.assertEqual(report["local_evidence"], "rejected")
            self.assertEqual(report["section_5"]["status"], "rejected")

    def test_manifest_rejects_altered_content(self):
        with scratch() as root:
            case = root / "lanes"
            case.mkdir()
            trace = case / "member-0.tsv"
            trace.write_bytes(b"entry\n")
            checksum = hashlib.sha256(trace.read_bytes()).hexdigest()
            (root / "SHA256SUMS").write_text(f"{checksum}  lanes/member-0.tsv\n", encoding="utf-8")
            self.assertEqual(h2.verify_manifest(root), 1)
            trace.write_bytes(b"changed\n")
            with self.assertRaisesRegex(h2.Rejected, "checksum mismatch"):
                h2.verify_manifest(root)

    def test_missing_sdk_result_and_unexplained_read(self):
        begin = {"event": "put_start", "session": 101, "operation_id": "write", "epoch": 3,
                 "partition": 12, "key": "1" * 64, "value": "2" * 64, "unix_ns": 100}
        end = {"event": "put_result", "session": 101, "correlation": 2, "success": True, "error": None,
               "retry": None, "unix_ns": 200}
        attempt = h2.journal_attempts([begin, end])[101]
        applied = h2.Trace(0, False, 4, 150, "h2_apply_entry")
        prefix = h2.Prefix(12, 3, 1, "3" * 64)
        effect = h2.Effect(prefix, h2.Position(5, 6), attempt, 0, 1, applied, {0: applied})
        h2.verify_read_value(102, attempt.key, attempt.value, 152, 0, {prefix: effect})
        with self.assertRaisesRegex(h2.Incomplete, "terminal result"):
            h2.journal_attempts([begin])
        with self.assertRaisesRegex(h2.Rejected, "unexplained"):
            h2.verify_read_value(102, attempt.key, "4" * 64, 152, 0, {prefix: effect})

    def test_verify_exact_command_encoding(self):
        prefix = {"partition": 28, "epoch": 3, "version": 2,
                  "previous": "9a12cfc3df530a46397eae748a96570e4fbb1283cbe5f5348a57dbef444bacd8",
                  "digest": "86f6409257829aee1c14f22a4873c84b0b93512f479eadbcd69fea551809714a"}
        raw = {"position": {"term": 1, "index": 9}, "kind": "EntryNormal", "empty": False,
               "sha256": "e6dfbee4376cebe27068122e18e90c20a8a16fecb5d668a4c1e03caaf41afdef", "prefix": prefix}
        self.assertEqual(h2.Entry.from_json(raw).position, h2.Position(1, 9))
        prefix["previous"] = "0" * 64
        with self.assertRaisesRegex(h2.Rejected, "corrupt Raft command payload"):
            h2.Entry.from_json(raw)


@unittest.skipUnless(MATRIX, "set OD7_H2_TEST_MATRIX to run controls on actual process evidence")
class VerifyActualEvidence(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(MATRIX)
        for name in ("lost-ack", "crash-committed", "crash-uncommitted-replaced"):
            report = h2.verify_tree(cls.root, name)
            if report["local_evidence"] != "verified":
                raise AssertionError(f"source of negative controls must first pass: {name} {report['cases'][name]}")

    def check_negative(self, name, mutate, reason, status=None):
        with scratch() as root:
            case = root / name
            shutil.copytree(self.root / name, case)
            mutate(case)
            report = h2.verify_tree(root, name)
            self.assertNotEqual(report["local_evidence"], "verified")
            if status is not None:
                self.assertEqual(report["local_evidence"], status, report["cases"][name])
            self.assertRegex(report["cases"][name]["reason"], reason)

    def require_source(self, name):
        report = h2.verify_tree(self.root, name)
        if report["local_evidence"] != "verified":
            self.skipTest(f"requires verified {name} case: {report['cases'][name]['reason']}")

    def test_missing_confirmed_id_in_both_value_journals(self):
        def drop_effect(rows):
            for copy in event(rows, "value_reopened_journals")["detail"]["copies"]:
                copy["effects"].pop()
        self.check_negative("lost-ack", lambda case: mutate_events(case, drop_effect), "missing a confirmed ID")

    def test_drop_sdk_put_receipt(self):
        def drop_result(rows):
            rows.remove(event(rows, "put_result"))
        self.check_negative("lost-ack", lambda case: mutate_events(case, drop_result), "missing SDK PUT trial or terminal result")

    def test_duplicate_application(self):
        def duplicate(case):
            path = case / "member-0.tsv"
            with path.open("a", encoding="utf-8") as out:
                out.write(next(line for line in path.read_text(encoding="utf-8").splitlines()
                               if "\th2_apply_entry\t" in line) + "\n")
        self.check_negative("lost-ack", duplicate, "duplicate application")

    def test_unexplained_get_value(self):
        def corrupt(rows):
            result = next(row for row in rows if row["event"] == "get_result" and row["success"] and row["value"])
            result["value"] = "0" * 64
        self.check_negative("lost-ack", lambda case: mutate_events(case, corrupt), "GET.*unexplained")

    def test_substitute_term_index(self):
        def change_position(case):
            path = case / "member-0.tsv"
            rows = path.read_text(encoding="utf-8").splitlines()
            index = next(i for i, line in enumerate(rows) if "\th2_apply_entry\t" in line)
            fields = rows[index].split("\t")
            fields[-2:] = [str(int(value) + 1) for value in fields[-2:]]
            rows[index] = "\t".join(fields)
            path.write_text("\n".join(rows) + "\n", encoding="utf-8")
        self.check_negative("lost-ack", change_position, "changed Raft term/index")

    def test_substitute_exact_retry_trial(self):
        def mix_attempts(rows):
            record = event(rows, "raft_crash_reconciled")["detail"]
            record["exact_retry"] = record["session"]
        self.check_negative("crash-committed", lambda case: mutate_events(case, mix_attempts), "missing exact and then repeated")

    def test_move_ack_to_another_sdk_invocation(self):
        def move_ack(case):
            path = case / "member-0.tsv"
            rows = path.read_text(encoding="utf-8").splitlines()
            index = next(i for i, line in enumerate(rows) if "\th2_exact_ack\t" in line)
            fields = rows[index].split("\t")
            fields[3] = str(int(fields[3]) + 1)
            rows[index] = "\t".join(fields)
            path.write_text("\n".join(rows) + "\n", encoding="utf-8")
        self.check_negative("lost-ack", move_ack, "mixed execution or process incarnation")

    def test_wrong_journal_value_on_both_copies(self):
        def change_value(rows):
            for copy in event(rows, "value_reopened_journals")["detail"]["copies"]:
                copy["effects"][0]["value"] = "0" * 64
        self.check_negative("lost-ack", lambda case: mutate_events(case, change_value), "wrong SDK ID or data")

    def test_append_is_not_a_commit(self):
        def forge_commit(rows):
            cut = event(rows, "raft_crash_durable_cut")["detail"]["raft"]
            cut["committed"] = max(row["position"]["index"] for row in cut["entries"])
        self.check_negative("crash-uncommitted-replaced", lambda case: mutate_events(case, forge_commit),
                            "append and commit do not match durable crash boundaries")

    def test_two_value_copies_must_be_on_distinct_members(self):
        def duplicate_slot(rows):
            slots = event(rows, "value_reopened_journals")["detail"]["slots"]
            slots[1] = slots[0]
        self.check_negative("lost-ack", lambda case: mutate_events(case, duplicate_slot), "closed journal copy slots")

    def test_wait_cancellation_needs_raw_server_event(self):
        self.require_source("wait-exits")
        def drop_cancel(case):
            for path in case.glob("member-*.tsv"):
                lines = [line for line in path.read_text(encoding="utf-8").splitlines()
                         if "\th2_dispatch_cancelled\t" not in line]
                path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.check_negative("wait-exits", drop_cancel, "missing hc2_reply_grpc_poll|missing h2_dispatch_cancelled")

    def test_wait_cancellation_needs_monotonic_drop_receipt(self):
        self.require_source("wait-exits")
        ledger = h2.read_json(self.root / "wait-exits" / "process-verdict.json")
        if "points" not in ledger:
            self.skipTest("requires monotonic cancellation evidence")
        def drop_cancel(case):
            for path in case.glob("member-*.tsv"):
                lines = [line for line in path.read_text(encoding="utf-8").splitlines()
                         if "\th2_lane_wait_cancelled\t" not in line]
                path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.check_negative("wait-exits", drop_cancel, "missing h2_lane_wait_cancelled", "not_proven")

    def mutate_wait_timer(self, folder, change):
        ledger = h2.read_json(folder / "process-verdict.json")["events"]
        writer = str(event(ledger, "put_deadline_in_lane")["detail"]["expired"])
        stages = {"h2_lane_wait_expired", "h2_outer_write_expired", "value_write_deadline"}
        for path in sorted(folder.glob("member-*.tsv")):
            rows = path.read_text(encoding="utf-8").splitlines()
            matches = [(i, line.split("\t")) for i, line in enumerate(rows)
                       if line.split("\t")[1] in stages and line.split("\t")[3] == writer]
            if matches:
                change(path, rows, matches)
                path.write_text("\n".join(rows) + "\n", encoding="utf-8")
                return
        self.fail("source case lacks a timer row for the expired writer")

    def test_wait_put_requires_the_queued_timer_receipt(self):
        self.require_source("wait-exits")
        def drop(_, rows, matches):
            rows.pop(matches[-1][0])
        self.check_negative("wait-exits", lambda case: self.mutate_wait_timer(case, drop),
                            "missing inner or outer deadline event|missing monotonic outer deadline event", "not_proven")

    def test_wait_put_requires_zero_remaining_at_the_expiry(self):
        self.require_source("wait-exits")
        def change(_, rows, matches):
            index, fields = matches[-1]
            self.assertIn(fields[1], {"h2_lane_wait_expired", "h2_outer_write_expired"})
            fields[5] = "1"
            rows[index] = "\t".join(fields)
        self.check_negative("wait-exits", lambda case: self.mutate_wait_timer(case, change),
                            "nonzero remaining deadline|original monotonic deadline|archived deadline observations disagree", "rejected")

    def test_wait_put_rejects_both_timers_for_one_trial(self):
        self.require_source("wait-exits")
        def duplicate(_, rows, matches):
            index, fields = matches[-1]
            fields[1] = "h2_outer_write_expired" if fields[1] == "h2_lane_wait_expired" else "h2_lane_wait_expired"
            fields[5] = "0"
            rows.insert(index + 1, "\t".join(fields))
        self.check_negative("wait-exits", lambda case: self.mutate_wait_timer(case, duplicate),
                            "both inner and outer PUT deadlines", "rejected")

    def test_wait_put_accepts_one_monotonic_outer_timer(self):
        self.require_source("wait-exits")
        with scratch() as root:
            path = root / "wait-exits"
            shutil.copytree(self.root / path.name, path)
            def use_outer(_, rows, matches):
                index, fields = matches[-1]
                fields[1] = "h2_outer_write_expired"
                fields[5] = "0"
                rows[index] = "\t".join(fields)
            self.mutate_wait_timer(path, use_outer)
            mutate_events(path, lambda rows: event(rows, "put_deadline_in_lane")["detail"].update(timer="h2_outer_write_expired"))
            report = h2.verify_tree(root, path.name)
            case = report["cases"][path.name]
            self.assertEqual(case["status"], "verified", case)
            self.assertEqual(case["wait_exits"]["timer"], "h2_outer_write_expired")

    def test_wait_put_rejects_a_timer_from_a_different_member(self):
        self.require_source("wait-exits")
        def move(path, rows, matches):
            other = next(candidate for candidate in path.parent.glob("member-*.tsv") if candidate != path)
            with other.open("a", encoding="utf-8") as out:
                out.write(rows.pop(matches[-1][0]) + "\n")
        self.check_negative("wait-exits", lambda case: self.mutate_wait_timer(case, move),
                            "timer|one member incarnation|mixed process incarnation|mix process incarnations", "rejected")

    def test_wait_put_rejects_cancellation_and_authority_fencing(self):
        self.require_source("wait-exits")
        for stage in ("h2_dispatch_cancelled", "h2_proposal_fenced"):
            with self.subTest(stage=stage):
                def insert(_, rows, matches):
                    index, fields = matches[-1]
                    fields[1] = stage
                    rows.insert(index + 1, "\t".join(fields))
                self.check_negative("wait-exits", lambda case: self.mutate_wait_timer(case, insert),
                                    f"unexpected {stage}", "rejected")

    def test_wait_put_rejects_an_increase_in_the_remembered_deadline(self):
        self.require_source("wait-exits")
        def increase(case):
            data = h2.read_json(case / "process-verdict.json")
            trial = str(event(data["events"], "put_deadline_in_lane")["detail"]["expired"])
            for path in case.glob("member-*.tsv"):
                rows = path.read_text(encoding="utf-8").splitlines()
                for index, row in enumerate(rows):
                    fields = row.split("\t")
                    if fields[1] == "h2_ack_remaining" and fields[3] == trial:
                        fields[5] = "1"
                        rows[index] = "\t".join(fields)
                        path.write_text("\n".join(rows) + "\n", encoding="utf-8")
                        return
            self.fail("source case lacks the original ACK deadline")
        self.check_negative("wait-exits", increase,
                            "reset or exhausted its original deadline|original monotonic deadline|archived deadline observations disagree", "rejected")

    def test_wait_put_rejects_reset_or_early_expiry_against_the_ack(self):
        self.require_source("wait-exits")
        for variant in ("rewind", "almost-expired"):
            with self.subTest(variant=variant):
                def change(folder):
                    data = h2.read_json(folder / "process-verdict.json")
                    trial = str(event(data["events"], "put_deadline_in_lane")["detail"]["expired"])
                    for path in folder.glob("member-*.tsv"):
                        allowed = {"h2_ack_remaining", "h2_proposal_remaining"}
                        rows = [line.split("\t") for line in path.read_text(encoding="utf-8").splitlines()]
                        phase = {row[1]: row for row in rows if row[1] in allowed and row[3] == trial}
                        if phase.keys() == allowed:
                            phase["h2_proposal_remaining"][5] = phase["h2_ack_remaining"][5] if variant == "rewind" else "1"
                            path.write_text("\n".join("\t".join(row) for row in rows) + "\n", encoding="utf-8")
                            return
                    self.fail("source case lacks ACK and queued proposal observations")
                self.check_negative("wait-exits", change, "original monotonic deadline|archived deadline observations disagree", "rejected")

    def test_authority_fencing_cannot_report_time_beyond_request_cap(self):
        self.require_source("term-ack")
        def excessive(folder):
            for path in folder.glob("member-*.tsv"):
                rows = [line.split("\t") for line in path.read_text(encoding="utf-8").splitlines()]
                fenced = [row for row in rows if row[1] == "h2_proposal_fenced"]
                if fenced:
                    fenced[0][5] = "9999999999"
                    path.write_text("\n".join("\t".join(row) for row in rows) + "\n", encoding="utf-8")
                    return
            self.fail("source case lacks the original fenced proposal")
        self.check_negative("term-ack", excessive, "invocation cap|original monotonic deadline", "rejected")

    def test_backup_kill_cannot_be_substituted_with_owner_kill(self):
        self.require_source("crash-backup-after-ack")
        def move_kill(rows):
            event(rows, "child_kill")["detail"]["node"] = event(rows, "backup_crash_reconciled")["detail"]["owner"]
        self.check_negative("crash-backup-after-ack", lambda case: mutate_events(case, move_kill), "stop the distinct backup")

    def test_lagging_owner_requires_raw_delivery_hold(self):
        self.require_source("apply-delivery-lag")
        def drop_delivery(case):
            for path in case.glob("member-*.tsv"):
                lines = [line for line in path.read_text(encoding="utf-8").splitlines()
                         if "\th2_commit_delivery_held\t" not in line and "\th2_append_delivery_held\t" not in line]
                path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.check_negative("apply-delivery-lag", drop_delivery, "missing actual delivery gate")

    def test_busy_policy_uses_individual_sdk_result(self):
        self.require_source("busy-lane-policy")
        def change_error(rows):
            event(rows, "policy_result")["error"] = "DeadlineExceeded"
        self.check_negative("busy-lane-policy", lambda case: mutate_events(case, change_error), "busy-lane policy outcome")

    def test_ack_authority_change_requires_real_queue_entry(self):
        self.require_source("term-ack")
        def drop_queue(rows):
            rows.remove(event(rows, "lane_queued"))
        self.check_negative("term-ack", lambda case: mutate_events(case, drop_queue), "missing control observation of actual queueing")

    def test_owner_proposal_and_success_reply_follow_exact_ack(self):
        self.require_source("term-ack")
        for stage, reason in (("h2_proposal_admitted", "owner proposal admission preceded exact ACK"),
                              ("hc2_reply_enqueued", "owner did not discover the admitted and applied certificate")):
            with self.subTest(stage=stage):
                def move(folder):
                    for path in folder.glob("member-*.tsv"):
                        rows = path.read_text(encoding="utf-8").splitlines()
                        fields = [line.split("\t") for line in rows]
                        ack = next((i for i, row in enumerate(fields) if row[1] == "h2_exact_ack" and row[3:5] == ["100", "2"]), None)
                        if ack is None:
                            continue
                        source = next(i for i, row in enumerate(fields) if row[1] == stage and row[3:5] == ["100", "2"])
                        moved = fields.pop(source)
                        moved[0] = str(int(fields[ack][0]) - 1)
                        fields.insert(ack, moved)
                        path.write_text("\n".join("\t".join(row) for row in fields) + "\n", encoding="utf-8")
                        return
                    self.fail("source case lacks the seed trial ACK")
                self.check_negative("term-ack", move, reason, "rejected")

    def test_promoted_replica_must_replay_the_certified_seed_successfully(self):
        for scenario in ("epoch-ack", "epoch-pending"):
            with self.subTest(case=scenario):
                self.require_source(scenario)
                def refuse(folder):
                    path = folder / "process-verdict.json"
                    raw = h2.read_json(path)
                    retries = [row for row in raw["events"] if row["event"] == "put_start" and row["operation_id"] == "authority-seed"]
                    replay = next(row for row in raw["events"] if row["event"] == "put_result" and row["session"] == retries[1]["session"])
                    replay.update(success=False, error="Unavailable", retry="Never")
                    next(row for row in raw["client_outcomes"] if row["attempt"]["session"] == replay["session"])["result"] = replay
                    path.write_text(json.dumps(raw), encoding="utf-8")
                self.check_negative(scenario, refuse, "certified ID did not replay successfully on the promoted replica", "rejected")

    def test_lanes_requires_reopened_journals_even_if_summary_is_clean(self):
        self.require_source("lanes")
        def drop(folder):
            path = folder / "process-verdict.json"
            raw = h2.read_json(path)
            raw["events"] = [row for row in raw["events"] if row["event"] not in {"value_reopened_journals", "value_history_confirmed"}]
            raw["certified_effects"] = []
            path.write_text(json.dumps(raw), encoding="utf-8")
        self.check_negative("lanes", drop, "reopened value journals missing partitions", "not_proven")

    def test_authority_case_cannot_drop_every_flush_and_read_proof_observation(self):
        self.require_source("term-ack")
        def drop(folder):
            stages = {"h2_owner_flush_start", "h2_backup_flush_start", "h2_read_proof_remaining"}
            for path in folder.glob("member-*.tsv"):
                lines = [row for row in path.read_text(encoding="utf-8").splitlines() if row.split("\t")[1] not in stages]
                path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.check_negative("term-ack", drop, "missing h2_owner_flush_start|backup physical flush start is missing|lacks its deadline", "not_proven")

    def test_point_accounting_cannot_claim_an_unobserved_boundary(self):
        self.require_source("term-ack")
        source = h2.read_json(self.root / "term-ack" / "process-verdict.json")
        if "points" not in source:
            self.skipTest("requires case point accounting")
        def claim(case):
            path = case / "process-verdict.json"
            raw = h2.read_json(path)
            point = next(row for row in raw["points"] if row["name"] == "lane_queued")
            point["reached"] += 1
            path.write_text(json.dumps(raw), encoding="utf-8")
        self.check_negative("term-ack", claim, "point accounting does not match the recorded sessions", "rejected")

    def test_repeated_authority_sample_cannot_reuse_same_cluster_evidence(self):
        self.require_source("term-ack")
        report = h2.verify_tree(self.root, "term-ack", repetitions=[self.root])
        repetition = report["authority_repetitions"]["cases"]["term-ack"][1]
        self.assertEqual(repetition["status"], "rejected")
        self.assertIn("reuses completed ReadIndex contexts", repetition["reason"])

    def test_accounting_cannot_be_removed_and_rehashed(self):
        with scratch() as directory:
            root = directory / "matrix"
            shutil.copytree(self.root, root)
            case_files = sorted(root.glob("*/process-verdict.json"))
            for path in case_files:
                raw = h2.read_json(path)
                for field in ("case", "points", "client_outcomes", "certified_effects"):
                    del raw[field]
                path.write_text(json.dumps(raw), encoding="utf-8")
            path = root / "process-verdict.json"
            reduced_inventory = h2.read_json(path)
            del reduced_inventory["case_accounting"]
            path.write_text(json.dumps(reduced_inventory), encoding="utf-8")
            pinned = [path, *case_files, *sorted(root.glob("*/member-*.tsv"))]
            (root / "SHA256SUMS").write_text("".join(
                f"{hashlib.sha256(member.read_bytes()).hexdigest()}  {member.relative_to(root).as_posix()}\n"
                for member in pinned), encoding="utf-8")
            report = h2.verify_tree(root)
            self.assertEqual(report["checksums"]["status"], "verified")
            self.assertEqual(report["local_evidence"], "not_proven")
            self.assertIn("missing matrix accounting", report["inventory"]["reason"])
            for case in report["cases"].values():
                self.assertIn("missing required case accounting", case["reason"])

    def test_sdk_wire_fields_are_checked_when_attempt_ordinal_is_removed(self):
        self.require_source("term-ack")
        def mutate(case):
            path = case / "process-verdict.json"
            data = h2.read_json(path)
            session = event(data["events"], "authority_fenced")["detail"]["session"]
            start = next(row for row in data["events"] if row["event"] == "put_start" and row["session"] == session)
            del start["attempt"]
            start.update(wire_id="w10e:3:od7-h2-another-command", correlation=99)
            terminals = {row["session"]: row for row in data["events"] if row["event"] == "put_result"}
            data["client_outcomes"] = [{"attempt": trial, "result": terminals[trial["session"]]}
                                       for trial in data["events"] if trial["event"] == "put_start"]
            path.write_text(json.dumps(data), encoding="utf-8")
        self.check_negative("term-ack", mutate, "SDK wire identity or member routing mismatch", "rejected")

    def test_raft_fate_summary_must_match_each_raw_voter_commit(self):
        def forged_voter(rows):
            event(rows, "raft_fate_before_retry")["detail"]["voters"] = [
                {"empty": True, "kind": "EntryNormal", "position": {"index": 1, "term": 2}, "raft_node": 42}
            ]
        self.check_negative("crash-uncommitted-replaced", lambda case: mutate_events(case, forged_voter),
                            "declared voters or exact committed entries disagree.*before-retry Raft fate", "rejected")

    def test_authority_cohorts_are_not_fresh_when_only_pids_change(self):
        with scratch() as path:
            roots = []
            for cohort, offset in (("b", 90_000), ("c", 100_000)):
                directory = path / cohort
                directory.mkdir()
                roots.append(directory)
                for name in h2.AUTHORITY_CASES:
                    self.require_source(name)
                    clone = directory / name
                    shutil.copytree(self.root / name, clone)
                    def relabel(rows):
                        cluster = event(rows, "cluster")
                        cluster["pids"] = [pid + offset for pid in cluster["pids"]]
                        for member in cluster["members"]:
                            member["pid"] += offset
                    mutate_events(clone, relabel)
            report = h2.verify_tree(self.root, repetitions=roots)
            authorities = report["authority_repetitions"]
            self.assertEqual(authorities["status"], "rejected")
            for cases in authorities["cases"].values():
                for sample in cases[1:]:
                    self.assertEqual(sample["status"], "rejected")
                    self.assertIn("reuses completed ReadIndex contexts", sample["reason"])
            args = [str(self.root), "--local-only"]
            for root in roots:
                args.extend(("--authority-repeat", str(root)))
            with redirect_stdout(StringIO()):
                self.assertEqual(h2.main(args), 1)

    def relabel_authority_launch(self, source, copy, salt, *, pid_delta=0, shift_trials=False):
        shutil.copytree(source, copy)
        paths = sorted(copy.glob("member-*.tsv"))
        raw = {path: [line.split("\t") for line in path.read_text(encoding="utf-8").splitlines()] for path in paths}
        contexts = {fields[2] for lines in raw.values() for fields in lines
                    if fields[1] in {"begin", "applied"}}
        replacements = {context: hashlib.sha256(f"{salt}:{context}".encode()).hexdigest()[:32] for context in contexts}
        self.assertTrue(replacements)
        for path, lines in raw.items():
            for fields in lines:
                fields[2] = replacements.get(fields[2], fields[2])
                if fields[1] == "h2_get_read_index_context":
                    fields[5] = replacements.get(fields[5], fields[5])
            path.write_text("\n".join("\t".join(fields) for fields in lines) + "\n", encoding="utf-8")
        if pid_delta or shift_trials:
            path = copy / "process-verdict.json"
            data = h2.read_json(path)
            cluster = event(data["events"], "cluster")
            cluster["pids"] = [pid + pid_delta for pid in cluster["pids"]]
            for member in cluster["members"]:
                member["pid"] += pid_delta
            if shift_trials:
                for row in data["events"]:
                    if row["event"] == "put_start":
                        row["unix_ns"] += 1
                terminals = {row["session"]: row for row in data["events"] if row["event"] == "put_result"}
                data["client_outcomes"] = [{"attempt": row, "result": terminals[row["session"]]}
                                           for row in data["events"] if row["event"] == "put_start"]
            path.write_text(json.dumps(data), encoding="utf-8")

    def test_authority_replays_with_changed_contexts_and_pids(self):
        with scratch() as path:
            roots = []
            reasons = ("reuses the process-verdict receipt", "duplicates SDK trial intervals")
            for cohort, offset in (("b", 0), ("c", 100_000)):
                root = path / cohort
                root.mkdir()
                roots.append(root)
                for name in h2.AUTHORITY_CASES:
                    self.relabel_authority_launch(self.root / name, root / name, f"{cohort}:{name}", pid_delta=offset)
            report = h2.verify_tree(self.root, repetitions=roots)
            authorities = report["authority_repetitions"]
            self.assertEqual(authorities["status"], "rejected")
            for cases in authorities["cases"].values():
                for expected, sample in zip(reasons, cases[1:], strict=True):
                    self.assertEqual(sample["status"], "rejected")
                    self.assertIn(expected, sample["reason"])

    def test_authority_repetitions_require_two_complete_genuine_cohorts(self):
        cohort_b = self.root.parent / "authority-b"
        cohort_c = self.root.parent / "authority-c"
        if not all((root / name / "process-verdict.json").is_file()
                   for root in (cohort_b, cohort_c) for name in h2.AUTHORITY_CASES):
            self.skipTest("requires both genuine authority cohorts next to the release matrix")
        with scratch() as directory:
            partial = directory / "partial"
            partial.mkdir()
            absent = h2.AUTHORITY_CASES[-1]
            for name in h2.AUTHORITY_CASES[:-1]:
                shutil.copytree(cohort_c / name, partial / name)
            for repeats in ((cohort_b,), (cohort_b, partial)):
                proof = h2.verify_tree(self.root, repetitions=repeats)
                self.assertEqual(proof["authority_repetitions"]["status"], "not_proven")
            self.relabel_authority_launch(cohort_b / absent, partial / absent, "rewritten-retry",
                                          pid_delta=120_000, shift_trials=True)
            report = h2.verify_tree(self.root, repetitions=[cohort_b, partial])
            evidence = report["authority_repetitions"]
            self.assertEqual(evidence["status"], "rejected")
            for name in h2.AUTHORITY_CASES[:-1]:
                self.assertEqual(evidence["cases"][name][-1]["status"], "verified")
            self.assertIn("reuses primary mutation or application traces", evidence["cases"][absent][-1]["reason"])


@unittest.skipUnless(EXTENSION, "set OD7_H2_TEST_EXTENSION to run semantic extension controls")
class VerifyExtensionEvidence(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(EXTENSION)
        cls.result = h2.verify_extension(cls.root)

    def check_negative(self, mutate, reason, status="rejected"):
        with scratch() as root:
            path = root / "extension"
            shutil.copytree(self.root, path)
            mutate(path)
            result = h2.check_outcome(lambda: h2.verify_extension(path))
            self.assertEqual(result["status"], status, result)
            self.assertRegex(result["reason"], reason)

    @staticmethod
    def change_ledger(path, transform):
        raw = path / "extension-events.json"
        records = h2.read_json(raw)
        transform(records)
        raw.write_text(json.dumps(records), encoding="utf-8")

    def test_extension_cannot_claim_prefix_refusal_without_primary_trace(self):
        def drop(path):
            for trace in path.glob("member-*-read-trace.tsv"):
                lines = [row for row in trace.read_text(encoding="utf-8").splitlines()
                         if "\th2_extension_journal_prefix_refused\t" not in row]
                trace.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.check_negative(drop, "missing raw stale-prefix refusal", "not_proven")

    def test_extension_prefix_refusal_rejects_one_lookup(self):
        def inject(path):
            for trace in path.glob("member-*-read-trace.tsv"):
                lines = trace.read_text(encoding="utf-8").splitlines()
                for index, row in enumerate(lines):
                    if "\th2_extension_journal_prefix_refused\t" in row:
                        refusal = row.split("\t")
                        fields = refusal[:5]
                        fields[1] = "h2_read_lookup"
                        deadline = [refusal[10], refusal[14]] if len(refusal) == 15 else [""]
                        lines.insert(index, "\t".join([*fields, *deadline]))
                        trace.write_text("\n".join(lines) + "\n", encoding="utf-8")
                        return
            self.fail("source extension lacks its stale-prefix refusal")
        self.check_negative(inject, "stale-prefix GET performed a lookup")

    def test_extension_prefix_refusal_requires_the_sdk_never_retry_status(self):
        self.check_negative(lambda path: self.change_ledger(path, lambda rows: event(rows, "stale_read_metadata").update(retry="ImmediateReplay")),
                            "stale-prefix GET response does not match the recorded request")

    def test_extension_identical_gets_are_distinct_controls_around_refusal(self):
        def cross(rows):
            gets = [row for row in rows if row["event"] == "get_ok"]
            gets[1]["session"], gets[2]["session"] = gets[2]["session"], gets[1]["session"]
        self.check_negative(lambda path: self.change_ledger(path, cross),
                            "recorded sides of the stale-prefix refusal|raw context or SDK connection")

    def test_extension_refusal_still_requires_a_live_raw_quorum_proof(self):
        def drop(path):
            session = event(h2.read_json(path / "extension-events.json"), "stale_read_metadata")["session"]
            stages = {"hc2_read_quorum", "h2_read_proof_remaining", "h2_read_remaining"}
            removed = set()
            for trace in path.glob("member-*-read-trace.tsv"):
                kept = []
                for row in trace.read_text(encoding="utf-8").splitlines():
                    fields = row.split("\t")
                    if fields[1] in stages and fields[3:5] == [str(session), "2"]:
                        removed.add(row)
                    else:
                        kept.append(row)
                trace.write_text("\n".join(kept) + "\n", encoding="utf-8")
            self.assertEqual(len(removed), 3)
            def stitch(rows):
                fields = event(rows, "stale_read_metadata")
                fields["matching_trace"] = [line for line in fields["matching_trace"] if line not in removed]
            self.change_ledger(path, stitch)
        status = "rejected" if self.result["deadline_evidence"]["status"] == "verified" else "not_proven"
        self.check_negative(drop, "missing extension hc2_read_quorum|lacks its own quorum proof", status)

    def test_extension_ttl_outcome_cannot_be_substituted(self):
        def success(rows):
            busy = next(row for row in rows if row["event"] == "result" and
                        row["value"]["Ok"]["operation"] == "get_ttl" and row["value"]["Ok"]["held"])
            busy["value"]["Ok"]["outcome"] = {"Ok": {"ttl": {"state": "persistent"}}}
            event(rows, "get_ttl")["lane_refusal_and_controls"][1] = busy["value"]["Ok"]
        self.check_negative(lambda path: self.change_ledger(path, success), "held GetTtl did not return BackendUnavailable")

    def test_extension_busy_repair_cannot_send_install(self):
        def send(rows):
            watched = event(rows, "owner_repair")["no_install"]
            command = next(row for row in rows if row["event"] == "command" and row["request"]["id"] == watched)
            copy = dict(event(rows, "install"), id=watched, target=command["target"])
            rows.insert(rows.index(command) + 1, copy)
        self.check_negative(lambda path: self.change_ledger(path, send), "unexpected Install during a refused owner repair")

    def test_extension_install_retry_requires_exact_manifest(self):
        def change(rows):
            installation = [row for row in rows if row["event"] == "install"][-1]["value"]
            installation["manifest"]["image_len"] += 1
            installation["outcome"]["receipt"]["manifest"] = installation["manifest"]
            event(rows, "owner_repair")["after"]["install"] = installation
            event(rows, "replica_install")["after"]["install"] = installation
        self.check_negative(lambda path: self.change_ledger(path, change), "did not preserve the exact previously refused manifest")

    def test_extension_reopened_journals_must_keep_all_three_ids(self):
        def drop(rows):
            reopened = event(rows, "reopened_journals")
            reopened["owner_effects"]["effects"].pop()
            reopened["replica_decisions"]["decisions"].pop()
        self.check_negative(lambda path: self.change_ledger(path, drop),
                            "missing SDK write or certified decision", "not_proven")

    def test_extension_cannot_claim_a_combined_pass_with_unbound_matrix(self):
        folder = self.root.parent
        stage = folder / "stage-receipts"
        matrix = folder / "release"
        repeats = [folder / "authority-b", folder / "authority-c"]
        if not (stage / "extension.json").is_file():
            self.skipTest("requires real integrated stage receipts")
        positive = h2.verify_stage_receipts(stage, matrix, repeats, self.root)
        self.assertIn("server_sha256", positive)
        report = h2.verify_tree(matrix, repetitions=repeats, extension_root=self.root)
        self.assertEqual(report["section_5"]["status"], "not_proven")
        self.assertIn("bound to the same recorded diagnostic binaries", " ".join(report["section_5"]["unverified"]))
        with scratch() as wrong:
            with self.assertRaisesRegex(h2.Rejected, "supplied release is outside this binary receipt bundle"):
                h2.verify_stage_receipts(stage, wrong, repeats, self.root)


@unittest.skipUnless(MONOTONIC_CASE, "set OD7_H2_TEST_MONOTONIC_CASE to a strict wait-exits case directory")
class VerifyMonotonicProcessEvidence(unittest.TestCase):
    def test_one_nanosecond_change_to_recorded_deadline_is_rejected(self):
        source = Path(MONOTONIC_CASE)
        original = h2.verify_case(h2.Case(source))
        self.assertEqual(original["deadline_evidence"]["status"], "verified")
        trial = str(original["wait_exits"]["put_session"])
        with scratch() as root:
            folder = root / source.name
            shutil.copytree(source, folder)
            changed = 0
            for path in folder.glob("member-*.tsv"):
                rows = [line.split("\t") for line in path.read_text(encoding="utf-8").splitlines()]
                for row in rows:
                    if row[1] == "h2_write_effective_deadline" and row[3] == trial:
                        row[5] = str(int(row[5]) + 1)
                        changed += 1
                path.write_text("\n".join("\t".join(row) for row in rows) + "\n", encoding="utf-8")
            self.assertEqual(changed, 1)
            parsed = h2.verify_tree(root, source.name)["cases"][source.name]
            self.assertEqual(parsed["status"], "rejected")
            self.assertIn("does not match the original monotonic deadline", parsed["reason"])


if __name__ == "__main__":
    unittest.main()
