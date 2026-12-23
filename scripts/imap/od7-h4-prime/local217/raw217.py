"""Translate a pinned native issue ledger into §214 raw bytes. No admission or live driver."""
from fractions import Fraction
from hashlib import sha256
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "local214"))
import get214 as g


LOCKED = dict(measurement_allowed=False, publishable=False, release_eligible=False,
              budget=None, margin=None, verdict=None, L=None, R=None)
NATIVE = {"key", "rate", "ladder_origin_ns", "windows", "observed_windows", "attempts",
          "stop_reason", "first_stop_ns", "issued", "expected_count"}


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def expected(rows, rate, start, end):
    """Count eligible starts, never infer C1 length from the number of replies."""
    if rate is not None:
        period = Fraction(g.SECOND * rate["denominator"], rate["numerator"])
        # Half-up rounding of the absolute slot offset. A slot exactly at end is excluded.
        raw = Fraction(2 * (end-start) - 1, 2) / period
        return -(-raw.numerator // raw.denominator)
    due = start
    count = 0
    while due < end:
        require(count < g.MAX_SLOTS, "c1_slot_limit")
        require(count < len(rows), "c1_missing_start")
        row = rows[count]
        require(row["id"] == count and row["scheduled_ns"] == due, "c1_due")
        done = row["done_ns"]
        require(g._uint(done) and done > due, "c1_no_progress")
        due = done
        count += 1
    return count


def translate(native_bytes, native_pin, observation_bytes, observation_pin):
    """Pins come from outside the payload. Failures retain the original native file."""
    receipt = dict(LOCKED, scope="raw_only", status="stopped", source_sha256=native_pin,
                   observations_sha256=observation_pin, phase_sha256=None, refusals=[])
    raw = None
    try:
        n = g._verify_raw(native_bytes, native_pin)
        obs = g._verify_raw(observation_bytes, observation_pin)
        require(type(n) is dict and n.keys() == NATIVE, "native_schema")
        require(type(obs) is dict and obs.keys() == {
            *g.IDENTITY, "key", "rate", "ladder_origin_ns", "valid_from_unix_ms",
            "expires_unix_ms", "connections", "connections_before", "connections_after",
            "clock", "warmup_start_ns", "routes", "origin"}, "observation_schema")
        require(obs["origin"] in ("virtual", "recorded"), "source_kind")
        receipt["origin"] = obs["origin"]
        require(all(g._hash(obs[k]) for k in g.IDENTITY), "identity")
        require(n["key"] in g.KEYS and n["key"] == obs["key"]
                and g._encode(n["rate"]) == g._encode(obs["rate"])
                and n["ladder_origin_ns"] == obs["ladder_origin_ns"], "wrong_plan")
        rows = n["attempts"]
        require(type(rows) is list and len(rows) <= g.MAX_SLOTS, "slot_limit")
        require(g._uint(n["issued"]) and n["issued"] <= g.MAX_SLOTS, "issued")
        receipt.update(key=n["key"], issued=n["issued"], first_stop_ns=n["first_stop_ns"], terminals=sum(
            r.get("done_ns") is not None for r in rows), stop_reason=n["stop_reason"])
        if n["stop_reason"] is not None:
            require(type(n["stop_reason"]) is str and n["stop_reason"], "invalid_stop")
            at = n["first_stop_ns"]
            require(g._uint(at) and at >= obs["warmup_start_ns"] and len(rows) == n["issued"]
                    and all(g._uint(r["permit_ns"]) and r["permit_ns"] <= at
                            and (r["sdk_start_ns"] is None or
                                 g._uint(r["sdk_start_ns"]) and r["sdk_start_ns"] <= at)
                            for r in rows), "activity_after_stop")
            receipt["refusals"].append("native_stopped")
            return receipt, None
        require(n["first_stop_ns"] is None, "concealed_stop")
        require(n["issued"] == len(rows) and g._positive(n["expected_count"]), "count")
        windows = n["windows"]
        actual = n["observed_windows"]
        require(windows.keys() == actual.keys() == set(g.WINDOWS), "windows")
        start, scored, end, drain = bounds = g._windows(n, obs)
        seen = [actual[k] for k in g.WINDOWS]
        require(all(map(g._uint, seen)) and seen == sorted(seen)
                and start == obs["warmup_start_ns"] == seen[0]
                and scored <= seen[1] < end and end <= seen[2] <= drain == seen[3],
                "observed_bounds")
        receipt["observed_windows"] = actual
        receipt["observation_lag_ns"] = {name: actual[name] - windows[name] for name in g.WINDOWS}
        require(all(type(r) is dict and r.keys() == g.ROW and g._uint(r["id"]) for r in rows),
                "row_schema")
        ordered = sorted(rows, key=lambda x: x["id"])
        require(all(r["id"] == i for i, r in enumerate(ordered)), "missing_or_duplicate")
        # A late CPU wake does not move the registered scoring interval. The
        # issuer records the crossing before releasing anything at/after it.
        require(all(g._uint(r["release_ns"]) and (r["release_ns"] < scored or
                    r["release_ns"] >= seen[1]) for r in rows), "release_before_observation")
        require(all(g._uint(r["sdk_start_ns"]) and r["sdk_start_ns"] < end for r in rows),
                "sdk_after_cutoff")
        g._period(n, obs)
        count = expected(ordered, n["rate"], start, end)
        require(count == n["expected_count"] == n["issued"], "incomplete_release")
        routes = obs["routes"]
        require(type(routes) is list and count <= len(routes) <= g.MAX_SLOTS
                and all(g._uint(routes[i]) and routes[i] == r["slot"]
                        for i,r in enumerate(ordered)), "foreign_schedule")
        context = dict(obs, expected_count=count)
        writer = g.PhaseWriter(context=context, before_clock=obs["clock"]["before"],
                               connections=obs["connections_before"], ladder_origin_ns=n["ladder_origin_ns"])
        for name in g.WINDOWS:
            writer.boundary(name, windows[name])
        for r in rows:
            writer.observe(r)
        raw, pin = writer.close(after_clock=obs["clock"]["after"], connections=obs["connections_after"])
        phase = g._verify_raw(raw, pin)
        members = g._connections(phase, context, start, drain)
        g._clock(phase["clock"], context, start, drain, phase["ladder_origin_ns"],
                 phase["connections_before"]["observed_mono_ns"],
                 phase["connections_after"]["observed_mono_ns"])
        # No D1 reference is constructed. The §214 admitted join stays untouched.
        evidence = {"attempts": []}
        g._check_rows(phase, context, bounds, members, evidence)
        receipt.update(status="raw_complete", phase_sha256=pin, expected_count=count,
                       scored_starts=evidence["scored"], rank=(99*evidence["scored"]+99)//100,
                       diagnostic_p99_ns=evidence["diagnostic_p99_ns"],
                       scored_replies_in_drain=evidence["scored_replies_in_drain"],
                       reordered_completions=any(r["id"] != i for i,r in enumerate(rows)))
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, ArithmeticError,
            RecursionError) as exc:
        receipt["refusals"].append(str(exc) if type(exc) is ValueError and
                                   str(exc).isidentifier() else "invalid_input")
        raw = None
    return receipt, raw
