"""Section 179 R9 rehearsal with virtual time and an in-memory RPC boundary."""

import argparse
from dataclasses import asdict, dataclass, replace
import json
from pathlib import Path


BODY_BYTES = 64
DIRECTIONS = ((0, 1), (0, 2), (1, 0), (1, 2), (2, 0), (2, 1))
PHASES = ("idle", "under_load")
ROUNDS = 1667
SAMPLES = ROUNDS * len(DIRECTIONS)
WARMUP_ROUNDS = 2
WARMUP_COUNT = WARMUP_ROUNDS * len(DIRECTIONS)
ROUTE = "/cluster/diagnostics/rtt/v1"
WIRE_VERSION = 1
PROBE_VERSION = 1
PERIOD_NS = 500_000
TIMEOUT_NS = 450_000
OPEN_NS = 30_000_000
CLOSE_NS = OPEN_NS + SAMPLES * PERIOD_NS
BACKGROUND_PERIOD_NS = 1_000_000
BACKGROUND_DURATION_NS = 750_000
EXPECTED_BACKGROUND_RATE = 1000
BACKGROUND_TOLERANCE_PERCENT = 10
BACKGROUND_MIN_WARMUP = 4
BACKGROUND_MIN_COMPLETED = 20
BACKGROUND_MAX_GROWTH = 4
BACKGROUND_CAP = 1024
BACKGROUND_SLOT_CAP = 100_000
BACKGROUND_RATE_BINS = 5
RUN_ID = 75_179
WARMUP_RUN_ID = 175_179


class Rejected(ValueError):
    """Failure that can be recorded without creating a valid sample."""


def require(condition, code):
    if not condition:
        raise Rejected(code)


def same_json(actual, expected):
    """Compare JSON values without treating bool and float as integers."""
    if type(actual) is not type(expected):
        return False
    if isinstance(expected, dict):
        return actual.keys() == expected.keys() and all(
            same_json(actual[key], value) for key, value in expected.items()
        )
    if isinstance(expected, list):
        return len(actual) == len(expected) and all(
            same_json(item, reference) for item, reference in zip(actual, expected)
        )
    return actual == expected


def require_fields(value, fields, code):
    require(type(value) is dict and value.keys() == fields, code)


@dataclass(frozen=True)
class Context:
    run: int
    phase: str
    ordinal: int

    @property
    def direction(self):
        return DIRECTIONS[self.ordinal % len(DIRECTIONS)]

    def body(self, response=False):
        return (
            b"OD7RTTv1"
            + self.run.to_bytes(8, "big")
            + self.ordinal.to_bytes(8, "big")
            + bytes((*self.direction, int(self.phase == "under_load"), int(response)))
            + bytes(36)
        )


@dataclass(frozen=True)
class Peer:
    slot: int
    identity: str
    generation: int
    build: str = "r9-model"
    versions: tuple[int, ...] = (PROBE_VERSION,)
    enabled: bool = True


ROSTER = tuple(Peer(slot, f"member-{slot}", 10 + slot) for slot in range(3))


def peer_record(peer):
    return {"slot": peer.slot, "identity": peer.identity, "generation": peer.generation,
            "build": peer.build}


def read_request(body, direction):
    require(len(body) == BODY_BYTES, "wrong_request_length")
    require(body[26] in (0, 1), "wrong_request_phase")
    run = int.from_bytes(body[8:16], "big")
    ordinal = int.from_bytes(body[16:24], "big")
    require(run in (RUN_ID, WARMUP_RUN_ID), "wrong_request_run")
    limit = WARMUP_COUNT if run == WARMUP_RUN_ID else SAMPLES
    require(ordinal < limit, "wrong_request_ordinal")
    context = Context(run, PHASES[body[26]], ordinal)
    require(direction == context.direction, "wrong_direction")
    require(body == context.body(), "wrong_request_body")
    return context


def verify_reply(context, body):
    require(len(body) == BODY_BYTES, "wrong_response_length")
    require(body == context.body(response=True), "wrong_response_body")


class MemoryRpc:
    """Opaque object tokens model authenticated peer identities on both ends."""

    def __init__(self, peers=ROSTER):
        self.tokens = tuple(object() for _ in peers)
        self.bindings = dict(zip(self.tokens, peers))
        self.accepted = set()

    def negotiate(self, direction, sender, receiver, *, route=ROUTE,
                  wire=WIRE_VERSION, version=PROBE_VERSION):
        require(route == ROUTE, "unsupported_route")
        require(type(wire) is int and wire == WIRE_VERSION, "unsupported_wire_version")
        source, target = self.bindings.get(sender), self.bindings.get(receiver)
        require(source is not None, "unauthenticated_initiator")
        require(target is not None, "unauthenticated_responder")
        require(source.slot != target.slot, "self_exchange")
        require(same_json(source.slot, direction[0]), "wrong_initiator_identity")
        require(same_json(target.slot, direction[1]), "wrong_responder_identity")
        require(source.enabled is True and target.enabled is True, "route_disabled")
        require(type(version) is int and version == PROBE_VERSION
                and all(type(peer.versions) is tuple
                        and all(type(offered) is int for offered in peer.versions)
                        and version in peer.versions for peer in (source, target)),
                "unsupported_probe_version")
        require(source.build == target.build == ROSTER[direction[0]].build, "mixed_builds")
        require(same_json(peer_record(source), peer_record(ROSTER[direction[0]])), "wrong_initiator_roster")
        require(same_json(peer_record(target), peer_record(ROSTER[direction[1]])), "wrong_responder_roster")
        return {"source": peer_record(source), "target": peer_record(target),
                "wire_version": wire, "version": version, "outcome": "accepted"}

    def preflight(self):
        results = []
        for source, target in DIRECTIONS:
            try:
                row = self.negotiate((source, target), self.tokens[source], self.tokens[target])
            except Rejected as error:
                row = {"outcome": "rejected", "error": str(error)}
            results.append({"direction": [source, target], **row})
        return results

    def exchange(self, context, request, sender, receiver, *, reply_adapter=None):
        agreement = self.negotiate(context.direction, sender, receiver)
        received = read_request(request, context.direction)
        require(same_json(asdict(received), asdict(context)), "wrong_request_context")
        require(received not in self.accepted, "duplicate_request")
        self.accepted.add(received)
        reply = received.body(response=True)
        if reply_adapter is not None:
            reply = reply_adapter(reply)
        verify_reply(context, reply)
        return reply, agreement


def registration():
    return {
        "schema_version": 1,
        "transport": "in_memory_scenario",
        "member_rtt_qualified": False,
        "measurement_class": "synthetic",
        "route_proposal": ROUTE,
        "wire_version": WIRE_VERSION,
        "version": PROBE_VERSION,
        "run_id": RUN_ID,
        "warmup_run_id": WARMUP_RUN_ID,
        "rounds_per_condition": ROUNDS,
        "warmup_rounds_per_condition": WARMUP_ROUNDS,
        "period_ns": PERIOD_NS,
        "timeout_ns": TIMEOUT_NS,
        "open_ns": OPEN_NS,
        "close_ns": CLOSE_NS,
        "background": {"rate_ops_per_sec": EXPECTED_BACKGROUND_RATE,
                       "rate_tolerance_percent": BACKGROUND_TOLERANCE_PERCENT,
                       "minimum_warmup_completions": BACKGROUND_MIN_WARMUP,
                       "minimum_window_completions": BACKGROUND_MIN_COMPLETED,
                       "maximum_inflight_growth": BACKGROUND_MAX_GROWTH,
                       "maximum_inflight": BACKGROUND_CAP,
                       "maximum_slots_including_warmup": BACKGROUND_SLOT_CAP,
                       "probe_span_rate_bins": BACKGROUND_RATE_BINS},
        "roster": [peer_record(peer) for peer in ROSTER],
    }


def scheduled_ns(ordinal, warmup):
    return OPEN_NS + (ordinal - (WARMUP_COUNT if warmup else 0)) * PERIOD_NS


def sample(rpc, phase, ordinal, warmup=False):
    context = Context(WARMUP_RUN_ID if warmup else RUN_ID, phase, ordinal)
    request = context.body()
    start = scheduled_ns(ordinal, warmup)
    source, target = context.direction
    reply, agreement = rpc.exchange(context, request, rpc.tokens[source], rpc.tokens[target])
    duration = (200_000 if phase == "idle" else 300_000) + 1000 * (ordinal % 6)
    return {
        "context": asdict(context), "clock": f"virtual-initiator-{source}",
        "scheduled_ns": start, "send_ns": start, "validated_reply_ns": start + duration,
        "elapsed_ns": duration, "request_hex": request.hex(), "response_hex": reply.hex(),
        **agreement,
    }


def background_rows():
    # Synthetic registration has a shared virtual clock for comparing windows.
    first = OPEN_NS - 5 * BACKGROUND_PERIOD_NS + BACKGROUND_PERIOD_NS // 2
    admissions = range(first, CLOSE_NS, BACKGROUND_PERIOD_NS)
    require(0 < len(admissions) <= BACKGROUND_SLOT_CAP, "background_slot_cap")
    return [
        {"id": ordinal, "scheduled_ns": admit, "admit_ns": admit,
         "terminal_ns": admit + BACKGROUND_DURATION_NS, "outcome": "completed"}
        for ordinal, admit in enumerate(admissions)
    ]


def scenario(rpc=None):
    if rpc is None:
        rpc = MemoryRpc()
    preflight = rpc.preflight()
    require(all(row["outcome"] == "accepted" for row in preflight), "preflight_failed")
    before = model_state()
    phases = {}
    for phase in PHASES:
        phases[phase] = {
            "warmup": [sample(rpc, phase, i, warmup=True) for i in range(WARMUP_COUNT)],
            "measurements": [sample(rpc, phase, i) for i in range(SAMPLES)],
            "background": background_rows() if phase == "under_load" else [],
        }
    return {"registration": registration(), "preflight": preflight, "state_before": before,
            "state_after": model_state(), "phases": phases}


def model_state():
    return {"model_user_writes_from_probe": 0, "model_raft_steps_from_probe": 0,
            "model_journal_appends_from_probe": 0, "model_term_changes_from_probe": 0}


def rank(values, percentile):
    return sorted(values)[(len(values) * percentile + 99) // 100 - 1]


def read_hex(value, error):
    require(isinstance(value, str) and len(value) == 2 * BODY_BYTES, error)
    try:
        body = bytes.fromhex(value)
    except ValueError as exc:
        raise Rejected(error) from exc
    require(body.hex() == value, error)
    return body


def check_samples(rows, phase, warmup=False):
    count = WARMUP_COUNT if warmup else SAMPLES
    require(isinstance(rows, list) and len(rows) == count, "incomplete_probe_schedule")
    durations = {pair: [] for pair in DIRECTIONS}
    for i, row in enumerate(rows):
        require_fields(row, {"context", "clock", "scheduled_ns", "send_ns", "validated_reply_ns",
                             "elapsed_ns", "request_hex", "response_hex", "source", "target",
                             "wire_version", "version", "outcome"}, "wrong_probe_fields")
        context = Context(WARMUP_RUN_ID if warmup else RUN_ID, phase, i)
        source, target = context.direction
        require(same_json(row["context"], asdict(context)), "wrong_context_order")
        require(same_json(row["source"], peer_record(ROSTER[source])), "wrong_initiator_roster")
        require(same_json(row["target"], peer_record(ROSTER[target])), "wrong_responder_roster")
        require(row["outcome"] == "accepted", "unsuccessful_probe")
        require(same_json(row["wire_version"], WIRE_VERSION)
                and same_json(row["version"], PROBE_VERSION),
                "unsupported_probe_version")
        require(row["clock"] == f"virtual-initiator-{source}", "wrong_clock")
        planned, send, end, elapsed = (row["scheduled_ns"], row["send_ns"],
                                       row["validated_reply_ns"], row["elapsed_ns"])
        require(all(type(item) is int for item in (planned, send, end, elapsed))
                and planned == scheduled_ns(i, warmup) and planned <= send < end
                and elapsed == end - send and elapsed <= TIMEOUT_NS, "wrong_probe_timing")
        require(end <= min(planned + PERIOD_NS, OPEN_NS if warmup else CLOSE_NS),
                "probe_outside_window")
        request = read_hex(row["request_hex"], "bad_request_hex")
        reply = read_hex(row["response_hex"], "bad_response_hex")
        require(read_request(request, context.direction) == context, "wrong_request_context")
        verify_reply(context, reply)
        durations[context.direction].append(elapsed)
    return durations


def check_background(rows, measurements):
    require(isinstance(rows, list) and rows, "missing_background")
    require(len(rows) <= BACKGROUND_SLOT_CAP, "background_slot_cap")
    expected = background_rows()
    require(len(rows) == len(expected), "incomplete_background_schedule")
    intervals = []
    for planned, row in zip(expected, rows):
        require_fields(row, {"id", "scheduled_ns", "admit_ns", "terminal_ns", "outcome"},
                       "wrong_background_fields")
        start, end = row["admit_ns"], row["terminal_ns"]
        require(same_json(row["id"], planned["id"])
                and same_json(row["scheduled_ns"], planned["scheduled_ns"]),
                "wrong_background_order")
        require(type(start) is int and type(end) is int and planned["scheduled_ns"] <= start < end
                and start < CLOSE_NS and row["outcome"] == "completed", "background_failure")
        intervals.append((start, end))

    start_count, end_count = (sum(a < t <= z for a, z in intervals) for t in (OPEN_NS, CLOSE_NS))
    admissions = sum(OPEN_NS <= start < CLOSE_NS for start, _ in intervals)
    terminals = sum(OPEN_NS <= done < CLOSE_NS for _, done in intervals)
    warmup = sum(done < OPEN_NS for _, done in intervals)
    drain = sum(done >= CLOSE_NS for _, done in intervals)
    require(start_count + admissions == terminals + end_count, "background_balance")
    require(warmup >= BACKGROUND_MIN_WARMUP, "no_completed_background_warmup")
    require(terminals >= BACKGROUND_MIN_COMPLETED, "too_few_window_completions")
    require(end_count <= start_count + BACKGROUND_MAX_GROWTH, "growing_background_backlog")
    # Tie activity to the first and last actual probes, not just the configured window.
    begin = measurements[0]["send_ns"]
    finish = measurements[-1]["validated_reply_ns"]
    overlap = sum(begin <= done < finish for _, done in intervals)
    bounds = [begin + (finish - begin) * i // BACKGROUND_RATE_BINS
              for i in range(BACKGROUND_RATE_BINS + 1)]
    bin_rates = [(sum(left <= done < right for _, done in intervals), right - left)
                 for left, right in zip(bounds, bounds[1:])]
    for completed, span in ((terminals, CLOSE_NS - OPEN_NS), (overlap, finish - begin), *bin_rates):
        target = EXPECTED_BACKGROUND_RATE * span
        require(abs(completed * 1_000_000_000 - target) * 100
                <= target * BACKGROUND_TOLERANCE_PERCENT, "background_rate")
    events = sorted((t, delta) for a, z in intervals for t, delta in ((a, 1), (z, -1)))
    active = peak = 0
    for _, delta in events:
        active += delta
        peak = max(active, peak)
    require(active == 0 and peak <= BACKGROUND_CAP, "background_cap")
    return {"warmup_completed": warmup, "inflight_start": start_count, "admitted": admissions,
            "terminal": terminals, "completed_in_probe_span": overlap, "inflight_end": end_count,
            "drain": drain, "peak_active": peak, "window_ns": CLOSE_NS - OPEN_NS,
            "probe_span_bins": [{"completed": count, "span_ns": span} for count, span in bin_rates]}


def replay(data):
    require(type(data) is dict and type(data.get("registration")) is dict, "wrong_registration")
    require(data["registration"].get("member_rtt_qualified") is False, "wrong_qualification_status")
    require_fields(data, {"registration", "preflight", "state_before", "state_after", "phases"},
                   "wrong_scenario_fields")
    require(same_json(data["registration"], registration()), "wrong_registration")
    require(same_json(data["preflight"], MemoryRpc().preflight()), "preflight_failed")
    require(same_json(data["state_before"], model_state())
            and same_json(data["state_after"], model_state()), "probe_changed_model_state")
    require_fields(data["phases"], set(PHASES), "missing_or_extra_phase")
    summaries = {}
    for phase in PHASES:
        window = data["phases"][phase]
        require_fields(window, {"warmup", "measurements", "background"}, "wrong_phase_fields")
        check_samples(window["warmup"], phase, warmup=True)
        measurements = window["measurements"]
        directions = check_samples(measurements, phase)
        all_times = [elapsed for samples in directions.values() for elapsed in samples]
        summaries[phase] = {
            "samples": len(all_times), "warmup": WARMUP_COUNT,
            "p50_ns": rank(all_times, 50), "p99_ns": rank(all_times, 99),
            "directions": [
                {"direction": list(pair), "samples": len(values), "p99_ns": rank(values, 99)}
                for pair, values in directions.items()
            ],
        }
        if phase == "idle":
            require(window["background"] == [], "background_in_idle")
        else:
            summaries[phase]["background"] = check_background(window["background"], measurements)
    return {"schema_version": 1, "transport": "in_memory_scenario",
            "measurement_class": "synthetic", "member_rtt_qualified": False, "phases": summaries}


def rejection(name, operation, expected):
    try:
        operation()
    except Rejected as error:
        require(str(error) == expected, f"{name}: expected {expected}, observed {error}")
        return {"case": name, "outcome": "rejected", "error": str(error)}
    raise Rejected(f"{name}: unexpectedly accepted")


def controls(data):
    def exchange(*, request=None, response=None, sender=0, receiver=1):
        rpc = MemoryRpc()
        context = Context(RUN_ID, "idle", 0)
        body = request if request is not None else context.body()
        adapter = None if response is None else lambda _: response
        return rpc.exchange(context, body, rpc.tokens[sender], rpc.tokens[receiver],
                            reply_adapter=adapter)

    context = Context(RUN_ID, "idle", 0)
    request, reply = context.body(), context.body(response=True)
    rpc = MemoryRpc()
    mixed = MemoryRpc((*ROSTER[:2], replace(ROSTER[2], build="previous-build", versions=())))
    transitional = MemoryRpc((*ROSTER[:2], replace(ROSTER[2], build="other-build")))
    disabled = MemoryRpc((*ROSTER[:2], replace(ROSTER[2], enabled=False)))
    require(not mixed.accepted and not transitional.accepted and not disabled.accepted,
            "unexpected_measured_samples")
    loaded = data["phases"]["under_load"]
    rows = loaded["background"]
    measurements = loaded["measurements"]
    duplicate = MemoryRpc()
    duplicate.exchange(context, request, *duplicate.tokens[:2])
    late_row = dict(measurements[0], validated_reply_ns=measurements[0]["send_ns"] + TIMEOUT_NS + 1,
                    elapsed_ns=TIMEOUT_NS + 1)
    drain_only = [dict(row, terminal_ns=CLOSE_NS + i) for i, row in enumerate(rows)]
    result = []
    cases = (
        ("capabilities_bodies", lambda: exchange(request=b"", response=bytes(34)), "wrong_request_length"),
        ("short_request", lambda: exchange(request=request[:-1]), "wrong_request_length"),
        ("long_request", lambda: exchange(request=request + b"\0"), "wrong_request_length"),
        ("short_response", lambda: exchange(response=reply[:-1]), "wrong_response_length"),
        ("long_response", lambda: exchange(response=reply + b"\0"), "wrong_response_length"),
        ("corrupt_request", lambda: exchange(request=request[:-1] + b"\1"), "wrong_request_body"),
        ("corrupt_response", lambda: exchange(response=reply[:-1] + b"\1"), "wrong_response_body"),
        ("unrelated_response", lambda: exchange(response=replace(context, ordinal=6).body(True)),
         "wrong_response_body"),
        ("cross_phase_response", lambda: exchange(response=replace(context, phase="under_load").body(True)),
         "wrong_response_body"),
        ("wrong_direction_in_body", lambda: exchange(request=replace(context, ordinal=1).body()),
         "wrong_direction"),
        ("request_replay", lambda: duplicate.exchange(context, request, *duplicate.tokens[:2]),
         "duplicate_request"),
        ("wrong_self_route", lambda: exchange(receiver=0), "self_exchange"),
        ("wrong_responder_binding", lambda: exchange(receiver=2), "wrong_responder_identity"),
        ("wrong_initiator_binding", lambda: exchange(sender=2), "wrong_initiator_identity"),
        ("unverified_sender", lambda: rpc.negotiate((0, 1), object(), rpc.tokens[1]),
         "unauthenticated_initiator"),
        ("unverified_responder", lambda: rpc.negotiate((0, 1), rpc.tokens[0], object()),
         "unauthenticated_responder"),
        ("unknown_route", lambda: rpc.negotiate((0, 1), *rpc.tokens[:2], route="unsupported"),
         "unsupported_route"),
        ("unknown_cluster_wire", lambda: rpc.negotiate((0, 1), *rpc.tokens[:2], wire=2),
         "unsupported_wire_version"),
        ("unknown_probe_version", lambda: rpc.negotiate((0, 1), *rpc.tokens[:2], version=2),
         "unsupported_probe_version"),
        ("missing_probe_id", lambda: check_samples(measurements[:-1], "under_load"),
         "incomplete_probe_schedule"),
        ("duplicate_probe_id", lambda: check_samples([measurements[0]] + measurements[:-1], "under_load"),
         "wrong_context_order"),
        ("probe_timeout", lambda: check_samples([late_row] + measurements[1:], "under_load"),
         "wrong_probe_timing"),
        ("uncompleted_background", lambda: check_background([], measurements), "missing_background"),
        ("background_only_in_drain", lambda: check_background(drain_only, measurements),
         "no_completed_background_warmup"),
        ("background_failure", lambda: check_background([dict(rows[0], outcome="failed")] + rows[1:],
                                                         measurements), "background_failure"),
    )
    for name, operation, expected in cases:
        result.append(rejection(name, operation, expected))
    for name, transport, expected in (("mixed_without_r9", mixed, "unsupported_probe_version"),
                                      ("mixed_with_r9", transitional, "mixed_builds"),
                                      ("disabled_r9", disabled, "route_disabled")):
        attempts = transport.preflight()
        rejected = [item["error"] for item in attempts if item["outcome"] == "rejected"]
        require(rejected == [expected] * 4 and len(attempts) == 6 and not transport.accepted, name)
        refused = rejection(name, lambda: scenario(transport), "preflight_failed")
        require(not transport.accepted, "probe_issued_after_failed_preflight")
        result.append({"case": name, "outcome": "rejected", "error": expected,
                       "scenario_error": refused["error"],
                       "negotiations": attempts, "measurement_started": False})
    return {"schema_version": 1, "measurement_class": "synthetic",
            "member_rtt_qualified": False, "cases": result}


def json_text(value):
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


def store(output, name, value):
    (output / name).write_text(json_text(value), encoding="utf-8", newline="\n")


def unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "duplicate_json_key")
        result[key] = value
    return result


def reject_nonfinite_json(_):
    raise Rejected("invalid_json_number")


def load(input_dir, name):
    return json.loads((input_dir / name).read_text(encoding="utf-8"),
                      object_pairs_hook=unique_json_object, parse_constant=reject_nonfinite_json)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_subparsers(dest="action", required=True)
    action.add_parser("generate").add_argument("--output", type=Path, required=True)
    action.add_parser("verify").add_argument("--input", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.action == "generate":
            args.output.mkdir()
            data = scenario()
            store(args.output, "scenario.json", data)
            summary = replay(data)
            store(args.output, "controls.json", controls(data))
            store(args.output, "summary.json", summary)
        else:
            data = load(args.input, "scenario.json")
            summary = replay(data)
            require(same_json(load(args.input, "summary.json"), summary), "summary_mismatch")
            require(same_json(load(args.input, "controls.json"), controls(data)), "controls_mismatch")
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(1, json_text({"outcome": "rejected", "error": str(error),
                                 "member_rtt_qualified": False}))
    print(json_text(summary), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
