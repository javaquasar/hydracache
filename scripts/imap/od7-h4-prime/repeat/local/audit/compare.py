"""Compare corresponding arms of two independently audited full loopback trials."""
import argparse
import json
from pathlib import Path

from local_audit import check, sha


def read(path):
    body = path.read_bytes()
    return json.loads(body), sha(body)


def compare(control, candidate):
    check(control["mode"] == "legacy" and candidate["mode"] == "buffered", "expected legacy then buffered")
    fields = ("mask", "order", "shape", "owner_map_sha256", "plans", "measured", "warmup", "build",
              "overlay_sha256", "family")
    check(all(control[field] == candidate[field] for field in fields), "different registered inputs")
    check(control["shape"] == "full" and
          all(r["qualification"] is False and r["status"] in {"verified", "not_admitted"}
              for r in (control, candidate)), "comparison requires two complete audited full trials")
    results = {}
    for arm in "AB":
        field = f"{arm.lower()}_p99_ns"
        ranks = {}
        for role, pop in control["six_p99"].items():
            for kind, first in pop.items():
                second = candidate["six_p99"][role][kind]
                check(first["count_per_arm"] == second["count_per_arm"], "unequal rank denominators")
                a, b = first[field], second[field]
                ranks[f"{role}/{kind}"] = dict(legacy_ns=a, buffered_ns=b, n=first["count_per_arm"],
                                                within_5_percent=a > 0 and 20 * abs(b - a) <= a)
        a, b = [sum(r["cpu_ticks"][arm].values()) for r in (control, candidate)]
        results[arm] = dict(p99=ranks, legacy_cpu_ticks=a, buffered_cpu_ticks=b,
                            cpu_upper_bound=a > 32 and 5 * (b + 32) <= 6 * (a - 32))
    return dict(control=control["tag"], candidate=candidate["tag"], qualification=False, arms=results)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("legacy", type=Path)
    cli.add_argument("buffered", type=Path)
    cli.add_argument("--result", required=True, type=Path)
    args = cli.parse_args()
    control, first_pin = read(args.legacy)
    candidate, second_pin = read(args.buffered)
    result = compare(control, candidate)
    result.update(control_audit_sha256=first_pin, candidate_audit_sha256=second_pin)
    with args.result.open("x", encoding="utf-8") as file:
        json.dump(result, file, indent=2, sort_keys=True)
        file.write("\n")
