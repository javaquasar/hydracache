"""Local arithmetic, normalized close receipts, and corruption controls. No issue."""
from copy import deepcopy
from unittest import TestCase
import archive_check as check
import p_protocol as p


def close_frames(index, label):
    members = [dict(pid=300+i,role="member" if i else "generator",slot=i-1 if i else None)
               for i in range(4)]
    def snapshot(at):
        return [dict(process=q,usage={"Ok":dict(start_ticks=900+j,user_ticks=20+at*j,system_ticks=1+at)},
                     read_begin_mono_ns=500*index+10*at+j,read_end_mono_ns=500*index+10*at+j+1)
                for j,q in enumerate(members)]
    marked = label=="B"
    records = [dict(dropped=0,total_file_bytes=450*index,written=90 if marked else 0)
               for _ in range(3)]
    gate = dict(epoch=2*index+1,receipts=records,errors=[])
    if not marked:
        gate.update(unchanged=True,expected_total_file_bytes=[450*index]*3)
    block = dict(index=index,arm=label,marked=marked,passed=True,server_marks=gate if marked else None,
                 server_off=None if marked else {"Ok":gate},
                 measurement=dict(passed=True,resources=dict(after=snapshot(1))))
    log = dict(block=index,label=label,marked=marked,before=snapshot(2),after=snapshot(3))
    return dict(processes=members,clk_tck=100), block, log


def receipt(row, reg):
    def arm(p99,ticks):
        return dict(n=row["n_each_arm"],p99=dict.fromkeys(p.ack.METRICS,p99),
                    ticks=dict(zip(p.CPU,(100,100,100,ticks))),ticks_per_second=100,
                    frequency_by_process=dict.fromkeys(p.CPU,100),window="before-to-after")
    return dict(build=reg["build"],key=row["key"],owner_map=p.ack.MAP,leader=2,
                completed=True,technical=True,joined=row["n_each_arm"],
                free=dict(local=2048*p.MIB,persistent=384*p.MIB,temp=1536*p.MIB),
                arms={"A":arm(1000,92),"B":arm(1050,100)},
                close=[p.normalize_close(*close_frames(i,label)) for i,label in enumerate(row["order"])])


class ProtocolTests(TestCase):
    def setUp(self):
        plan = p.draft()
        self.reg = dict(build="e"*64,controls=plan["control"],positions=plan["sequence"])
        self.rows = self.reg["positions"]
        self.shorts = [dict(build=self.reg["build"],key=r["key"],completed=True,technical=True,
                        blocks=4,joined=2048,peak=dict(raw=p.MIB,temp=p.MIB,persistent=p.MIB))
                       for r in self.rows[:5]]

    def test_history_and_pipeline(self):
        historic, volumes = p.history()
        self.assertEqual(len(volumes),5)
        self.assertEqual([x["old_p99_pass"] for x in historic],[4,3,6,6,6,5,6,6,4,6])
        self.assertFalse(any(x["new_admission"] for x in historic))
        self.assertEqual(len(self.rows),40)
        self.assertEqual([r["cell"]for r in self.rows[5:10]],list(p.CELLS))
        self.assertEqual([r["cell"]for r in self.rows[10:15]],list(reversed(p.CELLS)))
        self.assertTrue(all(x["status"]=="unissued" for x in self.rows))

    def test_each_cell_isolated_and_both_traversals_required(self):
        for cell in p.CELLS:
            pair=[r for r in self.rows if r["cell"]==cell and r["stage"]=="P-full"]
            actual = [p.full(r,receipt(r,self.reg),self.shorts,self.reg) for r in pair]
            self.assertTrue(p.eligible_for_short_i(self.rows,cell,actual))
            for bad in (actual[:1],actual[::-1],actual[1:]*2):
                self.assertFalse(p.eligible_for_short_i(self.rows,cell,bad))
            for label in p.ack.METRICS:
                altered=receipt(pair[0],self.reg)
                altered["arms"]["B"]["p99"][label]=1051
                first=p.full(pair[0],altered,self.shorts,self.reg)
                self.assertFalse(p.eligible_for_short_i(self.rows,cell,[first,actual[1]]))

    def test_cpu_32_tick_allowance_and_explicit_frequency(self):
        arms=receipt(self.rows[5],self.reg)["arms"]
        self.assertTrue(p.compare(arms,"Linux")["cpu"])
        arms["B"]["ticks"]["F1"]+=1
        self.assertFalse(p.compare(arms,"Linux")["cpu"])
        arms["A"]["frequency_by_process"].pop("F0")
        with self.assertRaises(ValueError):
            p.compare(arms,"Linux")

    def test_lost_technical_or_close_receipt(self):
        row=self.rows[5]
        for field,value in (("completed",False),("owner_map","old"),("joined",49151),
                            ("leader",1),("technical",False),("build","other")):
            with self.subTest(field=field), self.assertRaises(ValueError):
                p.full(row,receipt(row,self.reg)|{field:value},self.shorts,self.reg)
        for field,value in (("epoch",1),("fault",True),("pending",1),("gate_end_ns",0),
                            ("close_ticks",{}),("members",[])):
            altered=receipt(row,self.reg)
            altered["close"][1][field]=value
            with self.subTest(field=field), self.assertRaises(ValueError):
                p.full(row,altered,self.shorts,self.reg)
        with self.assertRaises(ValueError):
            p.full(row,receipt(row,self.reg),self.shorts[:-1],self.reg)

    def test_short_peak_and_one_byte_boundary(self):
        row=self.rows[5]
        for field in ("persistent","local","temp"):
            doc=receipt(row,self.reg)
            doc["free"][field]-=1
            with self.assertRaises(ValueError):
                p.full(row,doc,self.shorts,self.reg)
        for generator in ("Linux","C1"):
            peak=dict(raw=100*p.MIB,persistent=p.MIB,temp=p.MIB)
            self.assertFalse(p.budget(generator,peak,dict.fromkeys(("persistent","temp","local"),9<<30))["passed"])

    def test_cpu_close_is_separate_and_bound_to_process(self):
        run,block,after=close_frames(1,"B")
        v=p.normalize_close(run,block,after)
        self.assertEqual(list(v["close_ticks"].values()),[1,2,3,4])
        for bad in ("user_ticks","start_ticks","system_ticks"):
            mutated=deepcopy(after)
            mutated["after"][2]["usage"]["Ok"][bad]=0
            with self.assertRaises(ValueError):
                p.normalize_close(run,block,mutated)
        with self.assertRaises(ValueError):
            p.normalize_close(run,block,after|{"label":"A"})
        after["after"][2]["read_begin_mono_ns"]=0
        with self.assertRaises(ValueError):
            p.normalize_close(run,block,after)

    def test_off_and_failed_flush(self):
        run,block,report=close_frames(0,"A")
        block["server_off"]["Ok"]["receipts"][1]["written"]=1
        with self.assertRaises(ValueError):
            p.normalize_close(run,block,report)
        run,block,report=close_frames(1,"B")
        block["server_marks"]["errors"].append("flush")
        with self.assertRaises(ValueError):
            p.normalize_close(run,block,report)

    def test_background_format_checked_before_projection(self):
        legal="100\tapplied\t"+"0"*32+"\t42\t5\n"
        self.assertEqual(check.parse(legal,1)["event"],"applied")
        for bad in (legal[:-1],legal.replace("applied","alien"),legal.replace("42","x"),
                    legal.replace("100",str(2**128)),legal[:-2]+"0\n",legal[:-2]+"7\t8\n"):
            with self.assertRaises(ValueError):
                check.parse(bad,1)

    def test_p_reader_rejects_reversed_quorum_and_preserved_count(self):
        ctx="1"*32
        def row(kind,ts,fields,context="0"*32):
            return dict(slot=0,server_mono_ns=ts,event=kind,fields=fields,context=context)
        tag=["75001","67"]
        stream=[row("hc2_dispatch",1,tag+[""]),row("index_done",2,["1"],ctx),
                row("h2_get_read_index_context",3,tag+[ctx]),row("owner_read",4,["true","2","0","0","0","0","0"],ctx),
                row("hc2_read_quorum",5,tag+["3"]),row("hc2_dispatch_done",6,tag+[""]),
                row("hc2_reply_grpc_poll",7,tag),
                row("send_started",3,["MsgReadIndex","1","2",""]) | {"slot":1},
                row("send_started",3,["MsgReadIndex","2","1",""]) | {"slot":2}]
        counts=[dict(written=n,dropped=0,total_file_bytes=200) for n in (7,1,1)]
        data=dict(sdk=False,ids=[[0,0,75001,67]])
        def read(rows):
            return check.join(check.previous.private_readers()[0],rows,counts,1,data,set(),set(),"control",1)
        self.assertTrue(read(stream)["complete"])
        for bad in (stream[4]|{"server_mono_ns":8},stream[0]):
            with self.assertRaises(ValueError):
                read(stream[:4]+[bad]+stream[5:])
