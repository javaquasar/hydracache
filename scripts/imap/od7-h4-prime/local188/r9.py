"""Independent OD-7 R9 local reader. No release writer and no network access."""
from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import re
import struct
from bisect import bisect_left, bisect_right
from pathlib import Path

SEC = 1_000_000_000
TIMEOUT = 100_000_000
WINDOW = 30 * SEC
STEP = 2_500_000
FIRST = 2_500_000_000
EDGES = tuple(itertools.permutations(range(3), 2))
N = 1667 * len(EDGES)
STAGES = (("preflight", 6), ("warmup", 12), ("measurement", N))
READ = {f"read-{size}-{load}" for size in (128, 4096) for load in ("inflight_1", "util_50", "util_80")}
WRITE = "write-128-util_50"


def need(ok, what):
    if not ok:
        raise ValueError(what)


def integer(x, name):
    need(type(x) is int and 0 <= x < 2**64, name)
    return x


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def encoded(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def unique(pairs):
    obj = dict(pairs)
    need(len(pairs) == len(obj), "duplicate JSON key")
    return obj


def read(path):
    return json.loads(path.read_bytes(), object_pairs_hook=unique)


def rank(values, pct=99):
    return sorted(values)[(len(values) * pct + 99) // 100 - 1]


def verify_binding(binding):
    for k in ("registration_id", "roster_sha256", "build_sha256"):
        need(re.fullmatch(r"[a-f0-9]{64}", binding[k]), k)
    need(binding["build_matches_registration"] is True, "build binding")
    need(binding["same_process_clock"] is True, "missing common clock")
    need(len(binding["member_generations"]) == 3 and
         all(integer(i, "generation") > 0 for i in binding["member_generations"]), "member generations")
    need(binding["live_background"] is False, "local reader cannot admit live load")
    kind = binding["kind"]
    need(kind in ("local_tls", "constructed"), "source")
    net = integer(binding["network_us"], "network")
    need((kind == "local_tls" and net == 0) or (kind == "constructed" and net in (200, 500, 1000)), "network setting")


def validate_probes(series, binding, base, loaded):
    """Match every ID to an external choice of run, state, ordinal and direction."""
    verify_binding(binding)
    need(type(loaded) is bool and 0 < integer(base, "run") < 2**64-2, "run/state")
    need(type(series) is list and len(series) == 3, "missing phase")
    by_edge = [[] for _ in EDGES]
    first, last = WINDOW, 0
    latency, delayed, from_plan = [], [], []
    for offset, (section, (stage, count)) in enumerate(zip(series, STAGES)):
        run = base + offset
        need(section["binding_sha256"] == digest(encoded(binding)), "phase binding")
        need(section["stage"] == stage and section["loaded"] is loaded and
             integer(section["run"], "run") == run, "stage mismatch")
        need(section["stopped"] is None, "stopped")
        samples = section["samples"]
        need(type(samples) is list and len(samples) == count, "probe count")
        previous_end = [0] * 6
        previous_start = 0
        for seq, row in enumerate(samples):
            edge = seq % 6
            a, b = EDGES[edge]
            need(row["issue"] is None and integer(row["id"], "id") == seq and
                 integer(row["from"], "sender") == a and integer(row["to"], "receiver") == b, "probe identity")
            for reply, key in enumerate(("request", "response")):
                wire = row[key]
                need(type(wire) is list and len(wire) == 64 and
                     all(type(octet) is int and 0 <= octet <= 255 for octet in wire), "64 bytes")
                expected = struct.pack(">8sQQBBBB36x", b"OD7RTTv1", run, seq, a, b, loaded, reply)
                need(bytes(wire) == expected, "probe body")
            t = integer(row["sent_ns"], "actual start")
            end = integer(row["received_ns"], "verified reply")
            planned = FIRST + seq * STEP if stage == "measurement" else 0
            need(integer(row["planned_ns"], "plan") == planned and planned <= t and
                 previous_start <= t and 0 < end-t <= TIMEOUT, "probe clock/deadline")
            previous_start = t
            if stage != "measurement":
                need(t >= max(previous_end), "excluded phases must be sequential")
                previous_end[edge] = end
                continue
            need(previous_end[edge] <= planned and t-planned < STEP * 6 and end <= WINDOW, "direction busy or window")
            previous_end[edge] = end
            first, last = min(t, first), max(end, last)
            latency.append(end-t)
            delayed.append(t-planned)
            from_plan.append(end-planned)
            by_edge[edge].append(end-t)
    need(last-first >= WINDOW//2 and all(len(v) == 1667 for v in by_edge), "short/imbalanced")
    return dict(n=len(latency), run=base+2, state="under_load" if loaded else "idle",
                rank=(99*N+99)//100, p99_ns=rank(latency), p50_ns=rank(latency, 50),
                by_direction_ns=[rank(a) for a in by_edge], direction_rank=1651,
                worst_direction_ns=max(map(rank, by_edge)), delay_p99_ns=rank(delayed),
                planned_to_reply_p99_ns=rank(from_plan), window_start_ns=0, window_end_ns=WINDOW,
                probe_first_ns=first, probe_last_ns=last, direction_counts=list(map(len, by_edge)))


def check_load(rows, result, milli_rate, profile, paired_control=None):
    """Times are relative to warmup start. Admit only complete 32 s local controls."""
    need(profile in READ | {WRITE}, "background profile")
    need(0 < integer(milli_rate, "target") and 32*milli_rate <= 100_000*1000, "slot ceiling")
    need(type(rows) is list and 0 < len(rows) <= 100_000, "missing or excessive load")
    closed = profile.endswith("inflight_1")
    if closed:
        need(paired_control is not None, "missing unprobed C1 sequence")
        anchor = _times(paired_control, True)
        _slice(anchor, 2*SEC, 32*SEC, milli_rate, 20)
    admissions, completions = _times(rows, closed)
    if not closed:
        count = (32*milli_rate+999)//1000
        def at(i):
            return (i * SEC * 1000 + milli_rate//2)//milli_rate
        while count and at(count-1) >= 32*SEC:
            count -= 1
        while at(count) < 32*SEC:
            count += 1
        need(count == len(rows) and count <= 100_000, "rounded slots")
        need(all(integer(row["planned_ns"], "planned") == at(i) <= row["permit_ns"]
                 for i, row in enumerate(rows)), "load schedule")
    a = 2*SEC + result["probe_first_ns"]
    b = 2*SEC + result["probe_last_ns"]
    need(2*SEC <= a < b <= 32*SEC and b-a >= 15*SEC, "invalid overlap")
    timeline = (admissions, completions)
    warm = _slice(timeline, 0, 2*SEC, milli_rate, 4, enforce_rate=False)
    full = _slice(timeline, 2*SEC, 32*SEC, milli_rate, 20)
    need(full["end_active"] - full["start_active"] <= 4, "background growth")
    span = _slice(timeline, a, b, milli_rate, 1)
    edges = [a + (b-a)*i//5 for i in range(6)]
    fifths = [_slice(timeline, x, y, milli_rate, 1) for x, y in zip(edges, edges[1:])]
    need(sum(s["completed"] for s in fifths) == span["completed"], "slice balance")
    drain = len(completions)-bisect_left(completions, 32*SEC)
    need(drain == full["end_active"], "missing drain")
    return dict(warmup=warm, full=full, span=span, fifths=fifths, drain=drain)


def _times(rows, closed):
    need(type(rows) is list and 0 < len(rows) <= 100_000, "background size")
    admissions, completions = [], []
    for i, row in enumerate(rows):
        need(integer(row["id"], "background ID") == i and row["ok"] is True, "background outcome")
        a = integer(row["permit_ns"], "admission")
        b = integer(row["done_ns"], "completion")
        need(a < b and a < 32*SEC and (not i or a >= admissions[-1]), "admission order")
        need(not closed or not i or a >= completions[-1], "C1 concurrency")
        admissions.append(a)
        completions.append(b)
    completions.sort()
    need(all(i+1-bisect_right(completions, a) <= 1024 for i, a in enumerate(admissions)),
         "background in-flight limit")
    return admissions, completions


def _slice(times, a, b, milli_rate, minimum, enforce_rate=True):
    starts, ends = times
    x, y = bisect_left(starts, a), bisect_left(starts, b)
    u, v = bisect_left(ends, a), bisect_left(ends, b)
    need(v-u >= minimum and x >= u and y >= v, "low completions")
    if enforce_rate:
        expected = milli_rate*(b-a)
        need(abs((v-u)*SEC*1000 - expected)*10 <= expected, "background rate")
    return dict(begin_ns=a, end_ns=b, admitted=y-x, completed=v-u, start_active=x-u, end_active=y-v)


def assemble(series, binding, base, profile, background=None, source_sha256=None):
    """Clock and operating conditions remain separate from raw transport validity."""
    need(profile in READ | {WRITE, "idle", "wire-only"}, "profile")
    loaded = profile != "idle"
    data = validate_probes(series, binding, base, loaded)
    out = {k: binding[k] for k in ("registration_id", "roster_sha256", "build_sha256", "network_us")}
    out.update(data)
    out.update(scope="local_control", profile=profile, complete=False, transport_complete=True,
               member_rtt_qualified=False, budget_input_ns=None, release_eligible=False)
    if background is not None:
        need(binding["kind"] == "constructed" and profile in READ | {WRITE}, "background provenance")
        need(background["profile"] == profile and background["run"] == data["run"], "background run")
        for key in ("registration_id", "build_sha256", "roster_sha256", "network_us"):
            need(binding[key] == background[key], "unbound background")
        rate = integer(background["rate_milli"], "rate")
        sat = integer(background["fresh_saturation_milli"], "saturation")
        need(sat > 0 and bool(background["ladder_id"]), "missing saturation")
        if not profile.endswith("inflight_1"):
            util = 80 if profile.endswith("util_80") else 50
            need(100 * rate == util * sat, "background target")
        out["overlap"] = check_load(background["rows"], data, rate, profile, background.get("paired_control"))
    if binding["kind"] == "local_tls":
        out["withheld"] = ["local TLS identities only", "no measured IMap background" if loaded else "no network profile"]
    else:
        need(not loaded or background is not None, "missing load")
        need(loaded or data["p50_ns"]*10 >= binding["network_us"]*9000, "idle network floor")
        out["complete"] = True
        out["withheld"] = ["constructed calculation input"]
    out["evidence_sha256"] = digest(encoded([binding, source_sha256 or digest(encoded(series)), background]))
    return out


def replay(folder, output):
    output.mkdir(exist_ok=False, parents=True)
    binding = read(folder/"binding.json")
    need(encoded(binding) == (folder/"binding.json").read_bytes(), "non-canonical binding")
    reports = {}
    for stem, base, profile in (("idle", 31, "idle"), ("under_load", 41, "wire-only"), ("disabled", 51, "idle")):
        path = folder / (stem + ".json")
        try:
            raw = path.read_bytes()
            series = json.loads(raw, object_pairs_hook=unique)
            if stem == "disabled":
                need(len(series) == 1 and series[0]["binding_sha256"] == digest(encoded(binding))
                     and series[0]["loaded"] is False, "refusal binding")
                result = {"transport_complete": False, "member_rtt_qualified": False,
                          "release_eligible": False, "budget_input_ns": None, "reason": "disabled"}
            else:
                result = assemble(series, binding, base, profile, source_sha256=digest(raw))
        except (OSError, KeyError, ValueError, TypeError, IndexError, OverflowError) as error:
            result = {"transport_complete": False, "member_rtt_qualified": False,
                      "release_eligible": False, "budget_input_ns": None, "reason": str(error)}
        result["input_sha256"] = digest(path.read_bytes()) if path.is_file() else None
        reports[stem] = result
    (output/"replay.json").write_bytes(json.dumps(reports, indent=2).encode()+b"\n")
    for name, result in reports.items():
        print(name, result.get("n"), result.get("p99_ns"), result.get("reason", "transport complete"))
    need(reports["idle"]["transport_complete"] and reports["under_load"]["transport_complete"], "incomplete TLS control")
    disabled = read(folder/"disabled.json")
    need(not reports["disabled"]["transport_complete"] and reports["disabled"]["reason"] == "disabled"
         and len(disabled) == 1 and
         disabled[0]["stage"] == "preflight" and disabled[0]["run"] == 51 and
         disabled[0]["stopped"] == "disabled" and disabled[0]["samples"] == [],
         "missing preflight refusal")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    replay(args.folder, args.output)
