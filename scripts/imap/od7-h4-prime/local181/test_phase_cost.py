"""Local rejection controls for the historical P join. No archive or load required."""
from copy import deepcopy
from unittest import TestCase
import phase_cost as pc


def server_block():
    attempts = {i: {"owner_slot": i} for i in range(3)}
    rows, tags = [], []
    for slot in range(3):
        ctx = f"{slot+1:032x}"
        gen = 75001 + slot
        tags.append({"id": slot, "generation": gen, "correlation": 100})
        for i, stage in enumerate(pc.STAGES):
            tag = [str(gen), "100"]
            if stage == pc.STAGES[1]:
                tag.append(ctx)
            if stage == pc.STAGES[2]:
                tag.append("7")
            rows.append(dict(slot=slot, event=stage, fields=tag, server_mono_ns=1000 + i*10))
        rows.extend([dict(slot=slot, event="index_done", fields=["5"], context=ctx),
                     dict(slot=slot, event="owner_read", fields=["true"], context=ctx)])
    marks = dict(scope="process_relative_monotonic_ns", epoch=1, rows=rows, errors=[],
                 receipts=[dict(written=9, dropped=0, total_file_bytes=128) for _ in range(3)])
    return dict(measurement=dict(transport=None, request_identities=dict(rows=tags)),
                server_marks=marks), attempts


class TestPhaseCosts(TestCase):
    def setUp(self):
        self.b, self.attempts = server_block()
        self.m = self.b["server_marks"]
        self.r = self.m["rows"]
        self.ids = self.b["measurement"]["request_identities"]["rows"]

    def join(self, previous=None):
        return pc.joined(self.b, self.attempts, previous or [0]*3, pc.Counter())

    def test_scoped_identity_correlation_reuse_and_delta(self):
        vol, paths = self.join([120, 115, 64])
        self.assertEqual([x["bytes_delta"] for x in vol.values()], [8, 13, 64])
        self.assertEqual(vol[0]["omitted"], 2)
        self.assertEqual(len(paths), 3)
        self.assertEqual(paths[0]["dispatch_to_poll_ns"], 40)
        self.assertEqual(paths[1]["index_elapsed_ns"], 5)
        self.b["measurement"]["transport"] = self.b["measurement"].pop("request_identities")
        self.assertEqual(paths, self.join()[1])

    def test_incomplete_or_duplicate_chain(self):
        event = self.r.pop(0)
        with self.assertRaisesRegex(ValueError, "partial"):
            self.join()
        self.r.extend([event, event])
        with self.assertRaisesRegex(ValueError, "duplicated"):
            self.join()

    def test_identity_change(self):
        self.ids[1]["generation"] += 1
        with self.assertRaisesRegex(ValueError, "generation"):
            self.join()

    def test_reversed_stamp(self):
        self.r[3]["server_mono_ns"] = 0
        with self.assertRaisesRegex(ValueError, "timeline"):
            self.join()

    def test_unknown_or_ambiguous_context(self):
        self.r[1]["fields"][2] = "unknown"
        with self.assertRaisesRegex(ValueError, "ReadIndex"):
            self.join()
        self.r[1]["fields"][2] = self.r[5]["context"]
        self.r.append(self.r[5])
        with self.assertRaisesRegex(ValueError, "ReadIndex"):
            self.join()

    def test_drop_export_underflow_and_file_truncation(self):
        with self.assertRaisesRegex(ValueError, "counter"):
            self.join([0, 0, 130])
        self.m["receipts"][0].update(written=6)
        with self.assertRaisesRegex(ValueError, "counter"):
            self.join()
        self.m["receipts"][0].update(written=9, dropped=1)
        with self.assertRaisesRegex(ValueError, "counter"):
            self.join()

    def test_reject_placement_and_counter_drift(self):
        data = {"boundaries": {}}
        for n, edge in enumerate(("before", "window_end", "after")):
            sample = dict(affinity="1", processor=1, pid=7, start_ticks=1, tid=51,
                          read_end_mono_ns=n*2+1, read_begin_mono_ns=n*2, nr_migrations=8,
                          schedstat=dict(delay_ns=n, runtime_ns=100*n, intervals=4*n))
            data["boundaries"][edge] = dict(reactors=[dict(Ok=sample)])
        self.assertEqual(pc.verify_thread(data, "F0", {"pid": 7}, 1)["on_cpu_ns"], 200)
        for change in (dict(processor=2), dict(affinity="0"), dict(tid=33), dict(start_ticks=2),
                       dict(nr_migrations=7), dict(read_begin_mono_ns=0)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                mutated = deepcopy(data)
                mutated["boundaries"]["after"]["reactors"][0]["Ok"].update(change)
                pc.verify_thread(mutated, "F0", {"pid": 7}, 1)

    def test_leader_change_and_generation(self):
        run = dict(processes=[dict(role=r, slot=s, pid=i+1) for i,(r,s) in enumerate(pc.old.ROLES)],
                   members=[dict(slot=i, connection_generation=75001+i, pid=i+2, node_id=i) for i in range(3)])
        place = dict(primary=[i%3 for i in range(271)], leader=dict(node_id=2, term=1),
                     members=run["members"])
        block = dict(placement={edge: dict(Ok=deepcopy(place)) for edge in ("before","after")})
        self.assertEqual(pc.validate_placement(run, block, None), place)
        with self.assertRaisesRegex(ValueError, "changed"):
            pc.validate_placement(run, block, {**place, "leader": dict(node_id=2, term=2)})
        run["members"][1]["connection_generation"] = 900
        with self.assertRaisesRegex(ValueError, "identity"):
            pc.validate_placement(run, block, None)

    def test_exact_gate_and_nearest_rank(self):
        self.assertEqual(pc.quantile(list(reversed(range(16324)))), 16160)
        self.assertTrue(pc.old.exact(100, 105))
        self.assertTrue(pc.old.exact(100, 95))
        self.assertFalse(pc.old.exact(100, 106))
        self.assertFalse(pc.old.exact(100, 94))
