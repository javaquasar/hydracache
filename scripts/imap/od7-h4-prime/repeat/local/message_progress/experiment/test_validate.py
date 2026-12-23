from copy import deepcopy
from hashlib import sha256
import unittest

from validate import EvidenceError, analyze, load, union


OLD, TRIGGER = "a"*32, "b"*32


def digest(s):
    return sha256(s.encode("ascii")).hexdigest()


def fixture():
    pairs = []
    for kind in ("off_off","observer"):
        for i in range(4):
            tag = f"{kind}-{i}"
            profile = {k:digest(k) for k in ("binary","placement","parameters","base_marks")}
            profile["plan"] = digest("plan-"+str(i))
            a, b = [dict(id=tag+"-"+arm, profile=profile, capture="off",
                         p99={x:1000 for x in ("all_schedule","all_sdk","f0_schedule","f0_sdk",
                                               "f1_schedule","f1_sdk")},
                         measured=49152, completed=49152, failed=0, cpu_hz=100,
                         cpu={x:800 for x in ("generator","f0","f1","leader")},
                         evidence_sha256=digest(tag+"-"+arm)) for arm in "ab"]
            if kind == "observer":
                b["capture"] = "on"
            pairs.append(dict(id=tag, kind=kind, blocks_per_arm=4,
                              order="ABBABAAB" if i%2 else "BAABABBA", a=a, b=b))

    serial = [0]*3
    def point(slot, t):
        serial[slot] += 1
        return dict(slot=slot, seq=serial[slot], ns=slot*100+t)
    def task(slot, ident, spawn, first_poll):
        return dict(task=ident, schedule=point(slot,spawn), poll=point(slot,first_poll))
    def wait(slot, ident, assoc, pending, wake, poll):
        return dict(task=ident, association=assoc, pending=point(slot,pending),
                    wake=point(slot,wake), poll=point(slot,poll))
    initial = dict(id=1, context=OLD, src=0, dst=2, term=3, wire_term=0, attempt=1,
                   route="direct", kind="MsgReadIndex", ready=point(0,10),
                   peer_task=task(0,"initial",12,15), send_start=point(0,16), http_submit=point(0,20),
                   http_poll=point(0,22), writer=point(0,24), envelope=point(2,40),
                   step_start=point(2,44), http_end=point(0,60),result="received",
                   waits=[wait(0,"1er","owned",24,26,32),wait(0,"1ew","owned",23,28,35),
                          wait(0,"1ed","shared",24,25,37)])
    ack = dict(ack_seq=41, context=TRIGGER, source=1, leader=2, read_term=3, proof_index=9, step=point(2,100))
    reply = dict(id=2, context=OLD, src=2, dst=0, term=3, wire_term=3, attempt=1,
                 ack_seq=41, route="queued", kind="MsgReadIndexResp", ready=point(2,102),
                 enqueue=point(2,104), dequeue=point(2,125), queue_depth=3, batch_task=task(2,"ready-1",130,140),
                 peer_task=task(2,"peer-1",145,150), send_start=point(2,153), http_submit=point(2,157),
                 http_poll=point(2,159), envelope=point(0,170), http_end=point(2,200), result="received", waits=[])
    heartbeat_ack = dict(id=3,context=TRIGGER,src=1,dst=2,term=3,wire_term=3,attempt=1,
                         ack_seq=41,route="queued",kind="MsgHeartbeatResponse",ready=point(1,60),
                         enqueue=point(1,61),dequeue=point(1,62),queue_depth=2,
                         batch_task=task(1,"ack-batch",63,66),
                         peer_task=task(1,"ack",67,71),send_start=point(1,72),http_submit=point(1,75),
                         http_poll=point(1,76),envelope=point(2,94),result="received",waits=[])
    retry = dict(id=4,context=OLD,src=0,dst=2,term=3,wire_term=0,attempt=2,retry_of=1,
                 route="direct",kind="MsgReadIndex",ready=point(0,65),peer_task=task(0,"retry",66,67),
                 send_start=point(0,68),http_submit=point(0,69),http_poll=point(0,70),
                 http_end=point(0,71),result="failed",waits=[])
    repeat = dict(id=5,context=TRIGGER,src=1,dst=2,term=3,wire_term=3,attempt=1,
                  route="queued",kind="MsgHeartbeatResponse",ready=point(1,97),
                  enqueue=point(1,98),dequeue=point(1,99),queue_depth=1,
                  batch_task=task(1,"later-batch",100,101),peer_task=task(1,"later",102,103),
                  send_start=point(1,104),http_submit=point(1,105),http_poll=point(1,106),
                  envelope=point(2,108),result="received",waits=[])
    paths = [dict(context=c, role=r, owner=s, generation=4+s, correlation=12+s,read_term=3,order=o,
                  proof_index=9,ack_seq=41) for c,r,s,o in [(OLD,"owner",0,3),(TRIGGER,"trigger",1,4)]]
    paths[0]["forward_msg_id"] = 1
    clocks = [dict(slot=s,pid=s+1,instance=f"server-{s}",domain="common",offset_lo=-s*100-1,
                   offset_hi=-s*100+1,first_ns=s*100,last_ns=s*100+1000,receipt_count=serial[s],dropped=0)
              for s in range(3)]
    before = dict(context=OLD,ready_ns=171,resumed_ns=181,epoch=4,slot=0,read_term=3,ack_seq=41,
                  response_msg_id=2)
    block = dict(id=23,capture_id="observer-0-b",epoch=4,term=3,leader=2,clocks=clocks,acks=[ack],paths=paths,
                 proofs=[before], expected_messages=[1,2,3,4,5],messages=[initial,reply,heartbeat_ack,retry,repeat])
    return dict(version=1,synthetic=True,controls=pairs,blocks=[block])


class ExperimentValidation(unittest.TestCase):
    def setUp(self):
        self.data = fixture()
        self.block = self.data["blocks"][0]
        self.request, self.response, self.ack, self.retry, self.repeat = self.block["messages"]

    def fail_with(self, word):
        with self.assertRaisesRegex(EvidenceError, word):
            analyze(self.data)

    def test_components_and_nested_waits(self):
        result = analyze(self.data)
        self.assertTrue(result["observer_gate"])
        self.assertTrue(result["synthetic"])
        self.assertFalse(result["qualification"])
        b = result["blocks"][0]
        one,two,three,four,_ = b["message_intervals"]
        self.assertEqual(one["http_submit_to_envelope_ns"],[18,22])
        self.assertEqual(one["http_poll_to_envelope_ns"],[16,20])
        self.assertEqual(one["http_writer_to_envelope_ns"],[14,18])
        self.assertEqual(one["http_wake_poll_union_ns"],9)
        self.assertEqual(one["http_residual_ns"],31)
        self.assertEqual(one["shared_waits"],1)
        self.assertEqual(two["scheduled_ready_ns"],15)
        self.assertEqual(two["queued_ns"],21)
        self.assertEqual(two["batch_first_poll_ns"],10)
        self.assertEqual(two["peer_first_poll_ns"],5)
        self.assertEqual(two["local_ready_submit_ns"],55)
        self.assertIsNone(three["local_application_http_ns"])
        self.assertIsNone(four["http_submit_to_envelope_ns"])
        self.assertEqual(b["advanced_older"],1)
        self.assertEqual(b["notify_to_resume_ns"][OLD],10)
        self.assertEqual(b["missing_ack_http"],[])

    def test_short_control_cannot_pass_even_with_matched_counts(self):
        pair = self.data["controls"][-1]
        for arm in ("a","b"):
            pair[arm]["measured"] = pair[arm]["completed"] = 1
        outcome = analyze(self.data)
        self.assertFalse(outcome["observer_gate"])
        row, = [v for v in outcome["controls"] if v["id"] == pair["id"]]
        self.assertFalse(row["outcome_ok"])
        self.assertEqual(row["expected_per_arm"],49_152)

    def test_poll_cannot_follow_received_envelope_within_clock_bounds(self):
        self.response["http_poll"]["ns"] = 390
        self.fail_with("HTTP first poll to envelope: impossible")

    def test_precisely_linked_forward_cannot_step_after_decisive_ack(self):
        self.request["step_start"]["ns"] = 310
        self.fail_with("accepted forward step to decisive ACK: impossible")

    def test_proof_cannot_precede_bound_response(self):
        self.block["proofs"][0].update(ready_ns=5,resumed_ns=6)
        self.fail_with("proof notification before response")

    def test_leader_proof_follows_decisive_ack(self):
        self.block["paths"][1].update(owner=2,role="owner")
        proof = dict(context=TRIGGER,epoch=4,slot=2,read_term=3,ack_seq=41,ready_ns=201,resumed_ns=202)
        self.block["proofs"].append(proof)
        self.fail_with("leader proof notification before decisive ACK")
        proof.update(ready_ns=301,resumed_ns=302)
        self.assertEqual(analyze(self.data)["blocks"][0]["notify_to_resume_ns"][TRIGGER],1)

    def test_proof_requires_an_exact_association(self):
        self.block["proofs"][0].pop("response_msg_id")
        outcome = analyze(self.data)["blocks"][0]
        self.assertIn(dict(context=OLD,edge="proof_receive",reason="no_exact_link"),
                      outcome["unresolved_edges"])

    def test_proof_refuses_wrong_response_id(self):
        self.block["proofs"][0]["response_msg_id"] = 5
        self.fail_with("proof message identity")

    def test_bound_response_cannot_precede_ack(self):
        self.response["ready"]["ns"] = 293
        self.fail_with("response prepared before decisive ACK")

    def test_contextual_ack_requires_queued_delivery(self):
        self.ack["route"] = "direct"
        self.fail_with("contextual heartbeat response route")

    def test_late_unbound_forward_repeat_remains_valid(self):
        self.retry["result"] = "received"
        for stage, time in (("envelope",340),("step_start",350)):
            self.block["clocks"][2]["receipt_count"] += 1
            self.retry[stage] = dict(slot=2,seq=self.block["clocks"][2]["receipt_count"],ns=time)
        values = analyze(self.data)["blocks"][0]["message_intervals"]
        self.assertEqual(values[3]["envelope_to_raft_step_ns"],10)

    def test_union_with_nested_and_adjacent(self):
        self.assertEqual(union([(2,9),(3,7),(8,12),(12,14),(20,21)]),13)

    def test_distinct_clock_domains_and_rejected_clock(self):
        self.block["clocks"][2]["domain"] = "other"
        v = analyze(self.data)["blocks"][0]["message_intervals"][0]
        self.assertIsNone(v["http_submit_to_envelope_ns"])
        self.assertEqual(v["uncertainty"],"missing_clock_bridge")
        self.block["clocks"][2].update(domain="common",offset_lo=-400,offset_hi=-399)
        self.fail_with("causal order")

    def test_dropped_receipt(self):
        self.block["clocks"][2]["dropped"] = 1
        self.fail_with("dropped")

    def test_missing_inventory_entry(self):
        self.block["messages"].pop()
        self.fail_with("message inventory")

    def test_missing_point(self):
        self.request.pop("writer")
        self.fail_with("point inventory")

    def test_duplicate_sequence(self):
        self.request["http_poll"]["seq"] = self.request["send_start"]["seq"]
        self.fail_with("duplicated")

    def test_duplicate_message(self):
        self.block["messages"].append(deepcopy(self.repeat))
        self.fail_with("duplicate message")

    def test_duplicate_ack_event(self):
        self.block["acks"].append(deepcopy(self.block["acks"][0]))
        self.fail_with("duplicate ACK")

    def test_repeat_is_not_decisive(self):
        self.repeat["ack_seq"] = 41
        self.fail_with("ambiguous decisive ACK")

    def test_sender_cancellation_preserves_seen_receive(self):
        self.request["result"] = "cancelled"
        self.ack["result"] = "cancelled"
        row = analyze(self.data)["blocks"][0]["message_intervals"][0]
        self.assertEqual(row["result"], "cancelled")
        self.assertEqual(row["http_submit_to_envelope_ns"], [18, 22])

    def test_foreign_context(self):
        self.response["context"] = "c"*32
        self.fail_with("message context")

    def test_foreign_ack_term_or_proof_order(self):
        self.block["paths"][0]["order"] = 9
        self.fail_with("foreign to this")
        self.block["paths"][0]["order"] = 3
        self.block["acks"][0]["read_term"] = 4
        self.fail_with("term mismatch")

    def test_wake_earlier_than_pending(self):
        self.request["waits"][0]["wake"]["ns"] = 22
        self.fail_with("incompatible same-task")

    def test_reject_confounded_control(self):
        self.data["controls"][-1]["b"]["profile"] = dict(self.data["controls"][-1]["b"]["profile"],
                                                        placement=digest("changed"))
        self.fail_with("profiles differ")

    def test_off_off_and_off_on_stops_are_independent(self):
        self.data["controls"][0]["b"]["p99"]["f0_schedule"] = 1051
        self.data["controls"][5]["b"]["cpu"]["leader"] += 640
        result = analyze(self.data)
        self.assertFalse(result["observer_gate"])
        failures = [v for v in result["controls"] if not v["passed"]]
        self.assertEqual(failures[0]["failed_p99"],["f0_schedule"])
        self.assertFalse(failures[1]["cpu_ok"])
        self.assertEqual(failures[1]["rounding_ticks"],32)

    def test_mirrored_order(self):
        self.data["controls"][0]["order"] = "ABBABAAB"
        self.fail_with("mirrored order")

    def test_json_duplicate(self):
        with self.assertRaisesRegex(EvidenceError, "duplicate JSON member"):
            load(b'{"version":1,"version":1}')

    def test_retry_needs_original_identity(self):
        self.retry["retry_of"] = 5
        self.fail_with("retry identity")


if __name__ == "__main__":
    unittest.main()
