"""Receipt adapter for an observed GET phase. Issuance belongs to the fixture."""
from bisect import bisect_right
from fractions import Fraction
from hashlib import sha256
import json
import re


SECOND = 1_000_000_000
WARMUP = 2 * SECOND
SCORED = 30 * SECOND
MAX_BRIDGE_NS = 1_000_000
MAX_SLOTS = 100_000
MIN_SCORED = 10_000
MAX_ACTIVE = 1_024
KEYS = {f"{size}-{mode}" for size in (128, 4096) for mode in ("inflight_1", "util_50", "util_80")}
IDENTITY = ("registration_sha256", "executable_sha256", "machine_id_sha256", "boot_id_sha256")
DIGEST = re.compile(r"[a-f0-9]{64}")
FIELDS = {"kind", "key", "clock", "ladder_origin_ns", "windows", "connections_before",
          "connections_after", "attempts", "expected_count", "stop_reason", "rate", *IDENTITY}
ROW = {"id", "scheduled_ns", "release_ns", "permit_ns", "sdk_start_ns", "reply_ns",
       "done_ns", "slot", "owner_slot", "connection_generation", "outcome"}
WINDOWS = ("warmup_start_ns", "scored_start_ns", "release_end_ns", "drain_end_ns")
TIMES = ("scheduled_ns", "release_ns", "permit_ns", "sdk_start_ns", "reply_ns", "done_ns")


def _need(condition, reason):
    if not condition:
        raise ValueError(reason)


def _uint(value):
    return type(value) is int and 0 <= value < 2**64


def _positive(value):
    return _uint(value) and value > 0


def _hash(value):
    return type(value) is str and DIGEST.fullmatch(value) is not None


def _pairs(items):
    result = {}
    for key, value in items:
        _need(key not in result, "duplicate_phase_key")
        result[key] = value
    return result


def _invalid_constant(_):
    raise ValueError("nonfinite_phase_data")


def _encode(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _verify_raw(raw, expected):
    _need(type(raw) is bytes and _hash(expected) and sha256(raw).hexdigest() == expected,
          "get_phase_hash")
    return json.loads(raw, object_pairs_hook=_pairs, parse_constant=_invalid_constant)


def _windows(phase, context):
    windows = phase["windows"]
    _need(windows.keys() == set(WINDOWS), "get_window_bounds")
    start, scored, end, drain = (windows[k] for k in WINDOWS)
    _need(all(map(_uint, (start, scored, end, drain)))
          and scored == start + WARMUP and end == scored + SCORED and end <= drain, "get_window_bounds")
    ladder = phase["ladder_origin_ns"]
    _need(_uint(ladder) and ladder == context["ladder_origin_ns"] and ladder <= start, "get_ladder_origin")
    return start, scored, end, drain


def _clock(clock, context, start, drain, ladder, before_snapshot, after_snapshot):
    _need(clock.keys() == {"before", "after"}, "get_clock_bracket")
    before, after = clock["before"], clock["after"]
    offsets = []
    for sample in before, after:
        _need(sample.keys() == {"mono_before_ns", "unix_ns", "mono_after_ns"} and
              all(map(_uint, sample.values())), "get_clock_bracket")
        low, wall, high = (sample[k] for k in ("mono_before_ns", "unix_ns", "mono_after_ns"))
        _need(0 <= high - low <= MAX_BRIDGE_NS, "get_clock_bracket")
        offsets.append((wall-high, wall-low))
    _need(before["mono_after_ns"] <= ladder <= start <= drain <= after["mono_before_ns"],
          "get_clock_window_order")
    _need(max(x[0] for x in offsets) <= min(x[1] for x in offsets), "get_clock_discontinuity")
    valid_from, expires = (context[k] for k in ("valid_from_unix_ms", "expires_unix_ms"))
    _need(_uint(valid_from) and _uint(expires) and valid_from < expires and
          valid_from * 1_000_000 <= min(ladder, before_snapshot) + min(x[0] for x in offsets) and
          max(drain, after_snapshot) + max(x[1] for x in offsets) < expires * 1_000_000, "get_registration_expiry")
    _need(before["mono_after_ns"] <= before_snapshot and after_snapshot <= after["mono_before_ns"],
          "get_clock_connection_order")


def _connections(phase, context, start, drain):
    expected = context["connections"]
    _need(type(expected) is list and len(expected) == 3, "get_sdk_observation_missing")
    fields = {"slot", "pid", "process_start_ticks", "connection_generation",
              "accepted_mono_ns", "server_inode", "client_inode"}
    for slot, member in enumerate(expected):
        _need(member.keys() == fields and type(member["slot"]) is int and member["slot"] == slot and
              all(_positive(member[name]) for name in fields - {"slot"}) and
              member["accepted_mono_ns"] <= start, "get_sdk_identity")
    _need(len({m["pid"] for m in expected}) == 3 and
          len({m[k] for m in expected for k in ("server_inode", "client_inode")}) == 6, "get_sdk_identity")
    before, after = (phase[k] for k in ("connections_before", "connections_after"))
    _need(all(_encode(r.get("members")) == _encode(expected) for r in (before, after)),
          "get_sdk_generation_changed")
    _need(all(r.keys() == {"members", "observed_mono_ns"} and _uint(r["observed_mono_ns"])
              for r in (before, after)) and max(m["accepted_mono_ns"] for m in expected) <=
          before["observed_mono_ns"] <= start <= drain <= after["observed_mono_ns"], "get_sdk_observation_order")
    return expected


def _admission(context, key, phase_sha256):
    ref = context["d1_reference"]
    root = f"primary/{key}"
    names = {f"calibration/{key.split('-')[0]}/{i}" for i in range(1, 4)}
    names.update(f"{root}/{mode}/{pair:02}/{arm}" for mode in ("aa", "ab")
                 for pair in range(1, 7) for arm in ("a", "b"))
    pins = {"completed_sha256", "plan_sha256", "build_sha256", "machine_id_sha256", "boot_id_sha256"}
    _need(ref.keys() == {"schema_version", "cell", "arms", *pins} and type(ref["schema_version"]) is int
          and ref["schema_version"] == 2 and ref["cell"] == key and all(_hash(ref[k]) for k in pins)
          and all(ref[k] == context[k] for k in ("machine_id_sha256", "boot_id_sha256"))
          and ref["build_sha256"] != context["executable_sha256"]
          and ref["arms"].keys() == names and all(map(_hash, ref["arms"].values())), "get_d1_reference")
    link = {"registration_sha256": context["binding_sha256"], "d1_role": "L",
            "d1_reference": ref, "phase_sha256": phase_sha256}
    _need(_hash(context["binding_sha256"]) and _encode(context["admission"]) == _encode(link),
          "get_admission_link")
    return link


def _period(phase, context):
    if phase["key"].endswith("inflight_1"):
        _need(phase["rate"] is None and context["rate"] is None, "get_c1_rate")
        return None
    data = phase["rate"]
    _need(data.keys() == {"numerator", "denominator"} and all(map(_positive, data.values())) and
          _encode(data) == _encode(context["rate"]), "get_r8_rate")
    return Fraction(SECOND * data["denominator"], data["numerator"])


def _offset(ordinal, period):
    value = ordinal * period
    return (2*value.numerator + value.denominator) // (2*value.denominator)


def _check_rows(phase, context, windows, members, evidence):
    start, scored, end, drain = windows
    period = _period(phase, context)
    if period is not None:
        raw = Fraction(WARMUP + SCORED, period)
        _need(-(-raw.numerator // raw.denominator) <= MAX_SLOTS and
              _offset(MAX_SLOTS, period) >= WARMUP + SCORED, "get_r8_slot_limit")
    rows = phase["attempts"]
    count = phase["expected_count"]
    _need(_positive(count) and count <= MAX_SLOTS and count == context["expected_count"]
          and type(rows) is list and len(rows) <= count, "get_attempt_count")
    previous_done = previous_permit = start
    failed = False
    terminals, permits = [], []
    for ordinal, row in enumerate(rows):
        _need(row.keys() == ROW and _uint(row["id"]) and row["id"] == ordinal, "get_attempt_id")
        slot = row["slot"]
        _need(_uint(slot) and slot < 3 and _uint(row["owner_slot"]) and row["owner_slot"] == slot and
              _positive(row["connection_generation"]) and
              row["connection_generation"] == members[slot]["connection_generation"], "get_attempt_sdk")
        values = [row[k] for k in TIMES]
        _need(all(map(_uint, values)), "get_attempt_terminal_missing")
        planned, release, permit, sdk, reply, done = values
        due = previous_done if period is None else start + _offset(ordinal, period)
        _need(due == planned and planned <= release <= permit <= sdk <= reply <= done <= drain and
              permit < reply and permit < end and previous_permit <= permit, "get_attempt_clock")
        if period is not None:
            _need(permit < start + _offset(ordinal+1, period), "get_r8_release_missed")
        _need(row["outcome"] in ("ok", "read_refusal", "timeout", "connection_error"), "get_attempt_outcome")
        permits.append(permit)
        terminals.append(done)
        previous_done, previous_permit = done, permit
        evidence["attempts"].append(row)
        failed |= row["outcome"] != "ok"
    _need(len(rows) == count, "get_attempt_count")
    _need(not failed, "get_failed_attempt")
    _need(previous_done >= end if period is None else start + _offset(len(rows), period) >= end,
          "get_missing_release_tail")
    terminals.sort()
    max_active = max((i + 1 - bisect_right(terminals, permit) for i, permit in enumerate(permits)), default=0)
    _need(max_active <= (1 if period is None else MAX_ACTIVE), "get_active_limit")
    latencies = sorted(r["reply_ns"] - r["scheduled_ns"] for r in rows if scored <= r["scheduled_ns"] < end)
    _need(len(latencies) >= MIN_SCORED and any(r["scheduled_ns"] < scored for r in rows), "get_sample_count")
    evidence["scored"] = len(latencies)
    evidence["diagnostic_p99_ns"] = latencies[(99*len(latencies)+99)//100 - 1]
    evidence["scored_replies_in_drain"] = sum(r["reply_ns"] >= end for r in rows if scored <= r["scheduled_ns"] < end)


class PhaseWriter:
    """Collector-side event adapter. Never derive a packet time from the schedule."""
    def __init__(self, *, context, before_clock, connections, ladder_origin_ns):
        self.phase = {k: context[k] for k in (*IDENTITY, "rate", "key", "expected_count")}
        self.phase.update(kind="get", stop_reason=None, ladder_origin_ns=ladder_origin_ns,
                          clock={"before": before_clock}, windows={},
                          connections_before=connections, attempts=[])
        self.phase = json.loads(_encode(self.phase))
        self.closed = False

    def boundary(self, name, mono_ns):
        windows = self.phase["windows"]
        _need(not self.closed and len(windows) < len(WINDOWS) and name == WINDOWS[len(windows)]
              and _uint(mono_ns), "get_boundary_order")
        windows[name] = mono_ns

    def observe(self, attempt):
        _need(not self.closed and len(self.phase["attempts"]) < MAX_SLOTS, "get_closed_or_full")
        _need(_uint(attempt.get("id")), "get_attempt_id")
        self.phase["attempts"].append(dict(attempt))

    def close(self, *, after_clock, connections, stop_reason=None):
        _need(not self.closed, "get_already_closed")
        self.closed = True
        # R8 replies may complete out of order. Preserve duplicate IDs for rejection.
        self.phase["attempts"].sort(key=lambda row: row["id"])
        self.phase["clock"]["after"] = after_clock
        self.phase.update(connections_after=connections, stop_reason=stop_reason)
        raw = _encode(self.phase)
        return raw, sha256(raw).hexdigest()


def phase_receipt(phase, *, context, raw_phase, raw_sha256):
    """Preserve the validated prefix of a pinned phase and explain the first refusal."""
    receipt = {"schema_version": 1, "kind": "get_phase", "status": "stopped",
               "release_eligible": False, "publishable": False, "measurement_allowed": False,
               "requested_phase_sha256": raw_sha256 if _hash(raw_sha256) else None,
               "phase_sha256": None, "evidence": {"attempts": []}, "refusals": []}
    try:
        actual = _verify_raw(raw_phase, raw_sha256)
        receipt["phase_sha256"] = raw_sha256
        _need(type(actual) is dict and _encode(actual) == _encode(phase), "get_raw_mismatch")
        _need(actual.keys() == FIELDS and phase["kind"] == "get", "get_phase_schema")
        key = phase["key"]
        _need(key in KEYS and key == context["key"] and
              all(_hash(phase[k]) and phase[k] == context[k] for k in IDENTITY), "get_phase_identity")
        receipt.update(key=key, **{k: phase[k] for k in IDENTITY})
        windows = _windows(phase, context)
        members = _connections(phase, context, windows[0], windows[3])
        _clock(phase["clock"], context, windows[0], windows[3], phase["ladder_origin_ns"],
               phase["connections_before"]["observed_mono_ns"], phase["connections_after"]["observed_mono_ns"])
        link = _admission(context, key, raw_sha256)
        evidence = receipt["evidence"]
        evidence.update({k: phase[k] for k in ("clock", "ladder_origin_ns", "windows",
                                              "connections_before", "connections_after", "rate", "expected_count")})
        evidence["admission"] = link
        _check_rows(phase, context, windows, members, evidence)
        _need(phase["stop_reason"] is None, "get_source_stopped")
        receipt["status"] = "complete"
    except (ValueError, KeyError, TypeError, AttributeError, IndexError, UnicodeError, RecursionError) as exc:
        # Keep stable error codes and never include raw paths or data from parser errors.
        code = str(exc) if type(exc) is ValueError and re.fullmatch(r"[a-z0-9_]+", str(exc)) else "get_malformed_evidence"
        receipt["refusals"].append(code)
        receipt["evidence"].pop("diagnostic_p99_ns", None)
    # Detach the receipt from caller-owned objects before a durable writer seals it.
    return json.loads(_encode(receipt))


def validate_phase(receipt, *, context, raw_phase, raw_sha256):
    """Recount the pinned bytes against the original expectations."""
    actual = _verify_raw(raw_phase, raw_sha256)
    _need(_encode(receipt) == _encode(phase_receipt(actual, context=context, raw_phase=raw_phase,
                                               raw_sha256=raw_sha256)), "get_receipt_changed")
    return receipt["status"] == "complete"


def historical_phase_receipt(raw_phase, raw_sha256):
    """Preserve observed metadata without inventing fields absent in old phase files."""
    phase = _verify_raw(raw_phase, raw_sha256)
    measurement = phase["measurement"]
    ledger = measurement["ledger"]
    attempts = ledger["attempts"]
    _need(phase["schema_version"] == 1 and type(attempts) is list and len(attempts) <= MAX_SLOTS
          and all(type(row.get("id")) is int and row["id"] == ordinal
                  for ordinal, row in enumerate(attempts)), "get_historical_attempt_id")
    return {"schema_version": 1, "kind": "get_phase", "status": "stopped",
            "release_eligible": False, "publishable": False, "measurement_allowed": False,
            "phase_sha256": raw_sha256,
            "evidence": {"observed_rows": len(attempts), "planned_rows": ledger["planned"],
                         "drained_elapsed_ns": ledger["elapsed_ns"], "clock": measurement["clock"]},
            "refusals": ["get_clock_bracket_unobserved", "get_window_bounds_unobserved",
                         "get_sdk_generation_unobserved", "get_ladder_origin_unobserved"]}
