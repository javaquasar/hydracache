from copy import deepcopy
import unittest

from flow import (
    MATCH_NS, SLICE_NS, SdkEvents, compare_ids, compare_time, depth_groups,
    matched, measurement, public, queue_rows, state, summarize,
)


def sdk(start, reply):
    return dict(start_ns=start, reply_ns=reply)


def phase():
    attempts = []
    releases = []
    reaps = []
    for ident, (slot, due, start, reply, reap, release_seq, reap_seq) in enumerate((
        (0, 0, 10, 2*SLICE_NS+50, 2*SLICE_NS+60, 0, 3),
        (0, 30, 40, SLICE_NS+100, 2*SLICE_NS+65, 1, 4),
        (1, 60, 70, 90, 100, 2, 5),
    )):
        attempts.append(dict(id=ident, owner_slot=slot, endpoint_slot=slot, scheduled_ns=due,
                             released_ns=due+2, permit_ns=due+3, worker_start_ns=due+4,
                             primary=dict(**sdk(start, reply), issue=None), done_ns=reply+2, issue=None))
        releases.append(dict(id=ident, sequence=release_seq, decision_ns=due, wake_kind="slept",
                             producer_release_ns=due+1, producer_release_mono_ns=500+due+1,
                             ticket_receive_ns=due+2))
        reaps.append(dict(id=ident, sequence=reap_seq, reaped_ns=reap))
    # Coordinator replay is chronological by sequence, so the slot-1 reap precedes the other reaps.
    reaps[0]["sequence"], reaps[1]["sequence"], reaps[2]["sequence"] = 4, 5, 3
    return dict(phase=dict(attempts=attempts, elapsed_ns=2*SLICE_NS+66, planned=3, peak_active=3,
                           first_failure_id=None), releases=releases, reaps=reaps, window_end_ns=SLICE_NS+400,
                active_at_window_end=2, passed=True, stop_reason=None,
                transport=None, request_identities=None,
                clock=dict(start_mono_ns=500, bridge_before_ns=494, bridge_after_ns=496, start_lead_ns=5))


class Queue(unittest.TestCase):
    def test_intervals_count_cutoff_once_and_net_ties(self):
        events = SdkEvents([sdk(10,20), sdk(10,10), sdk(20,30), sdk(30,40), sdk(40,40)])
        self.assertEqual(events.older_at_start(10), 0)
        self.assertEqual(events.older_at_start(20), 0)
        self.assertEqual(events.coincident_starts(10), 1)
        self.assertEqual(events.interval(0,20),
                         dict(starts=3, replies=2, surplus=1, pending_start=0, pending_end=1, peak_pending=1))
        self.assertEqual(events.interval(20,40),
                         dict(starts=2, replies=3, surplus=-1, pending_start=1, pending_end=0, peak_pending=1))

    def test_snapshots_partition_occupied_tasks(self):
        rows = [dict(id=i, permit_ns=0, worker_ns=w, start_ns=s, reply_ns=r, done_ns=d, reap_ns=50)
                for i,(w,s,r,d) in enumerate(((45,46,47,48), (35,45,46,48), (30,32,45,48),
                                              (30,32,34,48), (30,32,None,34)))]
        snapshot = state(rows, 40)
        self.assertEqual(snapshot["active"], 5)
        self.assertEqual(snapshot["max_age_sdk_pending_ns"], 8)
        self.assertEqual(set(snapshot["stages"].values()), {1})
        self.assertEqual(state(rows, 50)["active"], 0)
        self.assertEqual(state(rows, 40, {1,3})["stages"]["after_reply_before_reap"], 1)

    def test_residual_interval_and_same_request_components(self):
        source = phase()
        measured = measurement(source, 0)
        self.assertEqual([x["end_ns"] for x in measured["intervals"]], [SLICE_NS, SLICE_NS+400])
        final = measured["final_500ms"]
        self.assertEqual(final["begin_ns"], 400)
        self.assertEqual(final["slots"][0]["sdk"]["surplus"], -1)
        self.assertEqual(final["slots"][0]["after"]["stages"]["after_reply_before_reap"], 1)
        self.assertEqual(final["slots"][0]["after"]["stages"]["sdk_unanswered"], 1)
        self.assertEqual(final["slots"][0]["sdk"]["peak_pending"], 2)
        self.assertEqual(final["slots"][0]["sdk"]["max_pending_age_ns"], SLICE_NS+390)
        rank = measured["summary"]["all"]["reply_from_schedule"]["p99"]
        self.assertEqual(rank["id"], 0)
        self.assertEqual(rank["reply_from_schedule"], rank["pre_sdk_ns"] + rank["reply_from_sdk"])
        self.assertEqual(measured["observations"][1]["older_unanswered"], 1)
        self.assertEqual(measured["depth_groups"]["earlier_calls_and_positive_slice_surplus"]
                         ["all"]["reply_from_schedule"]["count"], 1)

    def test_clock_and_marks_still_fail_closed(self):
        source = phase()
        source["transport"] = {"rows": []}
        with self.assertRaisesRegex(ValueError, "request marks"):
            measurement(source, 0)
        source = phase()
        source["active_at_window_end"] = 3
        with self.assertRaisesRegex(ValueError, "reconciliation"):
            measurement(source, 0)

    def test_failure_after_owner_selection_can_omit_endpoint(self):
        source = phase()
        attempted = source["phase"]["attempts"][0]
        attempted["issue"] = {"kind": "predecessor_failed"}
        attempted["primary"] = dict(**sdk(None, None), issue=None)
        del attempted["endpoint_slot"]
        row, = queue_rows({0: attempted}, {0: source["reaps"][0]})
        self.assertEqual(row["slot"], attempted["owner_slot"])
        self.assertIsNone(row["start_ns"])

    def test_successful_rank_uses_separate_metrics(self):
        rows = [dict(id=0, block=0, slot=0, reply_from_schedule=105, reply_from_sdk=5, older_unanswered=0),
                dict(id=1, block=0, slot=1, reply_from_schedule=99, reply_from_sdk=98, older_unanswered=6)]
        self.assertEqual(summarize(rows)["all"]["reply_from_schedule"]["p99"]["id"], 0)
        self.assertEqual(summarize(rows)["all"]["reply_from_sdk"]["p99"]["id"], 1)


class Matching(unittest.TestCase):
    def test_equal_time_uses_only_full_shared_intervals(self):
        first = measurement(phase(),0)
        second = deepcopy(first)
        second["issue_end_ns"] = SLICE_NS+200
        shared = compare_time(first, second)
        self.assertEqual((shared["count"], shared["end_ns"]), (1, SLICE_NS))
        self.assertEqual(shared["full"][0]["starts"], 2)
        self.assertEqual(shared["intervals"][0]["half"][0]["pending_end"], 2)
        shorter = dict(second, issue_end_ns=SLICE_NS-1)
        self.assertIsNone(compare_time(first, shorter))

    def test_equal_time_caps_at_seven_seconds(self):
        first = measurement(phase(),0)
        intervals = [{"begin_ns": i*SLICE_NS, "end_ns": (i+1)*SLICE_NS,
                      "slots": first["intervals"][0]["slots"]} for i in range(18)]
        a = dict(first, intervals=intervals, issue_end_ns=18*SLICE_NS)
        b = dict(first, intervals=intervals, issue_end_ns=17*SLICE_NS)
        self.assertEqual((compare_time(a,b)["count"], compare_time(a,b)["end_ns"]),
                         (14, MATCH_NS))

    def test_equal_id_prefix_uses_contiguous_successes_and_route(self):
        first = measurement(phase(),0)
        second = dict(first, observations=[deepcopy(x) for x in first["observations"] if x["id"] != 1])
        self.assertEqual(compare_ids(first, second)["count"], 1)
        second["observations"][0]["slot"] = 2
        with self.assertRaisesRegex(ValueError, "route differs"):
            compare_ids(first, second)

    def test_partial_pair_does_not_create_rank_admission(self):
        block = dict(index=0, arm="A", measurement=measurement(phase(),0))
        first = dict(tag="full", rate_percent=100, order="ABBABAAB", blocks=[block], complete=False)
        second = dict(first, tag="half", rate_percent=50)
        self.assertFalse(matched(first, second)["compares_complete_trials"])
        self.assertNotIn("observations", public(first)["blocks"][0]["measurement"])
        self.assertIn("observations", first["blocks"][0]["measurement"])
        with self.assertRaisesRegex(ValueError, "one block order"):
            matched(first, dict(second, order="BAABABBA"))


if __name__ == "__main__":
    unittest.main()
