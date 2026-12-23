import copy
import unittest

import verify


def timer_fixture(mode, omit=False):
    base = 100_000_000
    ready = base - 10 if mode == "s2" else base + verify.PERIOD + 10
    rows = []

    def add(event, time, data=None):
        rows.append(dict(event=event, ns=time, data=data))

    if mode == "s2":
        add("barrier_wait", ready-10, {"point":"tick"})
        add("barrier_release", ready, {"point":"tick"})
    add("timer_origin", base+3, dict(before_ns=base, after_ns=base+2, period_ns=verify.PERIOD,
                                   gate_placement="before_timer" if mode == "s2" else "none"))
    add("timer_first_poll", base+4)
    if not omit:
        add("first_tick", base+5)
    for i in range(verify.TICKS):
        offset = i*verify.PERIOD
        add("tick_call", base+offset+6, dict(index=i, due_offset_ns=offset))
        add("tick_return", base+offset+8, dict(index=i, succeeded=True))
    add("closed", rows[-1]["ns"]+10)
    return rows, ready


class StartupAudit(unittest.TestCase):
    def test_p_can_tick_before_last_listener(self):
        rows, ready = timer_fixture("p")
        observed = verify.check_timer(rows, "p", ready, False)
        self.assertEqual((observed["calls"], observed["pre_ready_calls"]), (16,2))
        self.assertEqual(observed["max_proved_lag_ns"],4)

    def test_s2_delays_timer_until_after_barrier(self):
        rows, ready = timer_fixture("s2")
        self.assertEqual(verify.check_timer(rows,"s2",ready,False)["pre_ready_calls"],0)
        with self.assertRaisesRegex(ValueError, "before S2 release"):
            verify.check_timer(rows,"s2",ready+1,False)

    def test_omitted_witness_still_needs_all_real_ticks(self):
        rows, ready = timer_fixture("s2",omit=True)
        self.assertEqual(verify.check_timer(rows,"s2",ready,True)["returns"],16)
        with self.assertRaisesRegex(ValueError, "first-tick witness count"):
            verify.check_timer(rows,"s2",ready,False)
        rows.pop(-2)
        with self.assertRaisesRegex(ValueError, "tick call or return count"):
            verify.check_timer(rows,"s2",ready,True)

    def test_wrong_due_offset_or_return_refused(self):
        rows, ready = timer_fixture("p")
        for event, field, value in [("tick_call","due_offset_ns",-1), ("tick_return","succeeded",False)]:
            broken = copy.deepcopy(rows)
            next(r for r in broken if r["event"] == event)["data"][field] = value
            with self.assertRaisesRegex(ValueError,"incorrect tick"):
                verify.check_timer(broken,"p",ready,False)

    def test_vote_boundaries_are_strict_and_responses_excluded(self):
        rows = [dict(ns=t, event="vote_send_submit", seq=i, slot=2, data=dict(
            type=kind, term=1)) for i,(t,kind) in enumerate([
                (9,"MsgRequestPreVote"),(10,"MsgRequestVote"),(11,"MsgRequestVoteResponse")])]
        votes = verify.voting({2:rows},10,9)
        self.assertEqual(len(votes),2)
        self.assertEqual([x["before_all_ready"] for x in votes], [True,False])
        self.assertEqual([x["before_campaign"] for x in votes], [False,False])

    def test_vote_before_global_readiness_can_follow_target_readiness(self):
        ballots = [dict(ns=t,event="vote_send_submit",seq=i,slot=2,
                        data=dict(type="MsgRequestVote",term=1,to=4))
                   for i,t in enumerate((7,8,9))]
        candidates = verify.voting({2:ballots},10,12,{4:0},{0:dict(bind_begin=8,serve_polled_pending=9)})
        self.assertTrue(all(v["before_all_ready"] for v in candidates))
        self.assertEqual([v["before_target_bind"] for v in candidates],[True,False,False])
        self.assertEqual([v["before_target_ready"] for v in candidates],[True,True,False])
        self.assertEqual([v["target_slot"] for v in candidates],[0,0,0])

    def test_json_duplicate_key_refused(self):
        with self.assertRaisesRegex(ValueError,"duplicate JSON key"):
            verify.decode(b'{"slot":1,"slot":2}')

    def test_map_digest_binds_leader_and_pairs(self):
        ref = dict(roster={"identities":["a","b","c"],"ports":list(range(12))})
        owners = [dict(backup=0,primary=1)]
        expected = verify.map_digest(ref,2,owners)
        self.assertNotEqual(expected,verify.map_digest(ref,0,owners))
        self.assertNotEqual(expected,verify.map_digest(ref,2,[dict(primary=0,backup=1)]))
        self.assertEqual(expected,verify.map_digest(ref,2,[dict(primary=1,backup=0)]))

    def test_roster_order_mutation_binary_mutation_and_shortening(self):
        from experiment import cases

        rows = cases(dict(build="x",harness_sha256="b"*64,server_sha256="c"*64,overlay_sha256="d"*64))
        self.assertEqual(len(verify.check_roster(rows)),22)
        with self.assertRaisesRegex(ValueError,"invalid registered population"):
            verify.check_roster(rows[:-1])
        corrupt = copy.deepcopy(rows)
        corrupt[1]["overlay_sha256"] = "e"*64
        with self.assertRaisesRegex(ValueError,"different diagnostic binaries"):
            verify.check_roster(corrupt)
        corrupt = copy.deepcopy(rows)
        corrupt[0]["delays_ms"] = [400,0,0]
        with self.assertRaisesRegex(ValueError,"paired roster"):
            verify.check_roster(corrupt)


if __name__ == "__main__":
    unittest.main()
