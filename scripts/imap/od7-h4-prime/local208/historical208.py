"""Offline mirrors of a few v1 xtask controls, never a release reader."""
from copy import deepcopy
from itertools import product
import json
from pathlib import Path

DOCS = Path("docs/testing/imap/0.75")
BUDGET = json.loads((DOCS / "latency-budget.json").read_bytes())
FAMILIES = {r["id"]: r for r in BUDGET["families"]}
KEYS = tuple(product(FAMILIES, ("owner", "non_owner"),
                     ("inflight_1", "util_50", "util_80"), (128, 4096)))


def need(ok, message):
    if not ok:
        raise ValueError(message)


def example():
    # Mirrors crates/xtask/tests/imap_latency_budget_075.rs::report(400.0).
    # In v1 this RTT constant tests arithmetic only, not the runner's floor.
    rows = [dict(family=f, endpoint=e, load_point=l, payload_bytes=b,
                 samples=10000, member_p99_us=400.0) for f, e, l, b in KEYS]
    return dict(release="0.75", report_version=1, host_layout="single_host",
                source_commit="0123456789abcdef", local_baseline_source="d1/receipt.json",
                storage=dict(journal="persistent", tmpfs=False),
                runs=[dict(emulated_rtt_us=r, local_p99_us=3.0, cells=deepcopy(rows),
                           rtt=dict(p99_us=100.0, samples=10000, under_load_p99_us=150.0,
                                    under_load_samples=10000, conditions=["idle", "under_load"]),
                           fsync=dict(p99_us=200.0, samples=10000, payload_bytes=4096))
                      for r in (200, 500, 1000)])


def historical(row):
    """Deliberately narrow v1 test subset, separate from the grouped model."""
    ref = example()
    need(set(row) == set(ref) and type(row["report_version"]) is int and
         row["report_version"] == 1, "v1 header")
    need(all(row[k] == ref[k] for k in ("release", "host_layout")) and
         all(type(row[k]) is str and row[k].strip() for k in ("source_commit", "local_baseline_source"))
         and row["storage"]["tmpfs"] is False and row["storage"] == ref["storage"], "v1 identity")
    need(sorted(r["emulated_rtt_us"] for r in row["runs"]) == [200, 500, 1000] and
         all(type(r["emulated_rtt_us"]) is int for r in row["runs"]), "v1 scenarios")
    limits, failed = [], 0
    template = ref["runs"][0]
    for run in row["runs"]:
        need(set(run) == set(template), "v1 run fields")
        r, s = run["rtt"], run["fsync"]
        need(set(r) == set(template["rtt"]) and set(s) == set(template["fsync"]) and
             type(s["payload_bytes"]) is int and s["payload_bytes"] == 4096 and
             set(r["conditions"]) == {"idle", "under_load"}, "v1 external evidence")
        need(all(type(n) is int and n >= 10000 for n in
                 (r["samples"], r["under_load_samples"], s["samples"])), "v1 count")
        need(all(type(n) in (float, int) and 0 < n < float("inf") for n in
                 (r["p99_us"], r["under_load_p99_us"], s["p99_us"], run["local_p99_us"])), "v1 p99")
        seen = set()
        for cell in run["cells"]:
            need(set(cell) == set(template["cells"][0]), "v1 cell fields")
            key = tuple(cell[k] for k in ("family", "endpoint", "load_point", "payload_bytes"))
            need(key in KEYS and key not in seen and type(key[-1]) is int and
                 type(cell["samples"]) is int and cell["samples"] >= 10000, "v1 key")
            seen.add(key)
            family = FAMILIES[key[0]]
            limit = (family["k"] * run["local_p99_us"] + family["n_" + key[1]] * r["p99_us"]
                     + family["f"] * s["p99_us"] + family["c_us"])
            actual = cell["member_p99_us"]
            need(type(actual) in (float, int) and 0 < actual < float("inf"), "v1 member")
            limits.append(limit)
            failed += actual > limit
        need(seen == set(KEYS), "v1 incomplete")
    return dict(cells=len(limits), minimum_limit_us=min(limits), misses=failed,
                publishable=False, scope="historical_model_only")


def exercise():
    old = example()
    result = historical(old)
    need(result["cells"] == 144 and result["minimum_limit_us"] == 503 and not result["misses"], "v1")
    changed = deepcopy(old)
    cell = next(c for c in changed["runs"][1]["cells"] if c["family"] == "read"
                and c["endpoint"] == "owner" and c["load_point"] == "inflight_1"
                and c["payload_bytes"] == 128)
    cell["member_p99_us"] = 504.0
    miss = historical(changed)
    need(miss["misses"] == 1, "v1 miss")
    denied = {}
    for case, edit in {
        "new_version": lambda r: r.update(report_version=2),
        "groups_into_v1": lambda r: r["runs"][0].update(groups=[]),
        "cell_L_into_v1": lambda r: r["runs"][0]["cells"][0].update(local_p99_ns=3000),
        "duplicate_rtt": lambda r: r["runs"].append(r["runs"][0]),
        "reads_only": lambda r: r["runs"][0].update(cells=[c for c in r["runs"][0]["cells"]
                                                          if c["family"] == "read"]),
    }.items():
        tmp = deepcopy(old)
        edit(tmp)
        try:
            historical(tmp)
        except ValueError as exc:
            denied[case] = str(exc)
        else:
            raise AssertionError(case)
    return dict(original=result, one_miss=miss, rejected=denied)
