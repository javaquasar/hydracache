import unittest

from raftpath import decode


CTX = "c9" * 16


def trace(*lines):
    return "".join("\t".join(str(value) for value in line) + "\n" for line in lines).encode()


def mark(stamp, event, *fields, context=CTX):
    return stamp, event, context, *fields


def forwarded():
    return [
        trace(mark(100, "begin", "false", 1, 2, 0, 0, 1),
              mark(105, "send_started", "MsgReadIndex", 11, 33, ""),
              mark(108, "send_cancelled", "MsgReadIndex", 11, 33, 3),
              mark(122, "read_state", 22, 7),
              mark(123, "applied", 1, 7),
              mark(124, "step", "MsgReadIndexResp", 33, 11, "true", 1, 2, 3, 0, 0),
              mark(126, "index_done", 26)),
        trace(mark(1100, "step", "MsgHeartbeat", 33, 22, "true", 1, 2, 3, 0, 0),
              mark(1104, "send_started", "MsgHeartbeatResponse", 22, 33),
              mark(1106, "send_finished", "MsgHeartbeatResponse", 22, 33, "true", 2)),
        trace(mark(510, "step", "MsgReadIndex", 11, 33, "true", 1, 2, 3, 0, 0),
              mark(511, "send_started", "MsgHeartbeat", 33, 22),
              mark(523, "send_started", "MsgReadIndexResp", 33, 11),
              mark(524, "step", "MsgHeartbeatResponse", 22, 33, "true", 1, 2, 3, 0, 0),
              mark(525, "send_finished", "MsgReadIndexResp", 33, 11, "false", 2)),
    ]


class DecoderTests(unittest.TestCase):
    def test_forwarding_same_context_and_distinct_clocks(self):
        slots, audit = decode(forwarded())
        self.assertEqual(audit["member_ids"], [11, 22, 33])
        self.assertEqual(audit["slots"][0]["complete"], 1)
        self.assertEqual(slots[0][CTX]["send_started.MsgReadIndex.2"], 105)
        self.assertEqual(slots[0][CTX]["send_cancelled.MsgReadIndex.2"], 108)
        self.assertEqual(slots[1][CTX]["step.MsgHeartbeat.2"], 1100)
        self.assertEqual(slots[2][CTX]["step.MsgReadIndex.0"], 510)
        self.assertEqual(slots[2][CTX]["send_finished.MsgReadIndexResp.0.ok"], 0)
        self.assertEqual(slots[2][CTX]["step.MsgHeartbeatResponse.1.ready_ns"], 3)
        self.assertEqual(audit["slots"][2]["unmatched"], {"send_without_terminal.MsgHeartbeat": 1})
        self.assertEqual(audit["no_begin_anywhere"], 0)

    def test_records_post_ready_inversions_and_local_inversions(self):
        raw = forwarded()
        slots, audit = decode(raw)
        self.assertEqual(slots[0][CTX]["step.MsgReadIndexResp.2"], 124)
        self.assertEqual(audit["slots"][0]["inversions"]["step.MsgReadIndexResp>read_state"], 1)
        raw[2] += trace(mark(526, "step", "MsgHeartbeatResponse", 11, 33, "true", 1, 2, 3, 0, 0))
        _, audit = decode(raw)
        self.assertEqual(audit["slots"][2]["inversions"]
                         ["step.MsgHeartbeatResponse>send_started.MsgReadIndexResp"], 1)
        raw[0] = raw[0].replace(b"123\tapplied", b"121\tapplied")
        _, audit = decode(raw)
        self.assertEqual(audit["slots"][0]["inversions"]["read_state>applied"], 1)

    def test_multiple_candidates_are_retained_without_selecting_one(self):
        raw = forwarded()
        raw[2] += trace(mark(700, "send_started", "MsgReadIndexResp", 33, 11),
                        mark(702, "send_started", "MsgReadIndexResp", 33, 11))
        slots, audit = decode(raw)
        self.assertIsNone(slots[2][CTX]["send_started.MsgReadIndexResp.0"])
        self.assertEqual(audit["repeated"], [
            dict(slot=2, ctx=CTX, event="send_started.MsgReadIndexResp.0",
                 observations=[{"ns": 523}, {"ns": 700}, {"ns": 702}])
        ])

    def test_absence_and_unsupplied_peer_mapping(self):
        raw = forwarded()
        raw[1] = b""
        slots, audit = decode(raw)
        self.assertNotIn("send_started.MsgHeartbeat.1", slots[2][CTX])
        self.assertEqual(audit["slots"][2]["events"]["unresolved_peer.send_started.MsgHeartbeat"], 1)
        slots, audit = decode(raw, member_ids=(11, 22, 33))
        self.assertIn("send_started.MsgHeartbeat.1", slots[2][CTX])
        self.assertEqual(audit["slots"][2]["unmatched"]["send_without_step.MsgHeartbeat"], 1)
        self.assertEqual(audit["slots"][2]["unmatched"]["step_without_send.MsgHeartbeatResponse"], 1)

    def test_partial_chain_excludes_comments_and_zero_context(self):
        other = "a0" * 16
        raw = [b"# mark preamble\n\n" + trace(
            mark(10, "read_state", 8, 4),
            mark(20, "index_timeout", 20, context=other),
            mark(30, "hc2_dispatch", 75001, 2, context="0" * 32),
        ), b"", b""]
        slots, audit = decode(raw)
        self.assertEqual(set(slots[0]), {CTX, other})
        self.assertEqual(audit["slots"][0]["events"]["blank_or_comment"], 2)
        self.assertEqual(audit["slots"][0]["incomplete"], 2)
        self.assertEqual(audit["slots"][0]["missing"],
                         dict(begin=2, read_state=1, applied=2, index_done=2))
        self.assertEqual(audit["no_begin_anywhere"], 2)

    def test_wrong_local_identity_and_wrong_peer_fail(self):
        raw = forwarded()
        with self.assertRaisesRegex(ValueError, "multiple traces"):
            decode([raw[0], raw[1], raw[0]])
        raw[2] += trace(mark(700, "send_started", "MsgReadIndexResp", 11, 33))
        with self.assertRaisesRegex(ValueError, "conflicting member identities"):
            decode(raw)
        raw = forwarded()
        raw[2] += trace(mark(700, "send_started", "MsgReadIndexResp", 33, 44))
        with self.assertRaisesRegex(ValueError, "non-member"):
            decode(raw)

    def test_wire_context_cannot_start_on_two_members(self):
        raw = forwarded()
        raw[1] += trace(mark(10, "begin", "false", 1, 2, 0, 0, 1))
        with self.assertRaisesRegex(ValueError, "begins on multiple slots"):
            decode(raw)

    def test_malformed_context_and_shape_report_the_line(self):
        with self.assertRaisesRegex(ValueError, "slot 0, TSV line 1: invalid TSV"):
            decode([trace(mark(100, "read_state", 1, 2, context="bad")), b"", b""])
        with self.assertRaisesRegex(ValueError, "wrong number of event fields"):
            decode([trace(mark(100, "begin", "false", 1, 2)), b"", b""])
        with self.assertRaisesRegex(ValueError, "invalid event boolean"):
            decode([trace(mark(100, "begin", "NA", 1, 2, 0, 0, 1)), b"", b""])
        with self.assertRaisesRegex(ValueError, "invalid Raft endpoints"):
            decode([trace(mark(100, "send_started", "MsgHeartbeat", 0, 11)), b"", b""])


if __name__ == "__main__":
    unittest.main()
