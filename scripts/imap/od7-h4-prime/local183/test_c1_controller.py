"""Small rejection controls that complement the complete model matrix."""
from copy import deepcopy
from unittest import TestCase

import c1_controller as c
import c1_model as m


class PrimaryControls(TestCase):
    @classmethod
    def setUpClass(cls):
        _, cls.roster, cls.known, cls.slots = c.frozen()
        cls.first = cls.roster[0]["position"]
        cls.want = cls.known[cls.first]["block-000-warmup"]
        cls.next_phase=cls.known[cls.first]["block-000-measurement"]
        cls.settings = dict(stage="cal",quickack_variant="B",generations=[75001,75002,75003],term=1,
                        clk_tck=100,processes=[dict(role="generator",slot=None,pid=2000)]+[
                            dict(role="member",slot=i,pid=2001+i) for i in range(3)])
        cls.initial=dict(cpu=[10,20,30,40],get_calls=[1,2,3],time=10_000_000_000_000)

    def verify(self, receipt, prior=None, cpu=None):
        return c.reconcile_phase(receipt,self.want,self.settings,self.slots,c.PLAN.VALUE_DIGEST.hex(),prior,cpu)

    def test_repeated_roster_does_not_mutate_shared_input(self):
        _,_,another,_=c.frozen()
        self.assertEqual(self.known,another)
        self.assertIsNot(self.known[self.first]["block-000-warmup"],another[self.first]["block-000-warmup"])
        self.assertTrue(all("contract_sha256" not in p for rows in c.PLAN.source()[2].values() for p in rows))

    def sample(self):
        return m.fake_phase(self.settings,deepcopy(self.initial),self.want,self.slots,self.initial["time"])

    def test_numeric_cpu_and_value_with_clean_transport_absent(self):
        row=self.sample()
        row["passed"]=False
        result=self.verify(row)
        cpu=result[1]
        self.assertEqual(len(result[0]["all/schedule"]),271)
        self.assertEqual(cpu["F1"],dict(window_ticks=21,drain_ticks=6,combined_ticks=27))
        self.assertEqual(cpu["generator"],dict(window_ticks=15,drain_ticks=3,combined_ticks=18))
        self.assertIsNone(row["transport"])

    def test_counters_independent_and_reassigned_in_place(self):
        row=self.sample()
        tokens=row["c1_primary"]["after"]["get_calls"]
        tokens[0]+=1
        tokens[1]-=1
        with self.assertRaisesRegex(ValueError,"count by slot"):
            self.verify(row)
        row=self.sample()
        earlier=deepcopy(row["c1_primary"]["before"])
        earlier["get_calls"][1]-=1
        with self.assertRaisesRegex(ValueError,"interphase"):
            self.verify(row,earlier)

    def test_malformed_id_value_scope_and_callbacks(self):
        changes=[
            lambda row:row["phase"]["attempts"][1].__setitem__("id",0),
            lambda row:row["phase"]["attempts"][0].__setitem__("observed_value_sha256","0"*64),
            lambda row:row["phase"]["attempts"][0]["primary"].__setitem__("issue","timed_out"),
            lambda row:row["phase"]["attempts"][2].__setitem__("scheduled_ns",0),
            lambda row:row["phase"]["attempts"][0].__setitem__("owner_slot",0),
            lambda row:row["c1_primary"]["observations"][0].__setitem__(1,70000),
            lambda row:row["c1_primary"]["observations"][0].__setitem__(3,1),
            lambda row:row["c1_primary"]["observations"][0].__setitem__(4,1),
            lambda row:row["c1_primary"].__setitem__("phase_plan_sha256","0"*64),
            lambda row:row["c1_primary"].__setitem__("contract_sha256","0"*64),
            lambda row:row["releases"].pop(),
            lambda row:row["reaps"].pop(),
            lambda row:row["reaps"][0].__setitem__("sequence",0),
            lambda row:row.__setitem__("transport",{}),
        ]
        for change in changes:
            with self.subTest(change=change):
                row=self.sample()
                change(row)
                with self.assertRaises(ValueError):
                    self.verify(row)

    def test_generation_term_and_floor(self):
        row=self.sample()
        row["c1_primary"]["after"]["free_bytes"]=c.FLOOR
        self.verify(row)
        row["c1_primary"]["after"]["free_bytes"]=c.FLOOR-1
        with self.assertRaisesRegex(ValueError,"below 64 MiB"):
            self.verify(row)
        for field in ("generation","term"):
            with self.subTest(field=field):
                row=self.sample()
                row["c1_primary"]["after"][field]=[75004,75005,75006] if field=="generation" else 2
                with self.assertRaisesRegex(ValueError,"term or generation"):
                    self.verify(row)

    def test_cpu_cut_and_one_tick_restart(self):
        row=self.sample()
        row["resources"]["after"][2]["usage"]["Ok"]["system_ticks"]=row["resources"]["window_end"][2]["usage"]["Ok"]["system_ticks"]-1
        with self.assertRaisesRegex(ValueError,"CPU counter"):
            self.verify(row)
        row=self.sample()
        row["resources"]["after"][0]["usage"]["Ok"]["start_ticks"]+=1
        with self.assertRaisesRegex(ValueError,"process restart"):
            self.verify(row)
        row=self.sample()
        row["resources"]["window_end"].pop()
        with self.assertRaisesRegex(ValueError,"incomplete CPU"):
            self.verify(row)

    def test_two_phases_preserve_counts_with_independent_clocks(self):
        historical=deepcopy(self.initial)
        warmup=m.fake_phase(self.settings,historical,self.want,self.slots,historical["time"])
        part=self.verify(warmup)
        later=m.fake_phase(self.settings,historical,self.next_phase,self.slots,historical["time"])
        self.assertGreater(later["c1_primary"]["before"]["mono_ns"],part[4]["mono_ns"])
        c.reconcile_phase(later,self.next_phase,self.settings,self.slots,c.PLAN.VALUE_DIGEST.hex(),part[4],part[5])

    def test_historical_receipts_lack_primary_support(self):
        with self.assertRaisesRegex(ValueError,"missing c1_primary"):
            c.historical(c.prev.build.PLACEMENT)

    def test_partial_stop_never_counts_as_effect(self):
        for label in ("before_warmup","between","first_id_preparation"):
            with self.subTest(label=label):
                warm=self.sample() if label!="before_warmup" else None
                stamp=warm["c1_primary"]["after"]["mono_ns"]+2 if warm is not None else 10
                info=dict(at=label,reason="operator_stop",candidate_id=0 if label=="first_id_preparation" else None,
                          issued=0,retry=False,stop_mono_ns=stamp,
                          prepared_mono_ns=stamp-1 if label=="first_id_preparation" else None)
                row=dict(controller_stop=info,issue="operator_stop",warmup=warm,measurement=None)
                saved=c.stop_block(row,None if warm is None else self.verify(warm))
                self.assertEqual(saved,info)
                info["retry"]=True
                with self.assertRaisesRegex(ValueError,"missing durable stop"):
                    c.stop_block(row,None)
