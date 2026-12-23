import unittest

from service import classify, service, stages


def invocation(ident, slot, before, after):
    return dict(id=ident, owner_slot=slot, scheduled_ns=before-1, primary=dict(start_ns=before,reply_ns=after))


def witness():
    def row(event, stamp, fields, ctx="empty"):
        return dict(event=event, slot=0, server_mono_ns=stamp, fields=fields, context=ctx)
    key = ["75001","12"]
    return [row("hc2_dispatch", 10, key), row("index_done", 50, ["26"], "r"),
            row("h2_get_read_index_context", 55, key+["r"]), row("hc2_read_quorum", 56, key+["27"]),
            row("owner_read", 59, ["true","40","5","27"], "r"), row("hc2_dispatch_done", 60, key)]


class Costs(unittest.TestCase):
    def test_only_earlier_unanswered_calls_on_this_slot(self):
        rows = [invocation(0,0,40,52),invocation(1,1,45,95),invocation(2,0,50,69),
                invocation(3,0,50,75),invocation(4,0,52,61)]
        out, flow = classify(rows, 500_000_050)
        self.assertEqual([(x["id"],x["older_unanswered"]) for x in out], [(0,0),(2,1),(3,1),(4,2),(1,0)])
        self.assertEqual([x["left_pending"] for x in flow], [3,1,0])
        self.assertEqual([x["right_pending"] for x in flow], [0,0,0])

    def test_disjoint_intervals_cover_the_invocation(self):
        raw = stages(b"18\tbegin\tr\n41\tread_state\tr\n43\tapplied\tr\n50\tindex_done\tr\n")
        item = service(witness(),0,raw)
        self.assertEqual(item["dispatch_stages_ns"]["begin_to_state"], 23)
        self.assertEqual(sum(item["dispatch_stages_ns"].values()), 50)
        self.assertEqual(item["quorum_ns"], 27)
        raw["r"]["read_state"] = 44
        with self.assertRaises(ValueError):
            service(witness(),0,raw)

    def test_bad_origin_or_mixed_connection(self):
        rows = witness()
        rows[0]["fields"] = ["75002","12"]
        with self.assertRaises(ValueError):
            service(rows,0,{})
        with self.assertRaises(ValueError):
            stages(b"1\tbegin\tr\n2\tbegin\tr\n")


if __name__ == "__main__":
    unittest.main()
