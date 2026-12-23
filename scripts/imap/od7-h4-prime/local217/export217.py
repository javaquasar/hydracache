"""Recount an explicit virtual export without invoking the issuer or any stand."""
from hashlib import sha256
from pathlib import Path
import argparse
import json

import independent217
import raw217
from raw217 import g, require

ORIGIN = 1_000_000_000
GENERATIONS = [11, 22, 33]
PLANS = {
    "c1": ("128-inflight_1", None),
    "r8": ("4096-util_50", None),
    "refusal": ("128-util_80", "read_refusal"),
    "external_stop": ("128-util_80", "external_stop"),
    "missing_terminal": ("128-inflight_1", "drain_timeout"),
}


def pin(raw):
    return sha256(raw).hexdigest()


def virtual_observations(key):
    """Fixed test clock and SDK identities. No stand credentials or D1 evidence."""
    def sample(mono):
        return dict(mono_before_ns=mono-10, unix_ns=mono+100*g.SECOND, mono_after_ns=mono+10)

    peers = [dict(pid=10+i, slot=i, process_start_ticks=200+i,
                  connection_generation=gen, accepted_mono_ns=ORIGIN-500,
                  server_inode=501+i, client_inode=601+i) for i,gen in enumerate(GENERATIONS)]
    return dict(origin="virtual", key=key, ladder_origin_ns=ORIGIN, warmup_start_ns=ORIGIN,
                rate=None if key.endswith("inflight_1") else dict(numerator=500, denominator=1),
                clock=dict(before=sample(ORIGIN-1000), after=sample(ORIGIN+34*g.SECOND)),
                valid_from_unix_ms=100000, expires_unix_ms=140000, connections=peers,
                connections_before=dict(members=peers, observed_mono_ns=ORIGIN-100),
                connections_after=dict(members=peers, observed_mono_ns=ORIGIN+33*g.SECOND),
                routes=[i % 3 for i in range(g.MAX_SLOTS)],
                **{k:pin(("virtual-only-"+k).encode()) for k in g.IDENTITY})


def save(path, raw):
    with path.open("xb") as stream:
        stream.write(raw)
    require(path.read_bytes() == raw, "readback")
    return pin(raw)


def collect(source, digest, output):
    native = g._verify_raw(source.read_bytes(), digest)
    require(native.keys() == PLANS.keys(), "unexpected_cases")
    output.mkdir()
    records = {}
    pins = {case: save(output/(case+".json"), g._encode(native[case])) for case in PLANS}
    for case,(key,stop) in PLANS.items():
        data = (output/(case+".json")).read_bytes()
        require(pin(data) == pins[case], "native_case_changed")
        obs = g._encode(virtual_observations(key))
        obs_pin = save(output/(case+".observations.json"), obs)
        result, phase = raw217.translate(data, pins[case], obs, obs_pin)
        save(output/(case+".receipt.json"), g._encode(result))
        if phase is not None:
            require(save(output/(case+".phase.json"),phase) == result["phase_sha256"], "raw_phase_pin")
        check = independent217.audit(independent217.decode(data), generations=GENERATIONS,
                                     expected_key=key, ladder_origin=ORIGIN, round_robin_slots=True,
                                     expected_rate=None if key.endswith("inflight_1") else (500,1))
        require(check["stop_reason"] == result["stop_reason"] == stop, "wrong_stop")
        require(check["issued"] == result["issued"], "issue_disagreement")
        if stop is None:
            require(result["status"] == "raw_complete" and phase is not None, "raw_not_complete")
            for name in ("rank", "scored_starts", "scored_replies_in_drain", "diagnostic_p99_ns",
                         "expected_count", "reordered_completions"):
                require(result[name] == check[name], "independent_" + name)
        else:
            require(phase is None and result["status"] == "stopped" and check["diagnostic_p99_ns"] is None,
                    "published_stopped_rank")
        records[case] = dict(receipt=result, independent=check)
    summary = dict(source_sha256=digest, origin="virtual", cases=records, **raw217.LOCKED)
    print(save(output/"recount.json", g._encode(summary)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("digest")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    collect(args.source, args.digest, args.output)
