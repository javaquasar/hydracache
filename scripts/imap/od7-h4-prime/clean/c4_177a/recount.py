"""Recheck both raw roots and exports. A verifier never invokes a process or issues a key."""
import argparse
from collections import defaultdict
from pathlib import Path

import adapter as a
from adapter import need, journal, native, witness, edges, matrix, read, save, digest, sha, json_bytes
from replay_local import table, comparisons


def verify_pins(cycle, series):
    for base, path in [(cycle, cycle / "original.sha256"), (cycle / "used", cycle / "used.sha256")]:
        lines = path.read_text("utf8").splitlines()
        recorded = {p: h for h,p in (s.split("  ", 1) for s in lines)}
        expected = series if base == cycle else base
        actual = {f.relative_to(base).as_posix():sha(f) for f in expected.rglob("*") if f.is_file()}
        need(recorded == actual and len(recorded) == len(lines), "WSL source and local copy differ")
    return sha(cycle / "original.sha256")


def controller_id(cycle, legacy):
    files = [p for p in a.FILES if not (legacy and p == "netns.py")]
    return digest(json_bytes({p: sha(cycle / "used" / p) for p in files}))


def recount(build, cycle, name, dest, legacy=False):
    cycle = cycle.resolve()
    series = cycle / name
    raw = series / "raw"
    plan = read(series / "plan.json")
    original = verify_pins(cycle, series)
    controller = controller_id(cycle, legacy)
    original_location = native.HERE
    try:
        if legacy:
            native.HERE = cycle / "used"
        expected, pairs = native.prepare(build, name, controller=controller, private=not legacy)
    finally:
        native.HERE = original_location
    if legacy:
        # Only the pre-review controller is archived for this control. Bind the
        # original controller file and rederive every key from the archived inputs.
        for req in expected:
            del req["key"]
            req["inputs"]["native_controller"] = sha(cycle / "used/native.py")
            req["key"] = digest(json_bytes(req))
        pairs = [dict(p, configuration_sha256=native.same_config(left,right))
                 for p,left,right in zip(pairs,expected[::2],expected[1::2],strict=True)]
    else:
        need(a.controller() == controller, "executable reader set differs from archived controller")
    need(plan["requests"] == expected and plan["pairs"] == pairs and plan["stand_authorized"] is False,
         "unexpected rehearsal plan")
    need(read(series/"forecast.json") == read(cycle/"frozen-forecast.json") == witness.forecast(raw),
         "forecast differs from sealed short prefix")
    need({p.name for p in raw.iterdir()} == set(native.ROWS), "raw positions differ")
    out = defaultdict(list)
    ids = set()
    order = []
    margins = []
    for req in expected:
        source = raw / req["attempt_id"]
        need(read(source / "confirmed.json") == a.derived(source), "secondary receipt absent or changed")

    def denied(*args):
        raise AssertionError("offline verification attempted to issue")

    def verify(req, folder, reply):
        key = req["attempt_id"]
        row = native.ROWS[key]
        source = raw / key
        v = a.audit(build, source, req, folder, reply, ids)
        receipt = read(folder / "confirmation.json")
        original_metrics = receipt["metrics"]
        order.append(key)
        check = edges.verify(row, source)
        need(v["independent_sha256"] == digest(json_bytes(check)), "independent raw audit differs")
        if legacy:
            # The stronger CPU margins and the new traffic summary have a new representation.
            # Prove equality of the other metrics; the exact original digest is in the ledger.
            recorded = {k:value for k,value in v.items() if k not in ("independent_sha256", "traffic")}
            need(recorded == {k:value for k,value in original_metrics.items() if k in recorded}
                 and original_metrics["traffic"] == {k:value for k,value in v["traffic"].items()
                                                    if k not in ("isolated", "tc")},
                 "historical receipt does not match the independent replay")
        else:
            need(v == original_metrics, "current receipt differs on replay")
        for r in check["phases"]:
            cpu = r["cpu"]
            if cpu["boundary_checked"]:
                margins.append(dict(position=key, index=r["block"], phase=r["phase"],
                                    count=cpu["completed_total"], **cpu["boundary_margins_ns"]))
            for process in cpu["processes"]:
                out["cpu_windows"].append(dict(position=key, index=r["block"], arm=r["arm"], phase=r["phase"],
                                                count=cpu["completed_total"], **process))
        for arm, totals in check["measured_arms"].items():
            out["denominators"].append(dict(position=key, arm=arm, clk_tck=check["clk_tck"], **totals))
        space = v["traffic"]
        if not legacy:
            network = space["tc"]
            need(network["passed"] and network["nominal_rtt_ns"] == 200000
                 and network["effective_rtt_ns"] == 199936 and network["drops"] == 0
                 and len(network["directions"]) == 6 and len(network["windows"]) == len(row.order)
                 and network["r9_measurement"] is False, "wrong local traffic receipt")
            for r in network["windows"]:
                out["netem"].append(dict(position=key, **r))
        need(v["grid"]["measurement_windows"] == len(row.order), "incomplete grid coverage")
        required = (native.SHORT_RESERVE if row.phase == "cal" else
                    read(series/"forecast.json")["per_position"]["required_bytes"])
        need(space["minimum_free"] >= space["required_bytes"] >= required, "free space evidence")
        out["positions"].append(dict(**v["position"], archive=sha(folder/"export/evidence.tar.gz"),
                                    archive_bytes=(folder/"export/evidence.tar.gz").stat().st_size,
                                    receipt=sha(folder/"export/export-receipt.json"), files=v["files"],
                                    measured_windows=len(row.order), samples=space["counter_samples"],
                                    max_sample_gap_ns=space["longest_sample_gap_ns"],
                                    minimum_free=space["minimum_free"], required=space["required_bytes"],
                                    isolated=space["isolated"], edge_phases=v["edge_phases"]))
        for kind in ("cpu", "phases", "ranks"):
            out[kind].extend(v[kind])
        return original_metrics if legacy else v

    confirmations = journal.advance(series/"journal", expected, 12, denied, verify)
    need(len(confirmations) == len(ids) == len(set(order)) == 12 and order == list(native.ROWS)
         and len(margins) == 24 and len(out["cpu_windows"]) == 640 and len(out["phases"]) == 160
         and (legacy or len(out["netem"]) == 80), "incomplete replay")
    need(verify_pins(cycle, series) == original, "inputs changed during replay")
    out["edges"] = margins
    out["pairs"] = pairs
    out["comparisons"], out["costs"] = comparisons(matrix.roster(), out)
    primary = [r for r in out["comparisons"] if r["role"] == "all" and r["clock"] == "schedule"]
    need(len(primary) == 8 and all((20*r["e_ns"] <= 21*r["b_ns"]) == bool(r["within_local_bound"])
                                 and r["count"] == 49152 for r in primary), "invalid local boundary")
    out["primary"] = primary
    phases = out["phases"]
    summary = dict(passed=True, stand_authorized=False, qualification=False, local_only=True,
                   loopback=True, private_netns=not legacy, control=legacy, positions=len(ids),
                   new_requests=0, plan_sha256=sha(series/"plan.json"), issuance_sha256=sha(series/"journal/ledger.jsonl"),
                   source_sha256=original, controller_sha256=controller, files=sum(r["files"] for r in out["positions"]),
                   phases=len(phases), blocks=len(phases)//2, cpu_process_windows=len(out["cpu_windows"]),
                   strict_phase_count=len(margins), strict_margins_ns={k:min(r[k] for r in margins) for k in
                   ("before", "window_start", "window_stop", "after")},
                   minimum_free=min(p["minimum_free"] for p in out["positions"]),
                   max_gap_ns=max(p["max_sample_gap_ns"] for p in out["positions"]),
                   model_only_network=legacy, count_within_bound=sum(r["within_local_bound"] for r in primary),
                   measured=sum(p["measured"] for p in out["positions"]), warmup=sum(p["warmup"] for p in out["positions"]),
                   value_ok=sum(p["value_ok"] for p in phases), value_skipped=sum(p["value_skipped"] for p in phases),
                   windows_with_traffic=len(out["netem"]), zero_drop_observed=not legacy, r9=False)
    if not legacy:
        for field in ("packets","bytes"):
            summary["minimum_window_" + field] = min(r[field] for r in out["netem"])
    need((summary["measured"], summary["warmup"], summary["value_ok"], summary["value_skipped"]) ==
         (802816, 69872, 436344, 436344), "incomplete primary calls")
    dest.mkdir()
    for label, rows in out.items():
        if rows:
            table(dest/(label+".csv"),rows)
    save(dest/"summary.json",summary)
    print(summary)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("build", type=Path)
    cli.add_argument("cycle", type=Path)
    cli.add_argument("series")
    cli.add_argument("output", type=Path)
    cli.add_argument("--control", action="store_true", help="pre-review raw loopback control only")
    opt = cli.parse_args()
    recount(opt.build, opt.cycle, opt.series, opt.output, opt.control)
