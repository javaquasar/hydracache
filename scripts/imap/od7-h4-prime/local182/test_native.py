"""ABBA proof with fabricated clocks, not a measured position."""
from copy import deepcopy
from unittest import TestCase
import archive_replay as ar
from native_capture import native_capture, capture_size
from p_protocol import draft
from test_protocol import close_frames


def sample():
    row = draft()["sequence"][0]
    blocks, readings, streams = [], [], [b""]*3
    epoch = 0
    for index,arm in enumerate(row["order"]):
        run,block,reading = close_frames(index,arm)
        blocks.append(block)
        readings.append(reading)
        live = arm=="B"
        epoch += 2 if live else 1
        gate = block["server_marks"] if live else block["server_off"]["Ok"]
        gate.update(epoch=epoch,scope="process_relative_monotonic_ns")
        phase = block["measurement"]
        phase.update(transport=None)
        if not live:
            gate["expected_total_file_bytes"] = list(map(len,streams))
            for receipt,length in zip(gate["receipts"],map(len,streams)):
                receipt["total_file_bytes"]=length
            continue
        stamps,attempts = [],[]
        phase.update(transport=dict(rows=stamps,repeated_stages=0),
                     phase=dict(planned=1024,attempts=attempts))
        by_slot = [[],[],[]]
        for op in range(1024):
            slot = op%3
            gen, corr = 75001+slot,index*1024+op
            tag = [str(gen),str(corr)]
            ctx = f"{corr:032x}"
            attempts.append(dict(id=op,owner_slot=slot,endpoint_slot=slot,issue=None,
                          primary=dict(issue=None),observed_value_sha256=ar.VALUE))
            stamps.append(dict(id=op,generation=gen,correlation=corr))
            def mark(event,t,fields,context="0"*32):
                by_slot[slot].append(dict(slot=slot,server_mono_ns=t+10*op,event=event,
                                          fields=fields,context=context))
            mark("hc2_dispatch",1,tag+[""])
            mark("index_done",2,["1"],ctx)
            mark("h2_get_read_index_context",3,tag+[ctx])
            mark("owner_read",4,["true","2","0","0","0","0","0"],ctx)
            mark("hc2_read_quorum",5,tag+["3"])
            mark("hc2_dispatch_done",6,tag+[""])
            mark("hc2_reply_grpc_poll",7,tag)
        gate["rows"] = []
        for slot,items in enumerate(by_slot):
            gate["rows"].extend(items)
            text = "1\tapply_lock\t"+"0"*32+"\t1\t5\n"
            text += "".join("\t".join([str(m["server_mono_ns"]),m["event"],m["context"],
                                       *m["fields"]])+"\n" for m in items)
            streams[slot] += text.encode("ascii")
            gate["receipts"][slot].update(written=len(items)+1,total_file_bytes=len(streams[slot]))
    return run,row,blocks,readings,streams


class NativeTests(TestCase):
    def test_both_p_sizes_only(self):
        plan = draft()["sequence"]
        self.assertEqual([capture_size(row) for row in plan[:15]],
                         [1024]*5+[12288]*2+[16384]*6+[12288]*2)
        for row in (plan[7]|{"samples_per_block":12288},plan[15],plan[0]|{"order":"BAAB"}):
            with self.assertRaises(ValueError):
                capture_size(row)

    def test_native_joins_and_rejections(self):
        ctrl=sample()
        self.assertEqual(native_capture(*ctrl)["joined"],2048)
        for field in ("epoch","background","receipt","duplicate","clock","route","poll",
                      "suffix","off","identity","slot"):
            with self.subTest(field=field):
                run,row,blocks,readings,streams=deepcopy(ctrl)
                marks=blocks[1]["server_marks"]
                if field=="epoch": marks["epoch"]+=1
                if field=="background": streams[0]=streams[0].replace(b"apply_lock",b"apply_rock",1)
                if field=="receipt": marks["receipts"][1]["written"]-=1
                if field=="duplicate": marks["rows"][3]=marks["rows"][0]
                if field=="clock": readings[1]["after"][2]["read_end_mono_ns"]=0
                if field=="route": blocks[1]["measurement"]["phase"]["attempts"][4]["owner_slot"]=0
                if field=="poll": marks["rows"][6]["fields"][-1]="0"
                if field=="suffix": streams[2]+=b"x"
                if field=="off": blocks[0]["measurement"]["transport"]={}
                if field=="identity": blocks[1]["measurement"]["transport"]=None
                if field=="slot": streams[0],streams[1]=streams[1],streams[0]
                with self.assertRaises((ValueError, KeyError)):
                    native_capture(run,row,blocks,readings,streams)
