"""Synthetic positive and negative controls for the §179 local ACK draft."""
from copy import deepcopy
from pathlib import Path
import unittest
from unittest.mock import patch

import ack

TABLES = Path("docs/testing/imap/0.75/od7-local-178/tables")


class DraftTests(unittest.TestCase):
    def test_exact_conditional_maximum(self):
        plan = ack.draft("new-ack")
        self.assertEqual(plan["matrix_maximum"], dict(
            positions=40,blocks=280,measured=3579904,warmup=256600))
        self.assertFalse(plan["runnable"] or plan["authorization"] or plan["qualification"])
        positions = plan["sequence"]
        self.assertEqual(len({p["key"] for p in positions}),40)
        self.assertTrue(all(p["status"]=="unissued" and p["payload_bytes"]==128 for p in positions))
        existing=set()
        for p in positions:
            self.assertTrue(set(p["prereqs"])<=existing)
            existing.add(p["key"])
        for t,order in enumerate(ack.ORDERS,1):
            pairs = [p for p in positions if p["stage"]=="PI-full" and p["traversal"]==t]
            self.assertEqual(len(pairs),10)
            cells=ack.CELLS if t==1 else ack.CELLS[::-1]
            profiles=["P","I"] if t==1 else ["I","P"]
            self.assertEqual([p["cell"] for p in pairs[::2]],list(cells))
            for a,b in zip(pairs[::2],pairs[1::2],strict=True):
                self.assertEqual((a["cell"],a["order"],b["order"]),(b["cell"],order,order))
                self.assertEqual([a["profile"],b["profile"]],profiles)
                self.assertEqual(a["marking"],dict(warmup=False,A=False,B=True,sensors="both"))

    def test_scope_and_space(self):
        for invalid in ("", "x/y", "../old", "OD-7"):
            with self.assertRaises(ValueError):
                ack.draft(invalid)
        free=5*1024*ack.MIB
        args=(ack.MIB,ack.MIB,ack.MIB,free,free,free)
        r=ack.space("C1",*args)
        self.assertTrue(r["passed"])
        self.assertEqual(r["projected_export_bytes"],32*ack.MIB)
        self.assertEqual(r["required_persistent_bytes"],384*ack.MIB)
        self.assertFalse(ack.space("C1",*args[:-2],r["required_persistent_bytes"]-1,free)["passed"])
        self.assertFalse(ack.space("C1",64*ack.MIB,*args[1:])["passed"])

    def test_neutrality_integers_and_fixed_p_baseline(self):
        def stats(value,ticks=250):
            return dict(n=49152,window="before-to-after",p99=dict.fromkeys(ack.METRICS,value),
                        ticks=dict.fromkeys(("generator","F0","F1","L2"),ticks))
        self.assertTrue(ack.neutral(stats(100),stats(105))["passed"])
        self.assertFalse(ack.neutral(stats(100),stats(106))["passed"])
        p={"A":stats(100),"B":stats(100)}
        i={"A":stats(106),"B":stats(106)}
        r=ack.mirror(p,i)
        self.assertTrue(r["P_marking"]["passed"] and r["I_marking"]["passed"])
        self.assertFalse(r["A"]["passed"] or r["B"]["passed"])
        # Exact CPU equality at a=400, b=409.6 is between integer ticks.
        b=stats(100,102)
        a=stats(100,100)
        b["ticks"]["generator"]+=1
        self.assertTrue(ack.neutral(a,b)["passed"])
        b["ticks"]["generator"]+=1
        self.assertFalse(ack.neutral(a,b)["passed"])
        with self.assertRaises(ValueError):
            ack.neutral(a,dict(b,window="before-to-window-end"))
        with self.assertRaises(ValueError):
            ack.neutral(stats(100),dict(stats(100),n=2048))

    def test_historical_E_remains_out_and_B_passes(self):
        r=ack.historical(TABLES)
        self.assertEqual(r["E_linux"]["marking_p99_per_traversal"],[4,3])
        self.assertFalse(r["E_linux"]["admitted"] or r["authority"] or r["old_rows_reopened"])
        self.assertEqual([(t["strict"],t["potentially_strict"]) for t in r["B_linux"]["tails"]],
                         [(467,6),(469,4)])
        modified=(TABLES/"facts.json").read_bytes()+b"\n"
        with patch.object(Path,"read_bytes",return_value=modified):
            with self.assertRaises(ValueError):
                ack.historical(TABLES)


class WitnessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rows,cls.b=ack.example_linux("B")
        _,cls.e=ack.example_linux("E")

    def test_linux_full_tail_and_thresholds(self):
        ok=ack.linux_arm(self.rows,self.b,"B",ack.ORDERS[0])
        self.assertTrue(ok["passed"])
        self.assertEqual((ok["rank"],ok["tail_size"],ok["strict"]),(48661,491,467))
        keys=[k for k,q in self.b.items() if q.get("relation")=="full"]
        low=dict(self.e)
        low.update({k:self.b[k] for k in keys[:24]})
        self.assertFalse(ack.linux_arm(self.rows,low,"B",ack.ORDERS[0])["passed"])
        self.assertTrue(ack.linux_arm(self.rows,low,"E",ack.ORDERS[0])["passed"])
        low[keys[24]] = self.b[keys[24]]
        self.assertFalse(ack.linux_arm(self.rows,low,"E",ack.ORDERS[0])["passed"])

    def test_e_requires_control_slopes_as_well_as_marked_slopes(self):
        indices={1:0,2:3,4:5,7:6}
        controls=[dict(r,block=indices[r["block"]],reply=r["reply"]+900000*(r["k"] or 0))
                  for r in self.rows]
        result=ack.linux_position(controls,self.rows,self.e,"E",ack.ORDERS[0])
        self.assertTrue(result["marked_slopes"]["all"]["passed"])
        self.assertFalse(result["control_slopes"]["all"]["passed"] or result["passed"])

    def test_missing_and_repeated_linux_id_rejected(self):
        for rows,witness in ((self.rows[:-1],self.b),(self.rows[:-1]+[self.rows[0]],self.b),
                             (self.rows,dict(list(self.b.items())[:-1]))):
            with self.assertRaises(ValueError):
                ack.linux_arm(rows,witness,"B",ack.ORDERS[0])

    def test_linux_touching_clock_and_partial_range(self):
        record=next((k,q) for k,q in self.b.items() if q.get("relation")=="full")
        (block,idx),w=record
        native={(r["block"],r["id"]):r for r in self.rows}
        row=native[block,idx]
        next_row=native[block,w["successor_id"]]
        self.assertEqual(ack.linux_class(row,next_row,w),"strict")
        self.assertEqual(ack.linux_class(row,next_row,dict(w,carrier_range=[95,100])),"potentially_strict")
        self.assertEqual(ack.linux_class(row,dict(next_row,generation=99),w),"potentially_strict")
        touching=dict(w["clock"],ack=w["clock"]["reply_tx"])
        self.assertEqual(ack.linux_class(row,next_row,dict(w,clock=touching)),"potentially_strict")
        hi=w["clock"]["ack"][1]
        with self.assertRaises(ValueError):
            ack.linux_class(row,next_row,dict(w,clock=dict(w["clock"],ack=[hi-10001,hi])))

    def test_linux_successor_tx_follows_poll_and_has_an_ordered_packet(self):
        (block,idx),w=next((k,q) for k,q in self.b.items() if q.get("relation")=="full")
        native={(r["block"],r["id"]):r for r in self.rows}
        row=native[block,idx]
        following=native[block,w["successor_id"]]
        poll=following["poll_ns"]
        ack_clock=w["clock"]["ack"]
        for tx in ([poll-2,poll-1],[poll-1,poll],[poll,poll+1],
                   [ack_clock[0]-1,ack_clock[1]],[ack_clock[0]-1,ack_clock[1]+1],ack_clock):
            clock=dict(w["clock"],successor_tx=tx)
            self.assertEqual(ack.linux_class(row,following,dict(w,clock=clock)),"potentially_strict")
        shared=dict(w,clock=dict(w["clock"],successor_tx=ack_clock),successor_tx_packet=5,ack_packet=5)
        self.assertEqual(ack.linux_class(row,following,shared),"strict")
        self.assertEqual(ack.linux_class(row,following,dict(shared,ack_packet=6)),"potentially_strict")

    def test_c1_false_positive_and_boundary(self):
        records,roster,receipt=ack.example_c1("B")
        ok=ack.c1_arm(records,roster,"B",1,receipt)
        self.assertTrue(ok["passed"])
        self.assertEqual(len(ok["positive_controls"]),12)
        for rec in records:
            if rec["link"]:
                rec["link"]["clock"]["ack"]=[25_000_010]*2
        self.assertFalse(ack.c1_arm(records,roster,"B",1,receipt)["passed"])
        for rec in records:
            if rec["link"]:
                rec["link"]["clock"]["ack"]=[25_000_011]*2
        self.assertFalse(ack.c1_arm(records,roster,"B",1,receipt)["passed"])

    def test_c1_b_rejects_ack_before_write_or_standalone_read(self):
        records,roster,receipt=ack.example_c1("B")
        for value in (0,10,99,100):
            modified=deepcopy(records)
            for row in modified:
                if row["link"]:
                    row["link"]["clock"]["ack"]=[value,value]
            result=ack.c1_arm(modified,roster,"B",1,receipt)
            self.assertFalse(result["passed"])
            self.assertEqual(result["positive_controls"],[])
        for record in records:
            if record["link"]:
                clock=record["link"]["clock"]
                clock["ack"]=[101,101]
                clock["write"]=[102,102]
                clock["reply_tx"]=[25_000_102]*2
        self.assertFalse(ack.c1_arm(records,roster,"B",1,receipt)["passed"])

    def test_c1_one_call_for_multiple_complete_frames(self):
        ok,roster,receipt=ack.example_c1("E",2)
        r=ack.c1_arm(ok,roster,"E",2,receipt)
        self.assertEqual((r["eligible"],r["successful_calls"],r["unresolved"]),(12,12,0))
        duplicated=deepcopy(ok)
        duplicated[0]["calls"]*=2
        self.assertFalse(ack.c1_arm(duplicated,roster,"E",2,receipt)["passed"])
        for layout in ("mixed","split"):
            false_positive=deepcopy(ok)
            false_positive[0]["layout"]=layout
            with self.assertRaises(ValueError):
                ack.c1_arm(false_positive,roster,"E",2,receipt)

    def test_c1_orphan_missing_unresolved_and_overlapping_threshold(self):
        ok,roster,receipt=ack.example_c1("D")
        self.assertTrue(ack.c1_arm(ok,roster,"D",1,receipt)["passed"])
        for records,observer in ((ok[:-1],receipt),(ok+[ok[0]],receipt),
                                 (ok,dict(receipt,capture_gaps=1)),(ok,dict(receipt,leader_slot=1))):
            with self.assertRaises(ValueError):
                ack.c1_arm(records,roster,"D",1,observer)
        bad=deepcopy(ok)
        bad[0]["link"]["clock"]["reply_tx"]=[25_000_009,25_000_011]
        self.assertFalse(ack.c1_arm(bad,roster,"D",1,receipt)["passed"])
        bad[0]["link"]["clock"]["reply_tx"]=[25_000_010]*2
        result=ack.c1_arm(bad,roster,"D",1,receipt)
        self.assertEqual(result["linked_pauses"],1)
        self.assertFalse(result["passed"])

    def test_c1_call_must_follow_the_observed_read(self):
        ok,roster,receipt=ack.example_c1("E")
        for value in (99,100):
            modified=deepcopy(ok)
            modified[0]["calls"][0]["clock"]=[value,value]
            self.assertFalse(ack.c1_arm(modified,roster,"E",1,receipt)["passed"])

    def test_c1_eligible_floor_and_count_is_per_read(self):
        ok,roster,receipt=ack.example_c1("E")
        for idx,r in enumerate(ok):
            if idx<6:
                ok[idx]=dict(r,frames=[0],reported_eligible=False,calls=[],link=None)
        r=ack.c1_arm(ok,roster,"E",1,receipt)
        self.assertEqual((r["eligible"],r["successful_calls"]),(9,9))
        self.assertFalse(r["passed"])

    def test_compact_rejects_bad_record_shapes(self):
        payload=ack.compact(("a","b"),[{"a":1,"b":2}])
        self.assertEqual(ack.unpack(payload,("a","b"),1),[{"a":1,"b":2}])
        for bad,keys,count in [(payload,("b","a"),1),(payload,("a","b"),2),
                               (b'["a","b"]\n[1]\n',("a","b"),1)]:
            with self.assertRaises(ValueError):
                ack.unpack(bad,keys,count)


    def test_owner_cycle_and_connection_are_pinned(self):
        import c1
        planner=c1.frozen_planner()
        placement,ports,leader=planner.reference_placement(planner.REFERENCE)
        slots,_=planner.original_workload(placement,ports)
        self.assertEqual((leader,planner.MAP),(2,ack.MAP))
        self.assertEqual([x["owner"] for x in slots],[ack.OWNERS[i%271] for i in range(12288)])
        first=self.rows[0]
        for patch_row in (dict(generation=first["generation"]+1),
                          dict(slot=(first["slot"]+1)%3),dict(id=False),dict(k=float(first["k"]))):
            with self.assertRaises(ValueError):
                ack.linux_roster([dict(first,**patch_row)]+self.rows[1:],ack.ORDERS[0],"B")
        for field in ("capture_gaps","tech_ok","leader_slot"):
            reads,roster,scope=ack.example_c1("B")
            scope[field]=float(scope[field])
            with self.assertRaises(ValueError):
                ack.c1_arm(reads,roster,"B",1,scope)
        reads,roster,scope=ack.example_c1("E")
        reads[2]["link"]["op"]=reads[0]["link"]["op"]
        with self.assertRaises(ValueError):
            ack.c1_arm(reads,roster,"E",1,scope)
        reads,roster,scope=ack.example_c1("E")
        roster[0]["generation"]+=1
        for read in reads[:2]:
            read["key"][2]+=1
        with self.assertRaises(ValueError):
            ack.c1_arm(reads,roster,"E",1,scope)

    def test_tied_successor_cannot_make_strict_or_terminal(self):
        rows=[r.copy() for r in self.rows]
        (block,idx),proof=next((k,q) for k,q in self.b.items() if q.get("relation")=="full")
        x,y,z=[r for r in rows if r["block"]==block and r["id"]>=idx and
               r["slot"]==ack.OWNERS[idx%271]][:3]
        self.assertEqual(y["id"], proof["successor_id"])
        z.update(scheduled=y["scheduled"],poll_ns=y["poll_ns"])
        actual,_=ack.linux_roster(rows,ack.ORDERS[0],"B")
        for r in (x,y,z):
            nxt=actual[block,r["id"]]
            self.assertTrue(nxt["ambiguous"])
            self.assertEqual(ack.linux_class(r,nxt,proof),"potentially_strict")
        self.assertLess(ack.linux_arm(rows,self.b,"B",ack.ORDERS[0])["strict"],467)

    def test_both_arms_require_combined_cpu_and_registered_ticks(self):
        stats=dict(n=49152,window="before-to-after",p99=dict.fromkeys(ack.METRICS,100),
                   ticks=dict.fromkeys(("generator","F0","F1","L2"),250))
        for bad in (dict(stats,window="before-to-window-end"),dict(stats,ticks_per_second=250)):
            with self.assertRaises(ValueError):
                ack.neutral(bad,bad)


if __name__=="__main__":
    unittest.main(verbosity=2)
