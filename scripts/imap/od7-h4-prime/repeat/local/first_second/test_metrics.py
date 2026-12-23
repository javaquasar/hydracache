import copy
import json
from pathlib import Path
import tarfile
import unittest

from metrics import HALF_SECOND, SECOND, calculate, deadline


def recorded_phase(entries, *, origin=1_000_000_000, end=SECOND, planned=None, passed=True):
    """Entries are (slot, emission, SDK start, SDK reply); IDs follow the schedule."""
    attempts, releases, reaps, events = [], [], [], []
    for ident, (slot, emission, start, reply) in enumerate(entries):
        due = deadline(ident)
        attempts.append(dict(id=ident, owner_slot=slot, endpoint_slot=slot,
                             scheduled_ns=due, released_ns=emission, permit_ns=emission,
                             worker_start_ns=start, done_ns=reply, issue=None,
                             primary=dict(start_ns=start, reply_ns=reply, issue=None)))
        releases.append(dict(id=ident, deadline_mono_ns=origin+due,
                             producer_release_ns=emission, producer_release_mono_ns=origin+emission,
                             ticket_receive_ns=emission))
        reaps.append(dict(id=ident, reaped_ns=reply))
        events += [(emission, 0, ident, releases[-1]), (reply, 1, ident, reaps[-1])]
    depth = peak = 0
    for sequence, (_, kind, _, record) in enumerate(sorted(events)):
        record["sequence"] = sequence
        depth += 1 if kind == 0 else -1
        peak = max(depth, peak)
    return dict(passed=passed, stop_reason=None, window_end_ns=end,
                active_at_window_end=sum(emit <= end < reply for _, emit, _, reply in entries),
                clock=dict(start_mono_ns=origin, bridge_before_ns=origin-20,
                           bridge_after_ns=origin-10, start_lead_ns=15),
                timer=dict(producer_terminal="completed" if passed else "receiver_closed"),
                phase=dict(planned=planned if planned is not None else len(attempts),
                           elapsed_ns=max([end, *(r["reaped_ns"] for r in reaps)]),
                           peak_active=peak, first_failure_id=None, attempts=attempts),
                releases=releases, reaps=reaps)


def block(measurement, warmup=None):
    return dict(index=0, arm="A", passed=measurement["passed"],
                warmup=warmup, measurement=measurement)


class FirstSecondMetrics(unittest.TestCase):
    def test_event_boundaries_and_late_cohort_reply(self):
        measurement = recorded_phase([
            (0, 0, 0, HALF_SECOND),
            (1, HALF_SECOND, HALF_SECOND, SECOND),
            (1, SECOND, SECOND, SECOND + 5),
            (2, SECOND, SECOND + 1, SECOND + 2),
        ])
        result = calculate(block(measurement))["measurement"]
        first, second = result["first_second_windows"]
        self.assertEqual((first["all"]["producer_inputs"], first["all"]["starts"],
                          first["all"]["replies"], first["all"]["pending"]), (2, 2, 1, 1))
        self.assertEqual((second["all"]["producer_inputs"], second["all"]["starts"],
                          second["all"]["replies"], second["all"]["pending"]), (2, 1, 1, 1))
        self.assertEqual(first["by_slot"]["0"]["pending"], 0)
        self.assertEqual(first["by_slot"]["1"]["pending_oldest_age_ns"], 0)
        self.assertEqual(first["all"]["peak_pending"], 1)
        self.assertEqual(second["all"]["peak_pending"], 1)
        self.assertEqual(second["by_slot"]["2"]["starts"], 0)
        self.assertEqual(result["drain_ns"], 5)
        self.assertEqual(result["sdk_replies_after_window_end"], 2)
        cohort = result["cohorts"]["scheduled_lt_1s"]
        self.assertEqual((cohort["expected"], cohort["successful"], cohort["after_1s"]), (4, 4, 2))
        self.assertEqual(cohort["p99_operation"]["id"], 1)

    def test_nearest_rank_selects_the_hundredth_of_101(self):
        events = [(ident % 3, deadline(ident), deadline(ident), deadline(ident) + ident + 1)
                  for ident in range(101)]
        result = calculate(block(recorded_phase(events)))["measurement"]
        cohort = result["cohorts"]["first_1024"]
        self.assertEqual(cohort["p99_rank"], 100)
        self.assertEqual(cohort["p99_total_ns"], 100)
        self.assertEqual(cohort["p99_sdk_ns"], 100)
        self.assertEqual(cohort["p99_operation"]["id"], 99)

    def test_reverse_rows_replies_and_p99_overlap(self):
        measurement = recorded_phase([
            (0, 0, 10, SECOND + 300),
            (0, deadline(1), deadline(1), SECOND + 5),
            (0, deadline(2), deadline(2), 3_000_000),
            (1, deadline(3), deadline(3), 4_000_000),
        ])
        # ID 1 moves into SDK before ID 0, but ID 0 has the p99 end-to-end.
        measurement["phase"]["attempts"][0]["worker_start_ns"] = deadline(1) + 10
        measurement["phase"]["attempts"][0]["primary"]["start_ns"] = deadline(1) + 10
        forward = calculate(block(measurement))
        measurement["phase"]["attempts"].reverse()
        measurement["releases"].reverse()
        measurement["reaps"].reverse()
        reversed_result = calculate(block(measurement))
        self.assertEqual(reversed_result, forward)
        p99 = forward["measurement"]["cohorts"]["first_1024"]["p99_operation"]
        self.assertEqual(p99["id"], 0)
        self.assertEqual(p99["earlier_sdk_overlap"]["ids"], [1])
        self.assertEqual(p99["earlier_sdk_overlap"]["union_ns"], SECOND + 5 - deadline(1) - 10)

    def test_cutoff_keeps_observed_part_and_missing_denominators(self):
        end = HALF_SECOND - 1
        result = calculate(block(recorded_phase([(2, 0, 0, end + 1)],
                                                end=end, planned=12_288, passed=False)))["measurement"]
        first, second = result["first_second_windows"]
        self.assertFalse(first["complete"])
        self.assertEqual(first["observed_end_ns"], end)
        self.assertEqual(first["all"]["pending"], 1)
        self.assertIsNone(second["all"])
        self.assertEqual(result["half_second_windows"], [first])
        self.assertEqual(result["cohorts"]["first_1024"]["unavailable"], 1023)
        self.assertEqual(result["cohorts"]["scheduled_lt_1s"]["unavailable"], 1745)
        self.assertEqual(result["cohorts"]["scheduled_0_500ms"]["expected"], 873)
        self.assertEqual(result["cohorts"]["scheduled_500ms_1s"]["expected"], 873)
        self.assertIsNone(result["cohorts"]["first_1024"]["by_slot"]["2"]["expected"])

    def test_first_sustained_requires_same_slot_and_full_windows(self):
        measurement = recorded_phase([
            (0, 0, 0, 2*SECOND),
            (1, deadline(1), 2, 2*SECOND),
            (0, deadline(2), HALF_SECOND + 1, 2*SECOND),
            (1, deadline(3), HALF_SECOND + 2, 2*SECOND),
            (2, deadline(4), HALF_SECOND + 3, 2*SECOND),
            (2, deadline(5), SECOND + 1, 2*SECOND),
        ], end=SECOND + 5)
        # Worker time must follow the actual scheduled producer input.
        row = measurement["phase"]["attempts"][1]
        row["worker_start_ns"] = row["primary"]["start_ns"] = deadline(1) + 2
        acc = calculate(block(measurement))["measurement"]["accumulation"]
        self.assertEqual(acc["full_windows"], 2)
        self.assertEqual(acc["first_sustained"], dict(slot=0, begin_ns=0, confirmed_at_ns=SECOND))
        self.assertIsNone(acc["first_sustained_by_group"]["2"])
        self.assertEqual(acc["first_joint_follower_growth"]["with_leader_growth"]["begin_ns"],
                         HALF_SECOND)
        self.assertEqual(acc["first_joint_follower_growth"]["without_leader_growth"]["begin_ns"], 0)

    def test_warmup_gap_preserves_clock_bounds(self):
        warmup = recorded_phase([(0, 0, 0, 100)], origin=1000, end=100)
        measured = recorded_phase([(0, 50, 50, 100)], origin=1300, end=100)
        release = measured["releases"][0]
        release["ticket_receive_ns"] = 48
        p99 = calculate(block(measured, warmup))["measurement"]["cohorts"]["first_1024"]["p99_operation"]
        self.assertEqual(p99["producer_to_ticket_min_ns"], 0)
        self.assertEqual(p99["producer_to_ticket_max_ns"], 3)
        result = calculate(block(measured, warmup))
        self.assertEqual(result["warmup"]["cohorts"]["all"]["expected"], 1)
        self.assertEqual(result["warmup_to_measurement"],
                         dict(planned_gap_ns=dict(min_ns=195, max_ns=205),
                              actual_gap_ns=dict(min_ns=245, max_ns=255)))

    def test_malformed_evidence_is_rejected(self):
        clean = recorded_phase([(0, 0, 0, 15), (1, deadline(1), deadline(1), 700_000)])
        mutations = [
            ("duplicate ID", lambda w: w["phase"]["attempts"].append(w["phase"]["attempts"][0])),
            ("contiguous planned ID", lambda w: w["releases"].pop()),
            ("deadline", lambda w: w["phase"]["attempts"][1].update(scheduled_ns=1)),
            ("clock bracket", lambda w: w["clock"].update(bridge_before_ns=1)),
            ("producer timeline", lambda w: w["releases"][0].update(producer_release_mono_ns=0)),
            ("SDK timeline", lambda w: w["phase"]["attempts"][0]["primary"].update(reply_ns=20)),
            ("permit or completion", lambda w: w["reaps"].pop()),
            ("coordinator sequence", lambda w: w["reaps"][0].update(sequence=0)),
            ("queue imbalance", lambda w: w.update(active_at_window_end=1)),
            ("incomplete passing phase", lambda w: w["phase"].update(planned=3)),
            ("phase failure ID", lambda w: w["phase"].update(first_failure_id=1)),
        ]
        for message, change in mutations:
            with self.subTest(message=message):
                altered = copy.deepcopy(clean)
                change(altered)
                with self.assertRaisesRegex(ValueError, message):
                    calculate(block(altered))


class ArchiveSmoke(unittest.TestCase):
    def test_full_and_refused_archive_examples(self):
        root = Path(__file__).resolve().parents[6] / "target" / "od7-pipeline-075"
        cases = [
            (163, "u01-off-forward", 12_288, 4, 1_024, None),
            (164, "r01-full-forward", 12_288, 0, 1_024, None),
            (165, "c06-one-forward", 2_579, 658, 1_024, 2_578),
        ]
        for section, tag, observed, pending, warm, failure in cases:
            with self.subTest(tag=tag):
                path = root / f"section-{section}" / "runs" / f"{tag}.tar.gz"
                if not path.is_file():
                    self.skipTest(f"local archive unavailable for {tag}")
                with tarfile.open(path) as archive:
                    raw = json.load(archive.extractfile("evidence/block-000.json"))
                result = calculate(raw)
                measured = result["measurement"]
                self.assertEqual(result["warmup"]["cohorts"]["all"]["successful"], warm)
                self.assertEqual(measured["observed_attempts"], observed)
                self.assertEqual(measured["cutoff"]["failure_id"], failure)
                self.assertEqual(measured["first_second_windows"][1]["all"]["pending"], pending)
                attempts = raw["measurement"]["phase"]["attempts"]
                for bin_index, window in enumerate(measured["first_second_windows"]):
                    begin, end = bin_index * HALF_SECOND, (bin_index + 1) * HALF_SECOND
                    starts = [a["primary"]["start_ns"] for a in attempts if a["permit_ns"] is not None]
                    replies = [a["primary"]["reply_ns"] for a in attempts if a["permit_ns"] is not None]
                    self.assertEqual(window["all"]["starts"], sum(begin < s <= end for s in starts))
                    self.assertEqual(window["all"]["replies"], sum(begin < r <= end for r in replies))
                    self.assertEqual(window["all"]["pending"], sum(
                        s <= end < r for s, r in zip(starts, replies, strict=True)))
                if failure is not None:
                    self.assertEqual(measured["cutoff"]["failures"],
                                     [dict(id=failure, kind="in_flight_limit", slot=None, limit=1024)])
                    self.assertFalse(measured["half_second_windows"][-1]["complete"])
                    self.assertEqual(measured["cohorts"]["first_1024"]["expected"], 1024)
                    altered = copy.deepcopy(raw)
                    altered["measurement"]["phase"]["attempts"][-1]["issue"]["limit"] = 1023
                    with self.assertRaisesRegex(ValueError, "refusal at wrong queue depth"):
                        calculate(altered)


if __name__ == "__main__":
    unittest.main()
