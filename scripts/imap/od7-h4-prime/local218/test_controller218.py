"""Regression checks for the controller, all on managed copies of its inputs."""

from copy import deepcopy
import unittest

from controller218 import Controller, cell_plan_pin, g, guards217, i5_native, pin, SECOND
from fixture218 import Fixture, encoded, sealed


def managed_owner(fixture):
    generations = [conn["connection_generation"] for conn in fixture.sdk["connections"]]
    empty = fixture.model["snapshots"][0]
    primary = [row["primary"] for row in guards217.s2.owners(empty["pages"], 3)]
    plan = {}
    for size in (128, 4096):
        keys = i5_native.keys_for(size, "planned")
        slots = list(i5_native.plan_slots(primary, 271))
        value = pin(i5_native.SEED.to_bytes(8, "big") + bytes(size - 8))
        cycle = [
            dict(partition=row["partitions"][0], slot=row["owner"], generation=generations[row["owner"]],
                 key_sha256=pin(keys[row["partitions"][0]][0].encode()), value_sha256=value)
            for row in slots
        ]
        placement = dict(members=[dict(node_id=name, generation=1) for name in ("alpha", "beta", "gamma")],
                         leader=dict(node_id="alpha", term=7, epoch=3), primary=primary)
        cell_plan = dict(family="read", route="owner", payload_bytes=size, seed=i5_native.SEED,
                         phase="planned", placement=placement, keys=keys, slots=slots)
        plan[str(size)] = dict(cell_plan=cell_plan, plan_sha256=cell_plan_pin(cell_plan), cycle=cycle)
    return dict(seed=i5_native.SEED, owner_slots=primary, generations=generations,
                plans=plan, phases={}, callback_evidence={})


def add_c1(owner, case, start, latency=2_000_000):
    horizon = 32 * SECOND
    bounds = dict(zip(g.WINDOWS, (start, start + 2 * SECOND, start + horizon, start + horizon), strict=True))
    attempts, callbacks, entries = [], [], []
    for ident, offset in enumerate(range(0, horizon, latency)):
        target = owner["plans"]["128"]["cycle"][ident % 271]
        due = start + offset
        attempts.append(dict(id=ident, scheduled_ns=due, release_ns=due, permit_ns=due,
                             sdk_start_ns=due, reply_ns=due + latency, done_ns=due + latency,
                             slot=target["slot"], owner_slot=target["slot"],
                             connection_generation=target["generation"], outcome="ok"))
        callbacks.append(dict(id=ident, callback_ns=due, disposition="replied"))
        entries.append(dict(id=ident, at_ns=due))
    owner["phases"][case] = dict(key="128-inflight_1", rate=None, ladder_origin_ns=8 * SECOND,
                                 windows=bounds, observed_windows=bounds, attempts=attempts,
                                 stop_reason=None, first_stop_ns=None, issued=len(attempts),
                                 expected_count=len(attempts))
    owner["callback_evidence"][case] = dict(rows=callbacks, observed_entries=entries)


class ControllerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.owner = managed_owner(Fixture())

    def setUp(self):
        self.fixture = Fixture()
        self.gate = Controller()

    def test_recorded_empty_is_separate_and_too_short(self):
        with self.assertRaisesRegex(ValueError, "insufficient_registration"):
            self.fixture.begin(self.gate, recorded=True)
        self.assertEqual(self.gate.report["registered_order"], [])
        self.assertEqual(self.fixture.empty_check["issued_gets"], 0)
        self.assertFalse(self.fixture.empty_check["loaded_shutdown_proved"])

    def test_missing_authority_or_space_blocks_before_start(self):
        with self.assertRaisesRegex(ValueError, "offline_authority"):
            self.fixture.begin(self.gate, authorized=False)
        self.assertEqual(self.gate.report["issued"], 0)
        self.fixture.capacity["volume_free"]["private"] = guards217.RESERVE - 1
        with self.assertRaisesRegex(ValueError, "insufficient_volume_reserve"):
            self.fixture.begin(Controller())
        self.fixture.capacity["volume_free"]["private"] = guards217.RESERVE
        self.fixture.capacity["volume_free"]["results"] = 1024**3
        with self.assertRaisesRegex(ValueError, "insufficient_space"):
            self.fixture.begin(Controller())

    def test_registration_substitution(self):
        self.fixture.model["registration"]["expires_unix_ms"] += 1
        with self.assertRaisesRegex(ValueError, "registration_changed"):
            self.fixture.begin(self.gate)

    def test_preload_ack_loss_and_latched_failure(self):
        self.fixture.begin(self.gate)
        receipts = self.fixture.put_receipts(self.owner)
        receipt, _ = receipts[4096]
        receipt["confirmed"].pop(270)
        receipts[4096] = sealed(receipt)
        with self.assertRaisesRegex(ValueError, "preload_confirmation_missing"):
            self.fixture.preload(self.gate, *encoded(self.owner), receipts=receipts)
        with self.assertRaisesRegex(ValueError, "latched_stop"):
            self.fixture.preload(self.gate, *encoded(self.owner))

    def test_changed_owner_in_post_preload_snapshot(self):
        self.fixture.begin(self.gate)
        current, _ = self.fixture.map_at(4 * SECOND)
        row = current["pages"][2][-1]["partitions"][-1]
        row["local_primary"] = not row["local_primary"]
        with self.assertRaisesRegex(ValueError, "owner_changed"):
            self.fixture.preload(self.gate, *encoded(self.owner), populated=sealed(current))

    def test_remaining_registration_is_checked_after_preload(self):
        self.fixture.begin(self.gate)
        self.fixture.preload(self.gate, *encoded(self.owner))
        late = self.fixture.map_at(1_000 * SECOND)
        with self.assertRaisesRegex(ValueError, "insufficient_remaining_registration"):
            self.gate.ladder(128, *sealed([[1, 1_001 * SECOND, 1_022 * SECOND, 10_000, 0, "ok"]]),
                             before=late, after=late)

    def test_second_ladder_cannot_start_first(self):
        self.fixture.begin(self.gate)
        self.fixture.preload(self.gate, *encoded(self.owner))
        boundary = self.fixture.map_at(8 * SECOND)
        with self.assertRaisesRegex(ValueError, "ladder_order"):
            self.gate.ladder(4096, *sealed([]), before=boundary, after=boundary)

    def test_idle_coverage_and_no_retry_if_a_participant_is_missing(self):
        self.fixture.begin(self.gate)
        self.fixture.preload(self.gate, *encoded(self.owner))
        self.fixture.ladders(self.gate)
        self.fixture.r9(self.gate, 0)
        with self.assertRaisesRegex(ValueError, "idle_r9_incomplete"):
            self.fixture.r9(self.gate, 1, omit=2)
        self.assertEqual(len(self.gate.report["r9"][1]["finishes_ns"]), 2)
        with self.assertRaisesRegex(ValueError, "latched_stop"):
            self.fixture.r9(self.gate, 1)

    def test_idle_median_below_floor_refuses_before_windows(self):
        self.fixture.begin(self.gate)
        self.fixture.preload(self.gate, *encoded(self.owner))
        self.fixture.ladders(self.gate)
        self.fixture.r9(self.gate, 0)
        self.fixture.r9(self.gate, 1)
        with self.assertRaisesRegex(ValueError, "idle_r9_below_floor"):
            self.fixture.r9(self.gate, 2, latency_ns=179_999)
        self.assertEqual(self.gate.report["windows"], [])

    def test_idle_series_cannot_be_repeated_in_place_of_first_window(self):
        gate = self.fixture.prepare(*encoded(self.owner))
        cmd, publication, results = self.fixture.r9_inputs(0)
        boundary = self.fixture.map_at(200 * SECOND)
        with self.assertRaisesRegex(ValueError, "idle_r9_order"):
            gate.r9(cmd, publication, results, sealed([cmd, publication, results])[1],
                    before=boundary, after=boundary)
        self.assertEqual(len(gate.report["r9"]), 3)

    def test_first_pair_covers_cycles_and_leaves_q4_closed(self):
        owner = deepcopy(self.owner)
        add_c1(owner, "c1_a", 200 * SECOND)
        add_c1(owner, "c1_b", 234 * SECOND)
        gate = self.fixture.prepare(*encoded(owner))
        for i, case in enumerate(("c1_a", "c1_b")):
            self.fixture.window(gate, owner, case, guards217.ORDER[i])
        self.assertEqual([row["exchanges"] for row in gate.report["r9"]], [6, 12, 10002])
        self.assertEqual(len(gate.report["registered_order"]), 48)
        self.assertEqual([row["origin"] for row in gate.report["windows"]], ["virtual"] * 2)
        self.assertEqual(gate.report["confirmed"], 32_000)
        with self.assertRaisesRegex(ValueError, "q4_departure_unproved"):
            gate.close(graceful=True, drained=True, data_present=True, exit_codes=[0, 0, 0])
        self.assertEqual(gate.report["unobserved_windows"], 46)
        self.assertEqual(gate.report["terminal"]["refusals"], ["departure_witness_missing"])
        self.assertEqual(gate.report["status"], "stopped")

    def test_route_changed_at_cycle_boundary_with_consistent_observations(self):
        owner = deepcopy(self.owner)
        add_c1(owner, "c1_a", 200 * SECOND)
        ident = 542
        row = owner["phases"]["c1_a"]["attempts"][ident]
        member = (row["slot"] + 1) % 3
        row.update(slot=member, owner_slot=member, connection_generation=owner["generations"][member])
        gate = self.fixture.prepare(*encoded(owner))
        obs = self.fixture.observations(owner, "c1_a")
        obs["routes"][ident] = member
        with self.assertRaisesRegex(ValueError, "native_route_changed"):
            self.fixture.window(gate, owner, "c1_a", guards217.ORDER[0], observations=obs)

    def test_callback_after_cutoff_is_rejected_with_matching_entry(self):
        owner = deepcopy(self.owner)
        add_c1(owner, "c1_a", 200 * SECOND)
        phase = owner["phases"]["c1_a"]
        cutoff = phase["windows"]["release_end_ns"]
        evidence = owner["callback_evidence"]["c1_a"]
        evidence["rows"][-1]["callback_ns"] = cutoff
        evidence["observed_entries"][-1]["at_ns"] = cutoff
        gate = self.fixture.prepare(*encoded(owner))
        with self.assertRaisesRegex(ValueError, "callback_changed"):
            self.fixture.window(gate, owner, "c1_a", guards217.ORDER[0])

    def test_late_phase_clock_cannot_replace_the_opening_bridge(self):
        owner = deepcopy(self.owner)
        add_c1(owner, "c1_a", 200 * SECOND)
        gate = self.fixture.prepare(*encoded(owner))
        obs = self.fixture.observations(owner, "c1_a")
        for sample in obs["clock"].values():
            sample["unix_ns"] += g.MAX_BRIDGE_NS
        with self.assertRaisesRegex(ValueError, "phase_clock_changed"):
            self.fixture.window(gate, owner, "c1_a", guards217.ORDER[0], observations=obs)


if __name__ == "__main__":
    unittest.main()
