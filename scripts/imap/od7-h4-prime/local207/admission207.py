"""Synthetic-only I5 decision model. Never writes a runner or qualification report."""
from hashlib import sha256
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "local188"))
from i5_cells import CANONICAL, analyze
from i5_common import Evidence, LOADS, SIZES, need, rank, same_fields, uint
from i5_examples import registration
from i5_pair import r9_summary

BASE = Path("target/od7-pipeline-075/section-207")
INPUTS = BASE / "inputs"
KEYS = tuple(f"{size}-{load}" for size in SIZES for load in LOADS)
WINDOWS = ("idle", CANONICAL, *("read-" + key for key in KEYS))
BUDGET = Path("docs/testing/imap/0.75/latency-budget.json")
ROUTES = ((0, 1), (0, 2), (1, 0), (1, 2), (2, 0), (2, 1))


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                             allow_nan=False).encode()).hexdigest()


def pins():
    raw = Path(__file__).with_name("pins207.json").read_bytes().replace(b"\r\n", b"\n")
    need(sha256(raw).hexdigest() == "f648a909ac8cd8273e99206f5b7b5a134b36792b7e666e062fae68bacba390f7",
         "model reference hashes")
    return json.loads(raw)


class Pinned(Evidence):
    def __init__(self, path):
        super().__init__(path)
        self.expected = pins()
        self.seen = {}

    def read(self, name, with_hash=False):
        data, fingerprint = super().read(name, with_hash=True)
        need(self.expected[name] == fingerprint, f"content mismatch {name}")
        self.seen[name] = fingerprint
        return (data, fingerprint) if with_hash else data


def phase_capacity(pairs):
    need(len(pairs) == len(set(pairs)), "phase alias")
    need(len(pairs) <= 32, "phase capacity")
    return len(pairs)


def r9_check(row, reg, label):
    summary = r9_summary(row, reg, label)
    same_fields(row, dict(transport="authenticated_member_rpc", request_bytes=64, reply_bytes=64,
                          period_per_direction_ns=15000000, deadline_ns=100000000,
                          failed=0, late=0, valid_through_end=True), "R9")
    need(len(row["directions"]) == 6, "direction count")
    pooled = []
    for route, q, ref in zip(ROUTES, row["directions"], summary["directions_p99_ns"]):
        same_fields(q, dict(src=route[0], dst=route[1]), "direction")
        samples = []
        for value, n in q["buckets"]:
            need(0 < uint(value, "latency") <= row["deadline_ns"] and
                 0 < uint(n, "count") <= 1667 - len(samples), "bucket")
            samples.extend([value] * n)
        need(len(samples) == 1667 and rank(samples) == (1651, ref), "directional rank")
        pooled.extend(samples)
    need(rank(pooled) == (9902, summary["p99_ns"]) and
         rank(pooled, 50)[1] == row["p50_ns"], "pooled rank")
    return summary


def ordering(pair, window, previous_end, earliest):
    off_start, off_end = pair["control"]["window"]
    on_start, on_end = pair["with_probe"]["window"]
    need((on_start, on_end) == window, "R9 and ON window")
    need(off_start - 2000000000 >= earliest, "background before ladder or GET drain")
    need(off_start - 2000000000 >= previous_end, "background overlaps previous window")
    need(max(off_end, max(x[4] for x in pair["control"]["attempts"])) <= on_start - 2000000000,
         "OFF drain overlaps ON warmup")
    return max(on_end, max(x[4] for x in pair["with_probe"]["attempts"]))


def replay(path=INPUTS):
    evidence = Pinned(path)
    reg = evidence.read("registration.json")
    need(digest(reg) == digest(registration()), "registration")
    report = analyze(evidence)
    need(not report["problems"] and all(not row["missing"] for row in report["cells"].values()),
         "incomplete raw replay")
    phases = []
    end = 0
    for label in WINDOWS:
        window = r9_check(evidence.read(f"r9/{label}.json"), reg, label)
        run = window["run"]
        start, stop = window["window"]
        need(run >= 3 and start >= end, "overlap or incomplete stages")
        phases.extend((i, label != "idle") for i in range(run - 2, run + 1))
        if label == "idle":
            end = stop
        else:
            pair = evidence.read(f"background/{label}.json")
            earliest = 0
            if label.startswith("read-"):
                key = label[5:]
                cell = report["cells"][key]["observation"]
                earliest = max(report["ladders"][key.split("-")[0]]["absolute_end_ns"],
                               cell["clock_start_ns"] + cell["drained_elapsed_ns"])
            end = ordering(pair, window["window"], end, earliest)
    report["phase_slots_per_direction"] = phase_capacity(phases)
    need(evidence.seen == evidence.expected, "missing receipt")
    need({p.relative_to(path).as_posix() for p in path.rglob("*") if p.is_file()} ==
         set(evidence.files), "unregistered file")
    return report


def subject(reg):
    return {k: reg[k] for k in ("registration_id", "host_id", "build_sha256", "roster_sha256",
                                "network_us", "candidate", "operation", "route", "seed")}


def controls():
    # Defined assumptions for a model, not an implementation of the .74 bootstrap.
    return dict(backend="LocalClientDataBackend", method="0.74", dispatch="static",
                aa_pairs=6, ab_pairs=6, intervals_accepted=True, allocation_gate=True,
                process_cpu_gate=True, paired_admission=True)


def observer():
    return dict(kind="R9", off_off=[[100000, x] for x in (95000, 105000, 99000, 100000)],
                off_on=[[100000, 101000], [101000, 100000]], owner_cost_decision="model_accepted",
                profiles=list(WINDOWS[1:]), same_candidate=True)


def model(report):
    files = pins()
    identity = subject(registration())
    cells = {}
    for key in KEYS:
        size = key.split("-")[0]
        cell = report["cells"][key]
        cells[key] = dict(subject=identity.copy(), key=key,
                          phase=files[f"i5-native/{key}/phase.json"],
                          ladder=files[f"i5-native/{size}-saturation.json"],
                          d1=files[f"d1/{key}.json"], method=controls(),
                          loaded=files[f"r9/read-{key}.json"],
                          background=files[f"background/read-{key}.json"],
                          get_ns=cell["observation"]["p99_ns"], local_ns=cell["d1"]["p99_ns"])
    return dict(scope="synthetic", release_eligible=False, subject=identity, cells=cells,
                source_manifest=digest(files), journal=files["journal.json"],
                idle=files["r9/idle.json"], canonical=files[f"r9/{CANONICAL}.json"],
                write_background=files[f"background/{CANONICAL}.json"],
                observer=observer(), phases=report["phase_slots_per_direction"])


def check_observer(row):
    need(row["kind"] == "R9" and row["same_candidate"] is True, "observer identity")
    need(row["profiles"] == list(WINDOWS[1:]), "observer profiles")
    aa = row["off_off"]
    need(len(aa) == 4, "four OFF/OFF pairs")
    for a, b in aa:
        need(uint(a, "OFF") and uint(b, "OFF") and 100 * abs(b - a) <= 5 * a, "OFF/OFF")
    need(len(row["off_on"]) > 0 and all(uint(a, "OFF") and uint(b, "ON")
                                        for a, b in row["off_on"]), "OFF/ON")
    need(row["owner_cost_decision"] == "model_accepted", "cost decision")
    need(digest(row) == digest(observer()), "unbound cost data")


def incomplete(reason):
    return dict(scope="model_only", status="incomplete", publishable=False, release_eligible=False,
                reason=reason, cells={k: dict(budget_ns=None, margin_ns=None, verdict=None)
                                     for k in KEYS})


def evaluate(bundle, report):
    # The reference comes only from replay(), independently of the submitted join.
    try:
        expected = model(report)
        need(set(bundle) == set(expected), "bundle fields")
        same_fields(bundle, {k: v for k, v in expected.items() if k not in ("observer", "cells")},
                    "model")
        check_observer(bundle["observer"])
        need(set(bundle["cells"]) == set(KEYS), "six cells")
        contract = json.loads(BUDGET.read_bytes())
        family, = [f for f in contract["families"] if f["id"] == "read"]
        same_fields(family, dict(k=1.0, n_owner=2, f=0, c_us=300, reference_ceiling_us=2000),
                    "read contract")
        results = {}
        for key in KEYS:
            cell = bundle["cells"][key]
            need(set(cell) == set(expected["cells"][key]), f"{key} fields")
            same_fields(cell, expected["cells"][key], key)
            row = report["cells"][key]
            local, measured = cell["local_ns"], cell["get_ns"]
            idle, loaded = row["r9_idle"]["p99_ns"], row["r9_loaded"]["p99_ns"]
            disk = row["journal"]["fsync_p99_ns"]
            limit = local + 2 * idle + 300000
            margin = limit - measured
            need(margin == row["margin_ns"], "§188 disagreement")
            results[key] = dict(local_ns=local, get_ns=measured, idle_ns=idle, loaded_ns=loaded,
                                fsync_ns=disk, budget_ns=limit, margin_ns=margin,
                                verdict="pass" if margin >= 0 else "miss",
                                claim_withheld=measured > 2000000)
        return dict(scope="model_only", status="complete", publishable=False, release_eligible=False,
                    cells=results)
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, OSError) as exc:
        return incomplete(str(exc))


def run(path=INPUTS):
    try:
        report = replay(path)
        return evaluate(model(report), report)
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, OSError, EOFError) as exc:
        return incomplete(str(exc))
