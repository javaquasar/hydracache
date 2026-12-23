"""Exercise native-schema controls using in-memory transforms of sealed §164 evidence."""
from copy import deepcopy
import json
from pathlib import Path
import unittest

from audit_connections import (
    document, inspect, lane_counters, normalized_reference, physical_binding, rate, socket_rows,
)
from routing import expected_routes, lane_summary


def transformed(original, count=2):
    data = dict(original)
    reference = document(data, "reference.json")
    slots = document(data, "evidence/plan.json")["slots"]
    routes = expected_routes(slots, count)
    reference.update(connections_per_slot=count)
    ordered = [{k: row[k] for k in rate.SLOT} for row in slots]
    for block in reference["blocks"]:
        block["dispatch"].update(connections_per_slot=count, lane_policy="per-slot-prefix-round-robin")
        reference["plans"][block["name"]]["schedule_sha256"] = rate.sha(rate.compact(
            [rate.rust_block(block), ordered[:block["count"]]]))
    data["reference.json"] = rate.compact(reference)
    pin = rate.sha(data["reference.json"])
    data["evidence/owners-reference.json"] = rate.compact(dict(reference=reference, sha256=pin))
    for filename in data:
        if not filename.startswith("evidence/owners-") or filename == "evidence/owners-reference.json":
            continue
        placement = document(data, filename)
        placement["plans"] = {name: {"Ok":reference["plans"][name]} for name in placement["plans"]}
        placement["reference_sha256"] = pin
        data[filename] = rate.compact(placement)
    for name in ("run", "verdict"):
        f = f"evidence/{name}.json"
        data[f] = rate.compact(dict(document(data, f), connections_per_slot=count, reference_sha256=pin,
                                   local_experiment=165))
    lanes = [dict(slot=s, lane=l, connection_generation=75001+s+3*l, socket_inode=751+s+3*l)
             for l in range(count) for s in range(3)]
    baseline = dict(schema_version=2, reference_sha256=pin, map_sha256=rate.MAP, quickack_variant="E",
                    connections_per_slot=count, passed=True)
    data["evidence/connections.json"] = data["evidence/connections-final.json"] = rate.compact(
        dict(baseline, lanes=lanes))
    for name in list(n for n in data if rate.BLOCK.fullmatch(n)):
        block = document(data, name)
        i = block["index"]
        for period, _ in rate.PHASES:
            window = block[period]
            if not isinstance(window, dict) or not window.get("phase"):
                continue
            path = f"evidence/connections-block-{i:03}-{period}.json"
            data[path] = rate.compact(dict(baseline, block_index=i, phase=period, before=lanes, after=lanes))
            for op in window["phase"]["attempts"]:
                if op["permit_ns"] is not None:
                    op["connection_lane"] = routes[op["id"]][1]
            subset = routes[:window["phase"]["planned"]]
            r = lane_summary(window, subset, count, lambda op: op.get("connection_lane"))
            qa = f"evidence/quickack-block-{i:03}-{period}.json"
            receipt = document(data, qa)
            receipt["lanes"] = []
            for slot in r:
                s, l, have = slot["slot"], slot["lane"], slot["successful"]
                values = dict(attempts=0,successes=0,skipped=0,failures=0,unbound=0)
                receipt["lanes"].append(dict(slot=s,lane=l,connection_generation=75001+s+3*l,
                     expected_values=subset.count((s,l)), observed_values=have, passed=True,
                     before=dict(value=values), after=dict(value=dict(values,attempts=have,successes=have))))
            data[qa] = rate.compact(receipt)
        data[name] = rate.compact(block)
    return data, pin


class Connections(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        previous = Path("target/od7-pipeline-075")
        cls.original = rate.load(previous/"section-164/runs/r01-full-forward.tar.gz")
        cls.pristine = rate.verified_previous(previous/"section-161","off",rate.ORDERS[0],"full")
        cls.partial = rate.load(previous/"section-164/runs/r04-full-reverse.tar.gz")
        cls.prior_reverse = rate.verified_previous(previous/"section-161","off",rate.ORDERS[1],"full")
        cls.two, cls.two_pin = transformed(cls.original)
        cls.one, cls.one_pin = transformed(cls.original, 1)
        cls.stopped, cls.stopped_pin = transformed(cls.partial)
        cls.sample = document(cls.two, "evidence/connections.json")

    def test_completed_two_lane_ranks_cpu_and_warmup(self):
        result = inspect(self.two, self.pristine, rate.ORDERS[0], self.two_pin, 2, True)
        self.assertEqual(len(result["windows"]), 16)
        self.assertEqual(result["cpu_totals"], [6501,6632])
        self.assertEqual(result["p99_passed"], 1)
        self.assertEqual(result["status"], "not_admitted")
        self.assertEqual(result["ranks"]["all"]["reply_from_schedule"]["a_ns"], 70113540)
        self.assertTrue(all(x["successful"] > 0 for x in result["windows"][0]["lanes"]))

    def test_completed_one_lane_same_ranks(self):
        result = inspect(self.one, self.pristine, rate.ORDERS[0], self.one_pin, 1, True)
        self.assertEqual(result["windows"][0]["released"], 1024)
        self.assertEqual(len(result["windows"][0]["lanes"]), 3)
        self.assertEqual(result["p99_passed"], 1)
        self.assertEqual(result["cpu_totals"], [6501,6632])

    def test_partial_refused_and_drained_without_ranks(self):
        result = inspect(self.stopped, self.prior_reverse, rate.ORDERS[1], self.stopped_pin, 2, False)
        self.assertNotIn("ranks", result)
        last = result["windows"][-1]
        self.assertEqual((last["reaped"],last["released"],last["peak"]), (3918,3919,1024))
        self.assertEqual(sum(r["successful"] for r in last["lanes"]), 3918)
        with self.assertRaisesRegex(ValueError, "verdict"):
            inspect(self.stopped, self.prior_reverse, rate.ORDERS[1], self.stopped_pin, 2, True)

    def test_same_inode_detects_duplicate_fd(self):
        rows = deepcopy(self.sample["lanes"])
        rows[3]["socket_inode"] = rows[0]["socket_inode"]
        with self.assertRaisesRegex(ValueError, "socket reused"):
            socket_rows(rows, 2)

    def test_missing_lane(self):
        with self.assertRaisesRegex(ValueError, "missing physical connection"):
            socket_rows(self.sample["lanes"][:-1], 2)

    def test_generation_and_scope(self):
        rows = deepcopy(self.sample["lanes"])
        rows[2]["connection_generation"] = 75001
        with self.assertRaisesRegex(ValueError, "generation"):
            socket_rows(rows, 2)
        with self.assertRaisesRegex(ValueError, "receipt scope"):
            physical_binding(self.sample, "x" * 64, 2, "sample")

    def test_native_pin_mutated(self):
        ref = document(self.two, "reference.json")
        ref["plans"][ref["blocks"][0]["name"]]["schedule_sha256"] = "0"*64
        with self.assertRaisesRegex(ValueError, "native connection schedule hash"):
            normalized_reference(ref, self.pristine, rate.ORDERS[0], 2, self.pristine[1])

    def test_route_resets_for_each_phase_and_rejects_global_id_parity(self):
        plan = [dict(id=i,owner=s,endpoint=s) for i,s in enumerate([1,0,1,1,0])]
        expected = [(1,0),(0,0),(1,1),(1,0),(0,1)]
        self.assertEqual(expected_routes(plan, 2), expected)
        self.assertEqual(expected_routes(plan[:3], 2), expected[:3])
        self.assertEqual(expected_routes(plan, 2), expected)
        rows = [dict(id=i,owner_slot=s,endpoint_slot=s,permit_ns=0,connection_lane=i%2,issue=None,
                     primary=dict(issue=None,start_ns=i+1,reply_ns=i+5)) for i,(s,_) in enumerate(expected)]
        with self.assertRaisesRegex(ValueError, "registered connection lane"):
            lane_summary(dict(phase=dict(attempts=rows)),expected,2,lambda row:row["connection_lane"])

    def test_wrong_registered_rate_even_with_recomputed_hash(self):
        ref = document(self.two, "reference.json")
        rows = [{k: r[k] for k in rate.SLOT} for r in self.pristine[1]]
        block = ref["blocks"][0]
        block["dispatch"]["rate"] = rate.RATE / 2
        ref["plans"][block["name"]]["schedule_sha256"] = rate.sha(
            rate.compact([rate.rust_block(block), rows[:block["count"]]]))
        with self.assertRaisesRegex(ValueError, "unregistered rate"):
            normalized_reference(ref,self.pristine,rate.ORDERS[0],2,self.pristine[1])

    def test_swapped_physical_identities_after_warmup(self):
        trial = dict(self.two)
        filename = "evidence/connections-block-000-warmup.json"
        phase = document(trial, filename)
        phase["after"][0]["socket_inode"],phase["after"][3]["socket_inode"] = (
            phase["after"][3]["socket_inode"], phase["after"][0]["socket_inode"])
        trial[filename] = rate.compact(phase)
        with self.assertRaisesRegex(ValueError, "changed during phase"):
            inspect(trial,self.pristine,rate.ORDERS[0],self.two_pin,2,True)

    def test_lane_counter_swapped_or_missing(self):
        block = document(self.two, "evidence/block-000.json")
        receipt = document(self.two, "evidence/quickack-block-000-warmup.json")
        window = block["warmup"]
        routes = expected_routes(self.pristine[1][:1024], 2)
        observed = lane_summary(window, routes, 2, lambda op:op.get("connection_lane"))
        sockets = socket_rows(self.sample["lanes"],2)
        with self.assertRaisesRegex(ValueError, "missing or duplicated QuickACK"):
            lane_counters(receipt["lanes"][:-1],observed,routes,sockets)
        receipt["lanes"][0]["after"]["value"]["successes"] -= 1
        with self.assertRaisesRegex(ValueError, "counter delta"):
            lane_counters(receipt["lanes"],observed,routes,sockets)


if __name__ == "__main__":
    unittest.main()
