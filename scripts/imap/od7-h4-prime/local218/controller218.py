"""Replay the P1 preparation and a witnessed prefix without issuing work."""

from copy import deepcopy
from fractions import Fraction
from functools import wraps
from hashlib import sha256
import json
from pathlib import Path
import re
import sys

for section in (188, 212, 214, 215, 217):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / f"local{section}"))

import clock212
import guards217
import i5_native
import independent215
import independent217
import primary214
import raw217
from raw217 import g, require


SIZES = (128, 4096)
SECOND = g.SECOND
# Allow a boundary observation within the managed clock interval. This does
# not witness the running daemon's readiness polling cadence.
BOUNDARY_NS = 750_000_000
PARTITIONS = i5_native.PARTITIONS
ERRORS = (ValueError, KeyError, TypeError, IndexError, AttributeError, ArithmeticError, RecursionError)


def pin(raw):
    return sha256(raw).hexdigest()


def checked(value, expected):
    require(pin(g._encode(value)) == expected, "observation_pin")
    return deepcopy(value)


def verify_empty_control(root, manifest_pin):
    require(g._hash(manifest_pin), "empty_control_pin")
    return independent215.verify_attempt(Path(root), manifest_pin)


def same(actual, expected, reason):
    require(g._encode(actual) == g._encode(expected), reason)


def clock_sample(sample):
    low, high, wall = (sample[k] for k in ("mono_before_ns", "mono_after_ns", "unix_ns"))
    require(all(map(g._uint, (low, high, wall))) and 0 <= high - low <= g.MAX_BRIDGE_NS,
            "clock_bracket")
    return wall - high, wall - low


def cell_plan_pin(plan):
    """Hash the pinned CellPlan in Rust struct field order."""
    plan = {key: plan[key] for key in ("family", "route", "payload_bytes", "seed", "phase",
                                      "placement", "keys", "slots")}
    placement = plan["placement"]
    require(set(placement) == {"members", "leader", "primary"} and len(placement["members"]) == 3
            and all(set(row) == {"node_id", "generation"} for row in placement["members"])
            and set(placement["leader"]) == {"node_id", "term", "epoch"}, "cell_plan_placement_shape")
    plan["placement"] = dict(
        members=[dict(node_id=row["node_id"], generation=row["generation"]) for row in placement["members"]],
        leader={key: placement["leader"][key] for key in ("node_id", "term", "epoch")},
        primary=placement["primary"])
    fields = ("id", "owner", "endpoint", "partitions", "operation", "use_index", "predecessors")
    plan["slots"] = [{key: slot[key] for key in fields} for slot in plan["slots"]]
    return pin(json.dumps(plan, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode())


def step(method):
    @wraps(method)
    def observe(self, *args, **kwargs):
        require(not self.report["refusals"], "latched_stop")
        try:
            return method(self, *args, **kwargs)
        except ERRORS as error:
            reason = str(error)
            self.report["refusals"].append(reason if re.fullmatch(r"[a-z0-9_]{1,96}", reason)
                                           else "invalid_" + method.__name__)
            raise ValueError(self.report["refusals"][-1]) from None
    return observe


class Controller:
    """Consume one sequence of pinned observations. All results remain offline."""

    def __init__(self):
        self.report = dict(raw217.LOCKED, status="stopped", refusals=[], windows=[], ladders=[],
                           r9=[], registered_order=[], issued=0, confirmed=0)
        self.last = None
        self.plans = {}
        self.seen = set()
        self.pending = None
        self.r9_end = 0

    @step
    def begin(self, prefix, prefix_pin, *, registration_pin, sdk_pin, sdk_transcript, observed_mono_ns,
              capacity, authorized, origin, r9_opening_pin):
        require(self.last is None, "already_begun")
        require(authorized is True and origin in ("virtual", "recorded"), "offline_authority")
        prefix = checked(prefix, prefix_pin)
        registration = prefix["registration"]
        require(prefix["mode"] == "P" and pin(guards217.s2.canonical(registration)) == registration_pin
                and registration["id"] == prefix["roster"]["id"], "registration_changed")
        s2 = guards217.s2
        members = registration["members"]
        require(len(members) == 3 and len({bytes(member["leaf_sha256"]) for member in members}) == 3
                and all(member["node_id"] == s2.NODES[i] and type(member["generation"]) is int
                        and member["generation"] == 1 and len(bytes(member["leaf_sha256"])) == 32
                        and member["address"] == f"127.0.0.1:{s2.PORTS[i]}" and member["tls_name"] == "localhost"
                        for i, member in enumerate(members)), "registration_members_changed")
        s2.check_s2(prefix["s2"], prefix["roster"], registration_pin)
        self.empty = prefix["snapshots"][0]
        self.empty_pin = pin(g._encode(self.empty))
        self.epoch = s2.authority(self.empty["begin"])
        require(s2.authority(self.empty["end"]) == self.epoch, "authority_changed")
        self.owners = s2.owners(self.empty["pages"], self.epoch)
        self.members = prefix["roster"]["members"]
        same(self.empty["members"], self.members, "group_changed")
        same(self.empty["binary_sha256"], [prefix["executable_sha256"]] * 3, "group_changed")
        same(bytes(registration["build_sha256"]).hex(), prefix["executable_sha256"], "registration_build")
        sdk = checked(prefix["connection_open"], sdk_pin)
        require(sdk["status"] == "observed" and sdk["build_profile"] == "clean_e"
                and sdk["registration_sha256"] == registration_pin, "clean_e_receipt")
        self.identity = dict(registration_sha256=registration_pin,
                             executable_sha256=sdk["sdk_executable_sha256"],
                             machine_id_sha256=sdk["machine_id_sha256"],
                             boot_id_sha256=sdk["boot_id_sha256"])
        require(all(map(g._hash, (*self.identity.values(), sdk["connections_sha256"],
                                 r9_opening_pin))), "identity")
        self.connections = sdk["connections"]
        require(len(self.connections) == 3, "missing_sdk_participant")
        opened = sdk["snapshot_mono_ns"]
        for conn, member in zip(self.connections, self.members, strict=True):
            same([conn["slot"], conn["pid"], conn["process_start_ticks"]],
                 [member["slot"], member["pid"], member["start"]], "sdk_process_changed")
            require(self.empty["end_ns"] <= conn["accepted_mono_ns"] <= opened, "sdk_open_order")
        observation = dict(members=self.connections, observed_mono_ns=opened)
        g._connections(dict(connections_before=observation, connections_after=observation),
                       dict(connections=self.connections), opened, opened)
        self.generations = [conn["connection_generation"] for conn in self.connections]
        require(len(set(self.generations)) == 3, "duplicate_sdk_generation")
        require(type(sdk_transcript) is bytes and sdk_transcript.endswith(b"\n")
                and pin(sdk_transcript) == sdk["connections_sha256"], "sdk_transcript_pin")
        _, accepted = independent215.verify_transcript(
            [independent215.decode(line) for line in sdk_transcript.splitlines()],
            self.members, registration_pin, self.generations, self.empty["end_ns"], opened)
        same(accepted, [conn["accepted_mono_ns"] for conn in self.connections], "sdk_accept_changed")
        self.interval = [registration["not_before_unix_ms"], registration["expires_unix_ms"]]
        bridge = prefix["connection_clock"]
        self.offset = clock_sample(bridge)
        require(all(map(g._uint, (self.empty["start_ns"], self.empty["end_ns"], observed_mono_ns)))
                and self.empty["start_ns"] < self.empty["end_ns"] <= opened <= bridge["mono_before_ns"]
                <= bridge["mono_after_ns"] <= observed_mono_ns, "opening_clock_order")
        self._time(self.empty["start_ns"], observed_mono_ns)
        volume_free = capacity["volume_free"]
        require(type(volume_free) is dict and volume_free and
                all(g._uint(free) and free >= guards217.RESERVE for free in volume_free.values()),
                "insufficient_volume_reserve")
        allocation = guards217.check_capacity(
            remaining_ns=self.interval[1] * 1_000_000 - (observed_mono_ns + self.offset[1]),
            read_ladders_ns=capacity["read_ladders_ns"], overhead_ns=capacity["overhead_ns"],
            available_bytes=volume_free["results"], retained_bytes=capacity["retained_bytes"],
            bytes_per_attempt=capacity["bytes_per_attempt"], extra_bytes=capacity["extra_bytes"])
        self.origin = origin
        self.read_ladders_ns = capacity["read_ladders_ns"]
        self.overhead_ns = capacity["overhead_ns"]
        self.opening_command_pin = r9_opening_pin
        self.last = observed_mono_ns
        self.previous_map = self.empty
        self.report.update(origin=origin, capacity=allocation, registered_order=list(guards217.ORDER),
                           registration_sha256=registration_pin, empty_r11_sha256=self.empty_pin,
                           sdk_generations=list(self.generations))

    def _time(self, start, end):
        valid, expiry = self.interval
        low, high = self.offset
        require(all(map(g._uint, (valid, expiry, start, end))) and start <= end and
                valid * 1_000_000 <= start + low and end + high < expiry * 1_000_000,
                "registration_clock_or_expiry")

    def _remaining(self, at):
        windows = len(guards217.ORDER) - len(self.report["windows"]) + (len(self.report["r9"]) < 3)
        elapsed = sum(row["end_ns"] - row["start_ns"] for row in self.report["ladders"])
        ladder = max(0, self.read_ladders_ns - elapsed) if len(self.report["ladders"]) < 2 else 0
        required = windows * guards217.WINDOW_NS + ladder + self.overhead_ns
        require(self.interval[1] * 1_000_000 - (at + self.offset[1]) > required,
                "insufficient_remaining_registration")

    def _map(self, evidence, *, previous):
        current = checked(*evidence)
        guards217.check_populated(self.empty, current, certified_versions=self.versions,
                                  empty_pin=self.empty_pin, versions_pin=self.versions_pin)
        require(previous["end_ns"] < current["start_ns"] and
                all(old[0]["observation_sequence"] < new[0]["observation_sequence"]
                    for old, new in zip(previous["pages"], current["pages"], strict=True)),
                "stale_boundary_map")
        self._time(current["start_ns"], current["end_ns"])
        return current

    def _before(self, evidence, start):
        require(self.plans and self.last <= start, "stage_order")
        self._remaining(start)
        current = self._map(evidence, previous=self.previous_map)
        require(self.last <= current["start_ns"] < current["end_ns"] <= start
                and start - current["end_ns"] <= BOUNDARY_NS, "late_before_boundary")
        return current

    def _after(self, evidence, *, before, end):
        current = self._map(evidence, previous=before)
        require(end <= current["start_ns"] and current["start_ns"] - end <= BOUNDARY_NS,
                "late_after_boundary")
        self.last, self.previous_map = current["end_ns"], current

    @step
    def preload(self, owner_raw, owner_pin, *, receipts, versions, versions_pin, populated,
                phase_label="planned"):
        require(self.last is not None and not self.plans, "preload_order")
        require(self.origin == "virtual", "virtual_native_scope")
        owner = g._verify_raw(owner_raw, owner_pin)
        primary = [row["primary"] for row in self.owners]
        same([owner["seed"], owner["owner_slots"], owner["generations"]],
             [i5_native.SEED, primary, self.generations], "foreign_owner_plan")
        same(sorted(owner["plans"]), [str(size) for size in SIZES], "owner_plan_coverage")
        self.versions, self.versions_pin = checked(versions, versions_pin), versions_pin
        for size in SIZES:
            plan = owner["plans"][str(size)]
            keys = i5_native.keys_for(size, phase_label)
            value_pin = pin(i5_native.SEED.to_bytes(8, "big") + bytes(size - 8))
            expected = []
            for slot in i5_native.plan_slots(primary, PARTITIONS):
                partition, member = slot["partitions"][0], slot["owner"]
                expected.append(dict(partition=partition, slot=member, generation=self.generations[member],
                                     key_sha256=pin(keys[partition][0].encode()), value_sha256=value_pin))
            same(plan["cycle"], expected, "owner_plan_changed")
            native_plan = plan["cell_plan"]
            require(set(native_plan) == {"family", "route", "payload_bytes", "seed", "phase",
                                        "placement", "keys", "slots"}, "cell_plan_shape")
            same([native_plan["family"], native_plan["route"], native_plan["payload_bytes"],
                  native_plan["seed"], native_plan["phase"], native_plan["keys"],
                  native_plan["placement"]["primary"], native_plan["slots"]],
                 ["read", "owner", size, i5_native.SEED, phase_label, keys, primary,
                  list(i5_native.plan_slots(primary, PARTITIONS))], "cell_plan_changed")
            plan_pin = plan["plan_sha256"]
            require(cell_plan_pin(native_plan) == plan_pin, "plan_pin")
            receipt = checked(*receipts[size])
            same(receipt, dict(attempted=PARTITIONS, planned=PARTITIONS, confirmed=list(range(PARTITIONS)),
                               plan_sha256=plan_pin, failure=None, release_eligible=False),
                 "preload_confirmation_missing")
            self.plans[size] = expected
        current = self._map(populated, previous=self.previous_map)
        require(self.last <= current["start_ns"], "preload_order")
        self._remaining(current["end_ns"])
        self.last, self.previous_map = current["end_ns"], current
        self.owner = owner
        self.report.update(owner_source_sha256=owner_pin, preload_versions_sha256=versions_pin,
                           preload_plan_sha256={str(s): owner["plans"][str(s)]["plan_sha256"] for s in SIZES})

    @step
    def ladder(self, size, rows, expected, *, before, after):
        i = len(self.report["ladders"])
        require(i < len(SIZES) and size == SIZES[i], "ladder_order")
        rows = checked(rows, expected)
        require(type(rows) is list and rows, "ladder_prefix")
        start, end = rows[0][1], rows[-1][2]
        before_map = self._before(before, start)
        self._time(start, end)
        rate, refusal = clock212.read_ladder(rows, start, end)
        require(refusal is None, refusal)
        require(all(max(clock212.slot_counts(rate * fraction)) <= g.MAX_SLOTS
                    for fraction in (Fraction(1, 2), Fraction(4, 5))), "ladder_slot_limit")
        self.report["ladders"].append(dict(size=size, start_ns=start, end_ns=end,
                                           numerator=rate.numerator, denominator=rate.denominator,
                                           source_sha256=expected))
        used = sum(row["end_ns"] - row["start_ns"] for row in self.report["ladders"])
        require(used <= self.read_ladders_ns, "ladder_reservation_exceeded")
        self._after(after, before=before_map, end=end)

    @step
    def r9(self, command, published, results, expected, *, before, after):
        sequence = len(self.report["r9"])
        require(len(self.report["ladders"]) == 2 and sequence < 3, "idle_r9_order")
        command, published, results = checked([command, published, results], expected)
        start = command["start_ns"]
        before_map = self._before(before, published)
        passport = dict(registration_sha256=self.identity["registration_sha256"], mode="P",
                        members=self.members, r11=dict(end_ns=before_map["end_ns"]),
                        scope="controlled_only", opening_command_sha256=self.opening_command_pin,
                        monotonic_to_unix_offset_bounds_ns=self.offset, registration_unix_ms=self.interval)
        row = primary214.r9_receipt(passport, sequence, command, published, results, self.r9_end)
        self.report["r9"].append(dict(status=row["status"], source_sha256=pin(g._encode(row)),
                                      exchanges=len(row["confirmed_ids"]), input_sha256=expected,
                                      finishes_ns=row["finishes_ns"], refusals=row["refusals"]))
        require(row["status"] == "complete", "idle_r9_incomplete")
        self.r9_end = max(row["finishes_ns"].values())
        self._time(start, self.r9_end)
        if sequence == 2:
            grid = primary214.grid
            wires = []
            for slot, member in enumerate(self.members):
                identity = dict(pid=member["pid"], slot=slot, registration_sha256=self.identity["registration_sha256"])
                _, _, entries = grid.phase_receipt(results[str(slot)], identity, sequence, command, published)
                wires.extend(entries)
            idle = grid.measurement(command, wires)
            self.report["idle_p50_ns"] = idle["p50_ns"]
            require(idle["p50_ns"] >= 180_000, "idle_r9_below_floor")
        self._after(after, before=before_map, end=self.r9_end)

    def _rate(self, key):
        size, mode = key.split("-")
        if mode == "inflight_1":
            return None
        ladder = self.report["ladders"][SIZES.index(int(size))]
        rate = Fraction(ladder["numerator"], ladder["denominator"])
        rate *= {"util_50": Fraction(1, 2), "util_80": Fraction(4, 5)}[mode]
        return dict(numerator=rate.numerator, denominator=rate.denominator)

    def _native(self, case, obs_raw, obs_pin, *, key):
        obs = g._verify_raw(obs_raw, obs_pin)
        same({name: obs[name] for name in g.IDENTITY}, self.identity, "phase_identity_changed")
        same(obs["connections"], self.connections, "sdk_generation_changed")
        same([obs["valid_from_unix_ms"], obs["expires_unix_ms"]], self.interval, "registration_changed")
        same([obs["key"], obs["origin"], obs["rate"], obs["ladder_origin_ns"]],
             [key, self.origin, self._rate(key), self.report["ladders"][0]["start_ns"]],
             "phase_registration_changed")
        samples = [self.offset, *(clock_sample(sample) for sample in obs["clock"].values())]
        require(max(row[0] for row in samples) <= min(row[1] for row in samples), "phase_clock_changed")
        phase = self.owner["phases"][case]
        callbacks = self.owner["callback_evidence"][case]
        cycle = self.plans[int(key.split("-")[0])]
        raw = g._encode(phase)
        receipt, translated = raw217.translate(raw, pin(raw), obs_raw, obs_pin)
        require(receipt["status"] == "raw_complete" and translated is not None,
                receipt["refusals"][0] if receipt["refusals"] else "native_incomplete")
        rate = obs["rate"]
        audit = independent217.audit(phase, generations=self.generations, expected_key=key,
                                     expected_rate=None if rate is None else (rate["numerator"], rate["denominator"]),
                                     ladder_origin=obs["ladder_origin_ns"])
        require(audit["diagnostic_p99_ns"] == receipt["diagnostic_p99_ns"], "native_recount_changed")
        ids = sorted(phase["attempts"], key=lambda row: row["id"])
        related = sorted(callbacks["rows"], key=lambda row: row["id"])
        entries = sorted(callbacks["observed_entries"], key=lambda row: row["id"])
        require(len(ids) == len(related) == len(entries), "callback_coverage")
        for row, callback, entry in zip(ids, related, entries, strict=True):
            ident = row["id"]
            target = cycle[ident % PARTITIONS]
            same([row["slot"], row["owner_slot"], row["connection_generation"]],
                 [target["slot"], target["slot"], target["generation"]], "native_route_changed")
            at = callback["callback_ns"]
            require(type(callback["id"]) is int and callback["id"] == ident
                    and callback["disposition"] == "replied" and g._uint(at)
                    and row["sdk_start_ns"] <= at <= row["reply_ns"]
                    and at < phase["windows"]["release_end_ns"], "callback_changed")
            require(type(entry["id"]) is int and entry["id"] == ident and
                    type(entry["at_ns"]) is int and entry["at_ns"] == at, "callback_entry_changed")
        return phase, obs, receipt

    @step
    def window(self, position, case, obs_raw, obs_pin, *, before, after):
        index = len(self.report["windows"])
        require(len(self.report["r9"]) == 3 and index < len(guards217.ORDER) and
                tuple(position) == guards217.ORDER[index], "wrong_order")
        key, pair, arm = guards217.ORDER[index]
        self.report["window_input"] = dict(case=case, observations_sha256=obs_pin,
                                           source_sha256=pin(g._encode(self.owner["phases"][case])))
        phase, obs, receipt = self._native(case, obs_raw, obs_pin, key=key)
        start, _, _, end = (phase["windows"][name] for name in g.WINDOWS)
        begin = obs["connections_before"]["observed_mono_ns"]
        finish = obs["connections_after"]["observed_mono_ns"]
        before_map = self._before(before, begin)
        self._time(begin, finish)
        require(start - begin <= BOUNDARY_NS and finish - end <= BOUNDARY_NS,
                "late_sdk_boundary")
        source = receipt["source_sha256"]
        require(source not in self.seen, "repeated_window")
        self.seen.add(source)
        self.report["issued"] += receipt["issued"]
        self.report["confirmed"] += receipt["terminals"]
        rank = receipt["diagnostic_p99_ns"]
        if arm == "a":
            self.pending = rank
        else:
            guards217.check_pair(self.pending, rank)
            self.pending = None
        self._after(after, before=before_map, end=finish)
        self.report["windows"].append(dict(key=key, pair=pair, arm=arm, origin=self.origin,
                                           issued=receipt["issued"], source_sha256=source,
                                           observations_sha256=obs_pin))
        del self.report["window_input"]

    def audit_native_case(self, case, obs_raw, obs_pin, *, key):
        """Check an additional pinned fixture without advancing the registered order."""
        require(len(self.report["ladders"]) == 2 and self.plans and not self.report["refusals"],
                "native_check_outside_prefix")
        phase, _, receipt = self._native(case, obs_raw, obs_pin, key=key)
        return dict(raw217.LOCKED, key=key, origin=self.origin, source_sha256=receipt["source_sha256"],
                    issued=receipt["issued"], route_ids_checked=len(phase["attempts"]))

    @step
    def close(self, *, graceful, drained, data_present, exit_codes):
        # A local replay can count GET terminals but has no independent
        # observation of a safe departure of the loaded processes.
        terminal = primary214.terminal(
            issued=self.report["issued"], confirmed=self.report["confirmed"],
            outstanding=self.report["issued"] - self.report["confirmed"],
            exit_codes=exit_codes, graceful=graceful, drained=drained,
            data_present=data_present, witnessed=self.report["confirmed"])
        self.report["terminal"] = dict(terminal, status="stopped", loaded_shutdown_proved=False,
                                       refusals=[*terminal["refusals"], "departure_witness_missing"])
        self.report["unobserved_windows"] = len(guards217.ORDER) - len(self.report["windows"])
        raise ValueError("q4_departure_unproved")
