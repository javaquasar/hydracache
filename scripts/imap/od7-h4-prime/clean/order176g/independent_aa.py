"""Verify an archived §176g A/A position and independently recalculate its statistics."""
import argparse
from collections import Counter
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import re
import sys
import tarfile


HERE = Path(__file__).resolve().parent
spec = spec_from_file_location("_od7_176f", HERE.parent / "order176f" / "independent.py")
calibration = module_from_spec(spec)
spec.loader.exec_module(calibration)
need = calibration.require
read = calibration.read
sha = calibration.sha
POPS = ("all", "F0", "F1", "L2")
GATE_POPS = POPS[:3]
CLOCKS = ("schedule", "sdk")
ARMS = ("A", "B")
PHASES = ("warmup", "measurement")
RATE = 1745.185762579507
WARMUP = 1024
MEASURED = 12288
COUNTS = dict(zip(POPS, (49152, 16500, 16324, 16328), strict=True))
TAIL = 1_200_000
MAP = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"


def expected_order(name):
    match = re.fullmatch(r"aa-([1-4])-(original|cap4)", name)
    need(match is not None, "outside the eight registered A/A positions")
    return "ABBABAAB" if match.group(1) in ("1", "4") else "BAABABBA"


def compare_arms(p99):
    return {
        pop: {
            clock: dict(a_ns=a, b_ns=b, delta_ns=b-a, passed=20*abs(b-a) <= a)
            for clock in CLOCKS
            for a, b in [(p99["A"][pop][clock], p99["B"][pop][clock])]
        }
        for pop in GATE_POPS
    }


def summarize(series):
    p99, denominator, ranks, tails, spread = {}, {}, {}, {}, {}
    for arm, samples in series.items():
        p99[arm], denominator[arm], ranks[arm], tails[arm], spread[arm] = {}, {}, {}, {}, {}
        for slot, pop in enumerate(POPS, start=-1):
            rows = [r for r in samples if slot == -1 or slot == r[0]]
            n = len(rows)
            need(n == COUNTS[pop], f"{arm}/{pop} denominator differs from four full blocks")
            denominator[arm][pop] = n
            p99[arm][pop], ranks[arm][pop], spread[arm][pop] = {}, {}, {}
            for index, clock in enumerate(CLOCKS, start=1):
                values = sorted(r[index] for r in rows)
                rank = (99*n + 99)//100
                need(values[0] > 0, "nonpositive observed latency")
                p99[arm][pop][clock], ranks[arm][pop][clock] = values[rank-1], rank
                spread[arm][pop][clock] = dict(p50_ns=values[(n+1)//2-1], p999_ns=values[(999*n+999)//1000-1])
            tails[arm][pop] = dict(count=sum(r[2] >= TAIL for r in rows), denominator=n)
    return dict(p99_ns=p99, denominator=denominator, rank=ranks, sdk_threshold_ns=TAIL,
                sdk_at_or_above_threshold=tails, latency_quantiles=spread)


def order_stats(rows):
    def streaks(sequence):
        counts = [0, 0, 0]
        longest = [0, 0, 0]
        prior, length = None, 0
        for row in sequence:
            owner = row["owner_slot"]
            length = length + 1 if prior == owner else 1
            counts[owner] += length >= 5
            longest[owner] = max(longest[owner], length)
            prior = owner
        return dict(five_plus=counts, longest=longest)

    def time(row):
        return row["primary"]["start_ns"]

    def progression(sequence):
        adjacent = list(zip(sequence, sequence[1:]))
        first = next(([a["id"], b["id"]] for a, b in adjacent if time(a) > time(b)), None)
        expected = [r["id"] for r in sequence]
        actual = [r["id"] for r in sorted(sequence, key=lambda row: (time(row), row["id"]))]
        counts = Counter(time(r) for r in sequence)
        return dict(adjacent_inversions=sum(time(a) > time(b) for a, b in adjacent),
                    adjacent_ties=sum(time(a) == time(b) for a, b in adjacent),
                    tied_starts=sum(n-1 for n in counts.values()),
                    equal_pairs=sum(n*(n-1)//2 for n in counts.values()),
                    changed_ranks=sum(a != b for a, b in zip(expected, actual, strict=True)),
                    first_adjacent_inversion_ids=first,
                    first_changed_rank=next((dict(rank=i, scheduled_id=a, sdk_id=b) for i, (a, b) in
                                             enumerate(zip(expected, actual, strict=True)) if a != b), None))

    chronological = sorted(rows, key=lambda row: (time(row), row["id"]))
    reverse_ties = sorted(rows, key=lambda row: (time(row), -row["id"]))
    owner_sets_at_time = {}
    for row in chronological:
        owner_sets_at_time.setdefault(time(row), set()).add(row["owner_slot"])
    return dict(progression={pop: progression([r for r in rows if slot == -1 or slot == r["owner_slot"]])
                             for slot, pop in enumerate(POPS, start=-1)},
                schedule=streaks(rows), sdk_ascending_id_ties=streaks(chronological),
                sdk_descending_id_ties=streaks(reverse_ties),
                cross_owner_tie_groups=sum(len(owners) > 1 for owners in owner_sets_at_time.values()),
                permit_adjacent_time_inversions=sum(a["permit_ns"] > b["permit_ns"]
                                                    for a, b in zip(rows, rows[1:])))


def process_cpu(raw, run):
    expected = run["processes"]
    hz = run["clk_tck"]
    need(type(hz) is int and hz > 0, "missing CPU tick frequency")
    samples = [raw["resources"][where] for where in ("before", "window_end", "after")]
    need(len(expected) == 4 and all([x["process"] for x in group] == expected for group in samples),
         "process CPU samples do not cover the expected harness and S2 triple")
    measured = {}
    slot_keys = ((None, "generator"), (0, "F0"), (1, "F1"), (2, "L2"))
    for start, window_end, after in zip(*samples, strict=True):
        values = [row["usage"]["Ok"] for row in (start, window_end, after)]
        need(len({x["start_ticks"] for x in values}) == 1, "CPU process incarnation changed")
        for key in ("user_ticks", "system_ticks"):
            ticks = [x[key] for x in values]
            need(all(type(t) is int and t >= 0 for t in ticks) and ticks == sorted(ticks),
                 "CPU counter decreased")
        total = [v["user_ticks"] + v["system_ticks"] for v in values]
        key = dict(slot_keys)[start["process"]["slot"]]
        need(key not in measured, "duplicate CPU role")
        measured[key] = dict(window_ticks=total[1]-total[0], through_drain_ticks=total[2]-total[0])
    return dict(clk_tck=hz, processes=measured)


def inspect_blocks(data, order, legacy=False):
    evidence = data / "evidence"
    run = read(evidence / "run.json")
    need(run["stage"] == "aa" and run["order"] == order and run["rate"] == RATE
         and run["observation_sensors"] == "off" and run["network_kind"] == "private_netns"
         and run["quickack_variant"] == "E" and run["map_sha256"] == MAP and run["seed"] == 75007
         and run["payload_bytes"] == 128 and run["partitions"] == 271
         and run["paced_in_flight_limit"] == 1024 and run["warmup_operations"] == WARMUP
         and run["operations_per_block"] == MEASURED, "run is outside the registered full E/Linux A/A design")
    plan = read(evidence / "plan.json")
    warmup = (plan | {"slots": plan["slots"][:WARMUP]}) if legacy else read(evidence / "warmup-plan.json")
    need(len(plan["slots"]) == MEASURED and len(warmup["slots"]) == WARMUP, "phase plan has wrong volume")
    plans = dict(measurement=plan, warmup=warmup)
    hashes = {} if legacy else {key: sha(evidence / file) for key, file in
                                (("plan_sha256", "plan.json"), ("warmup_plan_sha256", "warmup-plan.json"))}
    series = {arm: [] for arm in ARMS}
    phases = []
    for i, arm in enumerate(order):
        block = read(evidence / f"block-{i:03}.json")
        need(block["index"] == i and block["arm"] == arm and block["passed"] is True
             and block["issue"] is None and block["write_counters_unchanged"] is True
             and all(block[k] == v for k, v in hashes.items()), "block identity, plan, or outcome differs")
        for phase in PHASES:
            raw = block[phase]
            n = WARMUP if phase == "warmup" else MEASURED
            samples, times = calibration.joined_phase(raw, plans[phase], n, RATE)
            rows = sorted(raw["phase"]["attempts"], key=lambda row: row["id"])
            if phase == "measurement":
                need(times["within_one_percent"] and times["counts"] == [4125, 4081, 4082],
                     "per-block measured route volumes or release rate differ")
                series[arm].extend(samples)
            phases.append(dict(block=i, arm=arm, phase=phase, **times, ordering=order_stats(rows),
                               cpu=process_cpu(raw, run), completed_per_second=n*calibration.SECOND/raw["phase"]["elapsed_ns"]))
    return phases, summarize(series)


def cpu_by_arm(phases):
    combined = {}
    for arm in ARMS:
        selected = [p for p in phases if p["arm"] == arm and p["phase"] == "measurement"]
        counts = {key: sum(p["cpu"]["processes"][key]["window_ticks"] for p in selected)
                  for key in ("generator", "F0", "F1", "L2")}
        hz_values = {p["cpu"]["clk_tck"] for p in selected}
        need(len(hz_values) == 1, "CPU tick frequency changed within the arm")
        hz = hz_values.pop()
        counts["triple"] = counts["F0"] + counts["F1"] + counts["L2"]
        combined[arm] = dict(clk_tck=hz, ticks=counts, denominator=COUNTS["all"],
                             ns_per_completed_get={k: v*calibration.SECOND/(hz*COUNTS["all"])
                                                   for k, v in counts.items()})
    return combined


def state_stop(position, reason, **receipts):
    return dict(position=position, technical_result="STOP", status="invalid", reason=reason,
                aa_result=None, can_advance=False, order_can_continue=False, qualification=False,
                authorization_granted_by_reader=False, p99_ns=None, denominator=None, gates=None, **receipts)


def verify_cleanup(report, folder, transfer, pending_file=None, pending_sha256=None, cleanup_sha256=None):
    cleanup_path = folder / "journal" / "journal-disposal.json"
    if not cleanup_path.exists():
        need(pending_file is pending_sha256 is cleanup_sha256 is None, "cleanup evidence missing")
        return report
    need(pending_file is not None, "closed read requires the pre-cleanup acceptance report")
    pending = calibration.accepted_report(pending_file, pending_sha256)
    need(pending == report, "archive replay does not exactly reproduce pending acceptance")
    need(sha(cleanup_path) == cleanup_sha256, "cleanup requires the matching external SHA-256 pin")
    cleanup = calibration.cleanup(folder, transfer)
    need(cleanup["removal_confirmed"] is True, "cleanup did not close the verified transfer")
    return report | dict(cleanup=cleanup, cleanup_utc=read(cleanup_path)["utc"], can_advance=True,
                         order_can_continue=report["aa_result"] == "PASS", reason="reader-and-cleanup-pass",
                         pending_report_sha256=pending_sha256)


def check_attempt(scope, name, pin_file, frozen, *, pin_sha256, pending_file=None,
                  pending_sha256=None, cleanup_sha256=None, source=None):
    order = expected_order(name)
    pin = calibration.accepted_report(pin_file, pin_sha256)
    need(pin["position"] == name, "external pin belongs to another position")
    if source is None:
        source = scope.parent.parent / "section-176f" / "source-01"
    source_info = calibration.source_receipts(source, pin["overlay_sha256"])
    folder = scope / "attempts" / name
    data = folder / "archive" / "data"
    transfer, _, size = calibration.raw_transfer(folder, pin["export_receipt_sha256"])
    stage = scope / "registration.json"
    reference = scope / "references" / (name + ".json")
    need(sha(stage) == pin["stage_registration_sha256"] and sha(reference) == pin["reference_sha256"],
         "stage registration or reference differs from issued pin")
    registration = read(stage)
    registered = [x for x in registration["attempts"] if x["attempt_id"] == name]
    need(len(registered) == 1 and transfer["scope"] == scope.name == registration["scope"]
         and registered[0]["reference_sha256"] == pin["reference_sha256"], "raw scope or registration differs")
    outer = read(data / "attempt-receipt.json")
    need(outer["attempt"] == registered[0] and outer["registration_sha256"] == pin["stage_registration_sha256"]
         and outer["build_receipt_sha256"] == pin["build_receipt_sha256"], "outer receipt differs from registration")
    issue = data / "evidence" / "order176e-issue.json"
    raw_issue = read(issue)
    need(sha(issue) == sha(data / "order176e-consumed.json") and raw_issue["build"] == pin["build"]
         and raw_issue["position"] == name and raw_issue["authority_sha256"] == pin["authority_sha256"]
         and raw_issue["synthetic"] is False and raw_issue["issued"] is True, "native issue or one-use marker differs")
    need(read(data / "evidence" / "owners-reference.json") == {"reference": read(reference), "sha256": sha(reference)},
         "preserved native reference differs")
    view = calibration.load_reader().position(data, pin, frozen)
    if view["status"] != "complete" or view["technical_result"] != "PASS":
        need(view["p99_ns"] is None, "incomplete outcome emitted statistics")
        return state_stop(name, "working reader rejected executed position", working_reader=view,
                          archive_sha256=transfer["archive_sha256"], transfer_manifest_sha256=transfer["manifest_sha256"])
    need(view["reader_validated"] is True and view["final_boundary_accepted"] is True
         and view["first_execution_error"] is None and view["controller_stop_reason"] is None
         and view["blocks_attempted"] == 8 and view["cpu_windows"] == 16 and not view["cpu_failed_windows"],
         "working reader omitted complete execution, resources or final boundary")
    stdout = (data / "harness.stdout.log").read_text(encoding="utf-8")
    need(stdout.count(calibration.RUNTIME_MARKER) == 1, "runtime worker marker absent or repeated")
    phases, statistics = inspect_blocks(data, order)
    need(all(view[k] == statistics[k] for k in ("p99_ns", "denominator", "rank")),
         "working reader disagrees with joined actual IDs or percentile ranks")
    measured_peaks, coverage = calibration.raw_resources(data, phases, size)
    elapsed = calibration.elapsed_ns(outer)
    drain = max(p["drain_ns"] for p in phases)
    need(elapsed == view["elapsed_ns"] <= 600 * calibration.SECOND and drain == view["drain_ns"] <= 30 * calibration.SECOND
         and measured_peaks == {k: view["peaks"][k] for k in measured_peaks},
         "duration, drain or storage do not satisfy the verified limits")
    s2 = read(data / "stand-s2" / "gate" / "roster.json")
    gates = compare_arms(statistics["p99_ns"])
    gate_count = sum(result["passed"] for clocks in gates.values() for result in clocks.values())
    report = dict(position=name, variant=name.split("-", 2)[2], block_order=order, status="complete",
                  technical_result="PASS", aa_result="PASS" if gate_count == 6 else "FAIL", gates=gates,
                  gates_passed=gate_count, diagnostic_only=True, qualification=False,
                  authorization_granted_by_reader=False, can_advance=False, order_can_continue=False,
                  reason="cleanup-pending", cleanup=dict(state="pending", removal_confirmed=False), cleanup_utc=None,
                  elapsed_ns=elapsed, drain_ns=drain, peaks=measured_peaks, storage_coverage=coverage,
                  phases=phases, cpu_by_arm=cpu_by_arm(phases), blocks_attempted=8,
                  s2_id=s2["id"], s2_child_incarnations=[[m["pid"], m["start"]] for m in s2["members"]],
                  scope=transfer["scope"], session=transfer["session"], build=pin["build"],
                  archive_sha256=transfer["archive_sha256"], transfer_manifest_sha256=transfer["manifest_sha256"],
                  external_pin_sha256=pin_sha256, build_receipt_sha256=pin["build_receipt_sha256"],
                  stage_registration_sha256=pin["stage_registration_sha256"], reference_sha256=pin["reference_sha256"],
                  authority_sha256=pin["authority_sha256"], native_issue_sha256=sha(issue),
                  started_utc=outer["started_utc"], finished_utc=outer["finished_utc"],
                  calibration_source=source_info, observed_runtime_marker=calibration.RUNTIME_MARKER, **statistics)
    return verify_cleanup(report, folder, transfer, pending_file, pending_sha256, cleanup_sha256)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["attempt"])
    parser.add_argument("scope", type=Path)
    parser.add_argument("name")
    parser.add_argument("pinned", type=Path)
    parser.add_argument("frozen", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--pin-sha256", required=True)
    parser.add_argument("--pending", type=Path)
    parser.add_argument("--pending-sha256")
    parser.add_argument("--cleanup-sha256")
    parser.add_argument("--source", type=Path)
    args = parser.parse_args(argv)
    try:
        report = check_attempt(args.scope, args.name, args.pinned, args.frozen, pin_sha256=args.pin_sha256,
                               pending_file=args.pending, pending_sha256=args.pending_sha256,
                               cleanup_sha256=args.cleanup_sha256, source=args.source)
    except (OSError, EOFError, ValueError, TypeError, KeyError, IndexError, AssertionError, tarfile.TarError) as error:
        report = state_stop(args.name, f"{type(error).__name__}: {error}")
    calibration.json_write(args.output, report)
    print(args.name, report["technical_result"], report["aa_result"], report["reason"])
    return 0 if report["technical_result"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
