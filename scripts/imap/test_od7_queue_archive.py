import json
import random
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import od7_queue_archive as q


class ArchiveMetrics(unittest.TestCase):
    def test_exact_boundary_and_nearest_rank(self):
        depth, incoming, done = q.queue_depth([0, q.WINDOW], [q.WINDOW, 2*q.WINDOW], 3)
        self.assertEqual((depth, incoming, done), ([1, 1, 0], [1, 1, 0], [0, 1, 1]))
        self.assertEqual(q.percentile(range(1,101)),99)
        self.assertIsNone(q.percentile([]))
        with self.assertRaises(ValueError):
            q.queue_depth([q.WINDOW], [0], 2)
        with self.assertRaises(ValueError):
            q.histogram([-1], 1)

    def test_peak_to_empty_and_clipped_or_censored_episode(self):
        w = q.WINDOW
        es = q.episodes([39,40,52,4,0,45],40,5*w+w//3)
        self.assertEqual([(e["start"],e["stop"],e["peak"],e["drain_ns"]) for e in es],
                         [(1,3,52,2*w),(5,6,45,None)])
        self.assertEqual(es[1]["duration_ns"],w//3)

    def test_merge_and_split_leave_unmatched_episodes(self):
        metrics = q.match_metrics([10,0,10,0,0],[40,40,40,0,40],5*q.WINDOW,10,40)
        self.assertEqual([metrics[k] for k in ("tp","fp","fn","matches","missed","extra")],
                         [2,2,0,1,1,1])
        self.assertEqual(metrics["stop_offsets"],[2])

    def test_interpolation_and_conditional_fcfs(self):
        self.assertEqual(q.arrivals({1:10,3:20},range(5),7),[3,10,15,20,27])
        self.assertEqual(q.replay([3,5,20],[5,4,1],1),[3,9,20])
        with self.assertRaises(ValueError):
            q.arrivals({1:20,2:10},range(3),1)

    def test_growth_uses_three_bins_and_quarter_sample(self):
        r,=q.rising_windows([0,3,12,16,0],[0,4,11,6,0],[10,10,10,10,10],[20]*5)
        self.assertEqual((r["start"],r["stop"],r["estimated_frame_qps"],r["readindex_qps"]),
                         (0,3,200,100))
        self.assertEqual((r["break_even_gain_pct"],r["clear_in_300ms_qps"]),(100,360))
        self.assertEqual(list(q.rising_windows([10,10],[10,10],[1,1],[1,1])),[])

    def test_directional_randomization_and_zero_information(self):
        rng=random.Random(3)
        self.assertTrue(q.reject_by_randomization([1]*5,rng))
        self.assertFalse(q.reject_by_randomization([1]*4,rng))
        self.assertFalse(q.reject_by_randomization([0]*100,rng))
        self.assertTrue(q.reject_by_randomization([1]*24,rng))
        self.assertFalse(q.reject_by_randomization([1]*13+[-1]*11,rng))

    def test_paired_alternatives_and_null_mirroring(self):
        sources=[[[.2,.1],[.3,.05]],[[0,0],[0,0]]]
        a,b=q.contrast_options(sources[0],"null")
        self.assertAlmostEqual(a,-b)
        for e in ("duration","intermittent"):
            self.assertAlmostEqual(sum(q.contrast_options(sources[0],e))/len(q.contrast_options(sources[0],e)),
                                   (.2+.1+.3+.05)/8)
        self.assertEqual(q.simulate(sources,12,"null",True,100,17),
                         q.simulate(sources,12,"null",True,100,17))
        self.assertLessEqual(q.wilson(50,100)[0],.5)

    def test_paired_exposure_preserves_cluster_and_arm(self):
        rows=[]
        for t in (1,2):
            for block in range(10):
                n=10000 if block>=8 else 1024
                rows.append(dict(group="stock",percent="50",control="same_connections",
                                 run=f"series/control-{t}",trial=str(t),assigned=str(n),issued=str(n),
                                 arm=str((block+t)%2),authority="one",valid="True",
                                 episode_ns=str(n if block>=8 else 0),exposure_ns=str(2*n)))
        self.assertEqual(q.control_vectors(rows,False),[[[.5,.5],[.5,.5]]])
        self.assertAlmostEqual(q.control_vectors(rows,True)[0][0][0],10000/(2*12288))
        rows[-1]["valid"]="False"
        with self.assertRaises(ValueError):
            q.control_vectors(rows,True)


def small_archive(root):
    """Three ordered streams, reversed correlation rank, one in four frames sampled."""
    directory=root/"raw"
    nodes=["n0","n1","n2"]
    sources=[]
    for trial,group in ((1,"development"),(2,"validation")):
        run=directory/f"test-{trial}"
        run.mkdir(parents=True)
        member_marks=[bytearray() for _ in nodes]
        h=dict(status_poll_order=nodes,generation_start=10,rate=500,calls=240)
        rows=[]
        for seq in range(240):
            slot,rank=seq%3,seq//3
            start=rank*1_000_000
            dispatch=rank*12_000_000+1_000_000
            corr=90+(1 if rank==0 else 0 if rank==1 else rank)
            rows.append(dict(sequence=seq,correlation=corr,scheduled_ns=start,released_ns=start,first_poll_ns=start,
                             completed_ns=dispatch+10_000_000,outcome={"kind":"confirmed"}))
            marks={4:dispatch,5:dispatch+100,6:dispatch+9_000_000}
            if rank%4==0:
                marks[8]=start
            for stage,stamp in marks.items():
                member_marks[slot].extend(struct.pack("<QQQQ",stamp+1000,10+slot,corr,stage))
        owners=[]
        n=max(r["completed_ns"] for r in rows)//q.WINDOW+1
        for slot,node in enumerate(nodes):
            dest=run/"cluster"/node
            dest.mkdir(parents=True)
            (dest/"od7-queue.bin").write_bytes(member_marks[slot])
            lane=rows[slot::3]
            depth,_,done=q.queue_depth([r["first_poll_ns"] for r in lane],[r["completed_ns"] for r in lane],n)
            owners.append({"windows_100ms":[dict(outstanding_at_end=d,completions=k) for d,k in zip(depth,done)]})
        auth={"node_id":nodes[0],"term":1}
        block=dict(samples=rows,owners=owners,before=[auth]*3,after=[auth]*3,stable_authority=auth,
                   origin_ns=1000,trace=True)
        (run/"transport-ready.jsonl").write_text(json.dumps(h)+"\n"+json.dumps(block)+"\n")
        m=directory/f"manifest-{trial}"
        files=sorted(p for p in run.rglob("*") if p.is_file())
        m.write_text("".join(f"{q.digest(p)}  {p.relative_to(directory)}\n" for p in files))
        sources.append(("raw",m.name,q.digest(m),"test",group,(trial,)))
    return sources


class ArchivePipeline(unittest.TestCase):
    def test_authenticated_reconstruction_and_negative_integrity(self):
        with tempfile.TemporaryDirectory() as name:
            root=Path(name)
            sources=small_archive(root)
            out=root/"out"
            out.mkdir()
            with patch.object(q,"SOURCES",sources):
                q.run_analysis(root,out)
                q.summarize(out)
                summary=json.loads((out/"summary.json").read_text())
                self.assertEqual((summary["issued"],summary["blocks"]),(480,2))
                self.assertEqual(len(summary["truncated"]),2)
                data=q.load_table(out/"models.csv")
                self.assertEqual(len(data),12)
                self.assertTrue(all(int(r["correlation_inversions"])>0 for r in data))
                self.assertEqual(len(q.load_table(out/"physical_models.csv")),4)
                marks=root/"raw/test-1/cluster/n1/od7-queue.bin"
                marks.write_bytes(marks.read_bytes()[:32])
                with self.assertRaisesRegex(ValueError,"raw input changed"):
                    q.read_sources(root)
                (root/"raw/manifest-1").write_text("different")
                with self.assertRaisesRegex(ValueError,"manifest changed"):
                    q.read_sources(root)

    def test_duplicate_mark_refused(self):
        with tempfile.TemporaryDirectory() as name:
            path=Path(name)/"marks"
            path.write_bytes(struct.pack("<4Q",1,2,3,4)*2)
            with self.assertRaisesRegex(ValueError,"duplicate"):
                q.trace_rows(path)

    def test_reservation_keeps_long_only_and_persistent_sensitivity(self):
        def fake(source,pairs,effect,persistent,simulations,seed):
            power = .95 if pairs>=16 or source=="extended" else .70
            return dict(interval=[power-.01,power+.01],probability=power,
                        pairs_per_cluster=pairs,persistent=persistent,effect=effect)
        with tempfile.TemporaryDirectory() as name:
            root=Path(name)
            (root/"blocks.csv").write_text("run\n")
            with patch.object(q,"control_vectors",side_effect=["extended","long"]), patch.object(q,"simulate",side_effect=fake):
                q.size_power(root)
            result=json.loads((root/"power.json").read_text())
            self.assertEqual((result["selected_pairs_per_cluster"],result["reservation_pairs_per_cluster"]),(12,16))
            self.assertTrue(any(r["persistent"] for r in result["reservation_sensitivity"]))


if __name__=="__main__":
    unittest.main()
