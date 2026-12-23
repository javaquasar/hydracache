"""Independent replay of accepted OD-7 §212 virtual-clock receipts."""

from collections import Counter
from itertools import permutations
from math import ceil
from fractions import Fraction


SECOND = 10**9
WARMUP = 2 * SECOND
WINDOW = 30 * SECOND
TICK = 2_500_000
DIRECTIONS = tuple(permutations(range(3), 2))
PHASE_SAMPLES = {"preflight": 6, "warmup": 12, "measurement": 10_002}
LABELS = ("idle", "write-128-util_50") + tuple(
    f"read-{size}-{load}" for size in (128, 4096)
    for load in ("inflight_1", "util_50", "util_80")
)


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def uints(*values):
    return all(type(value) is int and value >= 0 for value in values)


def percentile(values, numerator):
    size = len(values)
    require(size > 0, "empty rank population")
    return sorted(values)[ceil(Fraction(size * numerator, 100)) - 1]


def packet(value, run, ident, source, target, loaded, reply):
    require(type(value) is str and len(value) == 128 and value == value.lower(),
            "R9 packet text")
    raw = bytes.fromhex(value)
    require(
        len(raw) == 64 and raw[:8] == b"OD7RTTv1"
        and int.from_bytes(raw[8:16], "big") == run
        and int.from_bytes(raw[16:24], "big") == ident
        and tuple(raw[24:28]) == (source, target, int(loaded), int(reply))
        and not any(raw[28:]), "R9 packet identity",
    )


def probes(body, stage, run, start, end, loaded, rtt_us):
    require(body["source"] == "model_authenticated_r9_v1" and body["loaded"] is loaded
            and type(body["wire_version"]) is int and body["wire_version"] == 1
            and uints(body["run"]) and body["run"] == run and body["refusal"] is None,
            "R9 phase identity")
    rows = body["probes"]
    require(type(rows) is list and len(rows) == PHASE_SAMPLES[stage], "R9 row count")
    round_ns = len(DIRECTIONS) * TICK
    arrivals = {}
    by_direction = {edge: [] for edge in DIRECTIONS}
    send_times = []
    receive_times = []
    latenesses = []
    for expected, row in enumerate(rows):
        ident, source, target, due, sent, received, request, response, issue = row
        require(uints(ident, source, target, due, sent, received)
                and ident == expected and (source, target) == DIRECTIONS[expected % 6],
                "R9 request ID or direction")
        require(issue is None and start <= due <= sent < received <= end
                and received - sent <= 100_000_000, "R9 response chronology")
        if stage == "measurement":
            require(due == start + 2_500_000_000 + expected * TICK
                    and sent - due < round_ns and arrivals.get((source, target), start) <= due,
                    "R9 absolute release or direction overlap")
        else:
            require(due == start and max(arrivals.values(), default=start) <= sent,
                    "R9 control phase overlap")
        require(not send_times or sent >= send_times[-1], "R9 send order")
        packet(request, run, ident, source, target, loaded, False)
        packet(response, run, ident, source, target, loaded, True)
        arrivals[source, target] = received
        by_direction[source, target].append(received - sent)
        send_times.append(sent)
        receive_times.append(received)
        latenesses.append(sent - due)
    if stage != "measurement":
        return None
    earliest, latest = send_times[0], max(receive_times)
    require(latest - earliest >= 15 * SECOND, "R9 active duration")
    counts = [len(samples) for samples in by_direction.values()]
    require(counts == [1667] * 6, "R9 direction counts")
    pooled = [received - sent for sent, received in zip(send_times, receive_times)]
    median = percentile(pooled, 50)
    require(loaded or median >= rtt_us * 900, "R9 idle control floor")
    return {
        "p99_ns": percentile(pooled, 99), "p50_ns": median,
        "planned_to_reply_p99_ns": percentile([row[5] - row[3] for row in rows], 99),
        "first_ns": earliest, "last_ns": latest, "direction_counts": counts,
        "direction_p99_ns": [percentile(samples, 99) for samples in by_direction.values()],
        "lateness_max_ns": max(latenesses),
    }


def release(index, rate):
    whole, remainder = divmod(index * SECOND, rate)
    return whole + (remainder >= Fraction(rate, 2))


def load_window(rows, start, end, rate, minimum):
    admitted = completed = active_start = active_end = 0
    for _, _, permit, _, done, _ in rows:
        admitted += start <= permit < end
        completed += start <= done < end
        active_start += permit < start <= done
        active_end += permit < end <= done
    require(active_start + admitted == completed + active_end and completed >= minimum,
            "GET/load accounting or sample floor")
    if rate is not None:
        expected = rate * (end - start)
        require(10 * abs(completed * SECOND - expected) <= expected,
                "GET/load throughput")
    return dict(admitted=admitted, completed=completed, active_start=active_start,
                active_end=active_end)


def load(body, start, rate, closed, profile, probe, control_rate=None, scored=False):
    require(body["profile"] == profile and body["sdk"] == "E"
            and body["timer"] == ("after_previous_done" if closed else "absolute_monotonic_R8")
            and body["refusal"] is None, "GET/load source")
    rows = body["attempts"]
    end = start + WARMUP + WINDOW
    require(type(rows) is list and 0 < len(rows) <= 100_000, "GET/load row budget")
    prior_done, prior_permit = start, start
    durations = []
    event_counts = Counter()
    for expected, row in enumerate(rows):
        ident, planned, permit, reply, done, outcome = row
        due = prior_done if closed else start + release(expected, rate)
        require(uints(ident, planned, permit, reply, done) and ident == expected
                and planned == due and planned <= permit < end
                and prior_permit <= permit < reply <= done and outcome == "ok",
                "GET/load ID, outcome or chronology")
        if not closed:
            require(permit < start + release(expected + 1, rate), "R8 missed absolute release")
        if start + WARMUP <= planned < end and (scored or reply < end):
            durations.append(reply - planned)
        event_counts[permit] += 1
        event_counts[done] -= 1
        prior_done, prior_permit = done, permit
    require(prior_done >= end if closed else start + release(len(rows), rate) >= end,
            "GET/load unissued tail")
    active = 0
    for time in sorted(event_counts):
        active += event_counts[time]
        require(0 <= active <= (1 if closed else 1024), "GET/load active limit")
    drain = body["drain"]
    terminal = max(row[4] for row in rows)
    require(type(drain["result"]) is int and drain["result"] == 0
            and uints(drain["observed_ns"], drain["verified_terminal"])
            and drain["verified_terminal"] == terminal
            and drain["observed_ns"] >= max(end, terminal), "GET/load drain")
    entire_rate = control_rate if closed else rate
    warmup = load_window(rows, start, start + WARMUP, None, 4)
    full = load_window(rows, start + WARMUP, end, entire_rate, 20)
    require(full["active_end"] - full["active_start"] <= 4, "GET/load growing active count")
    drain_count = sum(row[4] >= end for row in rows)
    require(drain_count == full["active_end"], "GET/load drain balance")
    overlap = []
    if probe:
        first, last = probe["first_ns"], probe["last_ns"]
        cuts = [first + (last - first) * index // 5 for index in range(6)]
        overlap = [load_window(rows, first, last, entire_rate, 1)]
        overlap.extend(load_window(rows, a, b, entire_rate, 1) for a, b in zip(cuts, cuts[1:]))
        require(all(s["active_end"] - s["active_start"] <= 4 for s in overlap), "overlap backlog")
        require(sum(section["completed"] for section in overlap[1:]) == overlap[0]["completed"],
                "GET/load R9 partitions")
    require(not profile.startswith("read-") or len(durations) >= 10_000, "GET rank sample floor")
    return dict(clock_start_ns=start + WARMUP, p99_ns=percentile(durations, 99),
                successful=len(durations), drained_elapsed_ns=drain["observed_ns"] - start - WARMUP,
                warmup=warmup, full=full, overlap=overlap, drain_count=drain_count)

def ladder(rows, start, end, profile):
    previous = None
    cursor = start
    require(type(rows) is list and 1 <= len(rows) <= 6, "ladder size")
    for exponent, row in enumerate(rows):
        concurrency, a, b, completed, errors, outcome = row
        require(uints(concurrency, a, b, completed, errors)
                and concurrency == 1 << exponent and a == cursor
                and a < b <= end, "ladder chronology")
        cursor = b
        if outcome == "ok":
            require(errors == 0 and completed == (12000 if profile == "read-128" else 10000),
                    "ladder completion")
            rate = Fraction(completed * SECOND, b - a)
            if previous is not None and rate < previous * Fraction(105, 100):
                chosen = previous
                break
            if concurrency == 32:
                chosen = rate
                break
        else:
            raise ValueError("ladder refusal")
        previous = rate
    else:
        raise ValueError("ladder did not reach a stop")
    require(exponent == len(rows) - 1, "ladder continued after stop")
    return chosen


def canonical(value):
    from json import dumps

    return dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def recount(receipt, registration):
    """Return a diagnostic summary for a complete virtual cycle.

    Stopped receipts cannot certify a complete cycle and are rejected by this
    entry point. The controller's validator handles accepted stopped prefixes.
    """
    try:
        return _recount(receipt, registration)
    except (AttributeError, IndexError, KeyError, TypeError) as malformed:
        raise ValueError("malformed virtual-cycle evidence") from malformed


def _recount(receipt, registration):
    from hashlib import sha256

    require(receipt["schema"] == "od7-virtual-cycle-212-v1"
            and canonical(receipt["registration"]) == canonical(registration),
            "virtual receipt registration")
    require(receipt["status"] == "complete" and receipt["reason"] is None,
            "complete virtual cycle required")
    require(registration["clock"] == "virtual_monotonic_ns" and registration["sdk"] == "E"
            and registration["scope"] in ("pilot", "expanded"), "virtual model profile")
    rtt = registration["rtt_us"]
    require(type(rtt) is int and rtt in (200, 500, 1000)
            and registration["route"] in ("owner", "non_owner"), "virtual RTT or route")
    require(registration["scope"] != "pilot" or (rtt, registration["route"]) == (200, "owner"),
            "pilot scope")
    valid_from, expires = registration["valid_from_ns"], registration["expires_ns"]
    require(uints(valid_from, expires) and valid_from < expires, "registration lifetime")
    roster = registration["roster"]
    r11 = registration["r11"]
    require([member["slot"] for member in roster] == [0, 1, 2]
            and [member["node_id"] for member in roster] == r11["connections"]
            and r11["leader"] == roster[2]["node_id"]
            and (r11["term"], r11["epoch"]) == (1, 3)
            and r11["owners_sha256"] == "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77",
            "registered R11 triple")
    for key in ("node_id", "pid", "certificate_sha256"):
        require(len({member[key] for member in roster}) == 3, "registered R11 duplicate member")
    for member in roster:
        require(uints(*[member[key] for key in ("slot", "node_id", "pid", "generation", "birth")])
                and all(member[key] > 0 for key in ("node_id", "pid", "generation", "birth")),
                "registered R11 member")
    peers = [member["certificate_sha256"] for member in roster]
    boundary = canonical(dict(roster=roster, r11=r11))
    pin = sha256(canonical(registration)).hexdigest()
    events = iter(receipt["events"])
    cursor = valid_from
    run = 0

    def event(label, duration):
        nonlocal cursor
        row = next(events, None)
        require(type(row) is dict and row["label"] == label and row["binding_sha256"] == pin,
                f"event order or registration: {label}")
        a, b, observed = row["start_ns"], row["end_ns"], row["observed_ns"]
        require(uints(a, b, observed) and a == cursor and b == a + duration
                and b <= observed < expires, f"event chronology: {label}")
        require(canonical(row["before"]) == boundary and canonical(row["after"]) == boundary,
                f"R11 substitution: {label}")
        cursor = observed
        return row["body"], a, b

    def network(label):
        nonlocal run, cursor
        for stage, count in PHASE_SAMPLES.items():
            body, a, b = event(f"{label}/{stage}", WINDOW if count == 10_002 else SECOND - 1)
            require(body["endpoint"] == "/cluster/diagnostics/rtt/v1"
                    and body["peers"] == peers, f"R9 authenticated peers or endpoint: {label}/{stage}")
            run += 1
            stats = probes(body, stage, run, a, b, label != "idle", rtt)
            ack = body["drain"]
            final_receive = max(row[5] for row in body["probes"])
            require(type(ack["result"]) is int and ack["result"] == 0
                    and uints(ack["observed_ns"], ack["verified_terminal"])
                    and ack["verified_terminal"] == final_receive
                    and ack["observed_ns"] == b and ack["observed_ns"] < expires,
                    f"R9 drain barrier: {label}/{stage}")
            if stage != "measurement" or label == "idle":
                cursor += 1
        stats.update(clock_start_ns=a, drained_ns=ack["observed_ns"])
        return stats

    def workload(label, suffix, target, closed=False, coincident=None, control=None, begin=None):
        nonlocal cursor
        importing = coincident is not None
        body, a, b = event(f"{label}/{suffix}", 1 if importing else WARMUP + WINDOW + 1)
        if importing:
            require(coincident["clock_start_ns"] == begin + WARMUP
                    and a == begin + WARMUP + WINDOW, f"GET/R9 interval mismatch: {label}")
        else:
            begin = a
        route = "owner" if label == LABELS[1] else registration["route"]
        require(body["route"] == route, "wrong background or read route")
        stats = load(body, begin, target, closed, label, coincident, control, suffix == "get")
        observed = body["drain"]["observed_ns"]
        if suffix == "get":
            require(observed <= cursor < expires, "GET drain outside registration")
        else:
            require(observed <= b, f"GET/load drain barrier: {label}")
        return stats

    journal, _, _ = event("journal", SECOND)
    require(all(journal[name] is True for name in ("usable", "persistent", "sequential"))
            and uints(journal["free_bytes"], journal["records"], journal["record_bytes"])
            and journal["free_bytes"] >= 64 * 1024**2 + 10_000 * 4096
            and journal["records"] >= 10_000 and journal["record_bytes"] == 4096
            and journal["method"] == "sync_data"
            and journal["file_scope"] == "separate_in_journal_directory", "journal capacity")
    rates = {}
    for profile in ("read-128", "read-4096", "write-128"):
        body, a, b = event(f"ladder/{profile}", 40 * SECOND)
        rates[profile] = ladder(body, a, b, profile)

    idle = network("idle")
    canonical_label = LABELS[1]
    begin = cursor
    reference = network(canonical_label)
    reference["background"] = workload(canonical_label, "background", Fraction(rates["write-128"], 2),
                                       coincident=reference, begin=begin)
    cells = {}
    for label in LABELS[2:]:
        _, size, point = label.split("-", 2)
        closed = point == "inflight_1"
        target = rates[f"read-{size}"] * {"inflight_1": 0, "util_50": Fraction(1, 2),
                                          "util_80": Fraction(4, 5)}[point]
        measured = workload(label, "get", target, closed)
        measured_start = measured["clock_start_ns"]
        measured_drain = measured_start + measured["drained_elapsed_ns"]
        control_rate = None
        if closed:
            control = workload(label, "c1_control", target, closed)
            control_rate = Fraction(control["full"]["completed"], WINDOW // SECOND)
        begin = cursor
        loaded = network(label)
        loaded["background"] = workload(label, "background", target, closed, loaded, control_rate, begin)
        require(measured_drain <= begin and measured_start + WINDOW < loaded["clock_start_ns"],
                f"standalone GET and loaded R9 overlap: {label}")
        cells[f"{size}-{point}"] = dict(
            get=measured, r9_idle=dict(idle), r9_loaded=loaded,
            start_ns=measured_start, end_ns=measured_start + WINDOW, drained_ns=measured_drain,
            p99_ns=measured["p99_ns"], samples=measured["successful"],
            r9_idle_ns=idle["p99_ns"], r9_loaded_ns=loaded["p99_ns"],
        )
    require(run == 24 and next(events, None) is None, "wrong R9 group count or extra event")
    return dict(
        kind="model_diagnostic", publishable=False, release_eligible=False, status="complete",
        scope=registration["scope"], rtt_us=rtt, route=registration["route"],
        reason=None, interruption=None, capacity=dict(per_direction=[run] * 6, limit=32),
        cells=cells, r9_canonical=reference, valid_from_ns=valid_from, expires_ns=expires,
        registration_binding_sha256=pin,
        **{key: registration[key] for key in ("registration_sha256", "executable_sha256",
                                              "machine_id_sha256", "boot_id_sha256")},
    )
