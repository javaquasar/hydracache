"""Independent arithmetic for the six archived synthetic owner read cells."""
import argparse
from fractions import Fraction
import gzip
from hashlib import sha256
import json
from pathlib import Path

INPUTS = Path("target/od7-pipeline-075/section-207/inputs")
LOADS = ("inflight_1", "util_50", "util_80")
SIZES = (128, 4096)


def check(valid, context):
    if not valid:
        raise ValueError(context)


def load(root, name):
    data = gzip.decompress((root/(name+".json.gz")).read_bytes())
    return json.loads(data), sha256(data).hexdigest()


def rank99(values):
    check(values and all(type(x) is int and x > 0 for x in values), "percentile population")
    return sorted(values)[-1-len(values)//100]


def bind(record, reg, keys):
    check(all(type(record[k]) is type(reg[k]) and record[k] == reg[k] for k in keys), "model identity")


def get_p99(root, size, label, reg):
    prefix = f"i5-native/{size}-{label}/"
    plan, plan_digest = load(root, prefix+"plan")
    phase, _ = load(root, prefix+"phase")
    admission, _ = load(root, prefix+"admission")
    after, _ = load(root, prefix+"placement-after")
    check(phase["plan_sha256"] == admission["plan_sha256"] == plan_digest, "plan hash binding")
    profile = phase["profile"]
    check(profile == admission["profile"] and profile["run_id"] == reg["registration_id"]
          and plan["seed"] == profile["seed"] == reg["seed"]
          and plan["payload_bytes"] == profile["payload_bytes"] == size
          and plan["phase"] == label and plan["family"] == "read" and plan["route"] == "owner"
          and plan["placement"] == profile["placement"] == admission["placement"] == after == reg["placement"],
          "plan/profile/placement binding")
    measurement = phase["measurement"]
    ledger = measurement["ledger"]
    attempts = ledger["attempts"]
    slots = plan["slots"]
    releases = measurement["dispatch"]["releases"]
    reaps = measurement["dispatch"]["reaps"]
    count = reg["samples_per_cell"]
    check(count == len(attempts) == len(slots) == len(releases) == len(reaps) == ledger["planned"] == 10_000
          and ledger["first_failure_id"] is None and measurement["stop_reason"] is None, "unfinished cell")
    check(sorted(r["id"] for r in releases) == list(range(count))
          and sorted(r["id"] for r in reaps) == list(range(count)), "release/reap ID coverage")
    values = []
    for ident, (slot, attempt) in enumerate(zip(slots, attempts, strict=True)):
        check(type(slot["id"]) is type(attempt["id"]) is int and slot["id"] == attempt["id"] == ident
              and slot["operation"] == "get"
              and slot["owner"] == slot["endpoint"] == attempt["owner_slot"] == attempt["endpoint_slot"],
              f"GET ID/route {ident}")
        first = attempt["primary"]
        stamps = [attempt["scheduled_ns"], attempt["released_ns"], attempt["permit_ns"],
                  first["start_ns"], first["reply_ns"], attempt["done_ns"]]
        check(all(type(x) is int and 0 <= x <= ledger["elapsed_ns"] for x in stamps)
              and stamps == sorted(stamps)
              and first["issue"] is None and attempt["issue"] is None and attempt["restore"] is None,
              f"GET outcome or clock {ident}")
        values.append(stamps[4]-stamps[0])
    return rank99(values)


def limits(local, idle, member):
    budget = local + 2*idle + 300_000
    margin = budget-member
    check(Fraction(budget).denominator == 1, "unexpected fractional model limit")
    return dict(local_ns=int(local), rtt_ns=idle, budget_ns=int(budget), margin_ns=int(margin),
                verdict="within_budget" if margin >= 0 else "over_budget")


def analyze(root):
    reg, _ = load(root, "registration")
    check(reg["scope"] == "synthetic" and reg["release_eligible"] is False, "non-model inputs")
    identities = ("registration_id", "roster_sha256", "build_sha256", "host_id", "network_us")
    idle, _ = load(root, "r9/idle")
    check(idle["state"] == idle["profile"] == "idle" and idle["complete"] is True, "idle R9")
    bind(idle, reg, tuple(k for k in identities if k != "host_id"))
    def pooled_r9(row):
        all_samples = []
        covered = set()
        direction_ranks = []
        for direction in row["directions"]:
            src, dst = direction["src"], direction["dst"]
            covered.add((src, dst))
            population = []
            for duration, count in direction["buckets"]:
                check(type(duration) is int and duration > 0 and type(count) is int and 0 < count <= 1667,
                      "invalid synthetic R9 bucket")
                population.extend([duration]*count)
            check(len(population) == 1667, "R9 direction sample count")
            direction_ranks.append(rank99(population))
            all_samples.extend(population)
        check(len(row["directions"]) == 6 and covered == {(a, b) for a in range(3) for b in range(3) if a != b}
              and direction_ranks == row["by_direction_ns"] and len(all_samples) == row["n"] == 10_002
              and rank99(all_samples) == row["p99_ns"], "R9 population or rank")
        return rank99(all_samples)

    idle_ns = pooled_r9(idle)
    cells = {}
    seen = {idle["run"]}
    for size, label in ((s,l) for s in SIZES for l in LOADS):
        key = f"{size}-{label}"
        d1, _ = load(root, "d1/"+key)
        bind(d1, reg, identities)
        check(d1["payload_bytes"] == size and d1["load"] == label and d1["operation"] == "get"
              and d1["paired"] is True and d1["backend"] == "LocalClientDataBackend"
              and d1["dispatch"] == "static" and d1["method_release"] == "0.74"
              and len(d1["durations_ns"]) == 10_000, "D1 population")
        local = rank99(d1["durations_ns"])
        check(local == d1["p99_ns"], "D1 rank")
        r9, _ = load(root, "r9/read-"+key)
        bind(r9, reg, tuple(k for k in identities if k != "host_id"))
        check(r9["state"] == "under_load" and r9["profile"] == "read-"+key and r9["complete"] is True
              and r9["run"] not in seen and r9["evidence_sha256"] != idle["evidence_sha256"], "loaded R9")
        seen.add(r9["run"])
        pair, _ = load(root, "background/read-"+key)
        bind(pair, reg, identities)
        check(pair["profile"] == r9["profile"] and pair["r9_run"] == r9["run"]
              and pair["r9_evidence_sha256"] == r9["evidence_sha256"]
              and pair["with_probe"]["window"] == [r9["window_start_ns"], r9["window_end_ns"]],
              "R9 and background window binding")
        for r in (r9, idle):
            check(r["n"] == 10_002 and r["rank"] == 9_902 and len(r["by_direction_ns"]) == 6
                  and min(r["by_direction_ns"]) <= r["p99_ns"] <= max(r["by_direction_ns"]),
                  "R9 summary boundaries")
        member = get_p99(root, size, label, reg)
        cells[key] = dict(samples=10_000, member_p99_ns=member,
                          paired=limits(local, idle_ns, member),
                          loaded_instead_of_idle=limits(local, pooled_r9(r9), member))
    locals_ = [item["paired"]["local_ns"] for item in cells.values()]
    aggregate = {"min": min(locals_), "max": max(locals_), "mean": Fraction(sum(locals_), len(locals_))}
    flips = {name: [] for name in (*aggregate, "loaded_instead_of_idle")}
    for key, cell in cells.items():
        cell["shared_local_substitutions"] = {
            name: limits(value, idle_ns, cell["member_p99_ns"]) for name, value in aggregate.items()}
        for name, scenario in (*cell["shared_local_substitutions"].items(),
                               ("loaded_instead_of_idle", cell["loaded_instead_of_idle"])):
            if cell["paired"]["verdict"] != scenario["verdict"]:
                flips[name].append(key)
    expected_margins = (1, 0, -1, -1, 0, 1)
    check(tuple(cell["paired"]["margin_ns"] for cell in cells.values()) == expected_margins,
          "unexpected independent boundary results")
    return dict(scope="model_only", release_eligible=False, publishable=False, validated_get_ids=60_000,
                r9_input_kind="archived_model_buckets", cells=cells, verdict_flips=flips)


def export(dest):
    result = analyze(INPUTS)
    with (dest/"independent-arithmetic.json").open("x", encoding="utf-8", newline="\n") as file:
        json.dump(result, file, sort_keys=True, indent=2)
        file.write("\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    export(parser.parse_args().destination)

