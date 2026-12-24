"""Registration, V2 hand-off and offline checks for the fixed V3 contrast. No live CLI."""
from dataclasses import replace
from fractions import Fraction
import json
import re

import rv7_preflight as pre
from i5_common import ACTIVE_LIMIT, LOADS, MIN_SAMPLES, SEED, need, same_fields
from read_grid import read
from rv7_firstread import FirstReadStream

SOURCE = "df5876c1ebad6855ed94b06999fbe99c117f750c92928daa1db0bf7e89319ff8"
DEN = 2_515_849_547
COUNTS = {"util_50": 5000, "util_80": 8000}
# Preserve the actual binary64 pacer inputs. Computing 5000e9 / DEN
# directly rounds up by one ULP and changes V3 IDs 2500 and 7500.
PACER_RATES = {"util_50": 1987.4002425789731, "util_80": 3179.840388126357}
PLANS = {
    "inflight_1": "a5f46af7f5c2d1e0e4ed71441d870dc836d624e1b0a482fce0f220b7b9758de6",
    "util_50": "9568831147c927fc58e555f94bb32b3137842059d9428ed76ccfc3ffc5bcdf8a",
    "util_80": "7a1ca05597f217eaae6d9f42e861c88dc831ac15a5e1715074863623a6b91bc3",
}
ORDER = ("sequential", "sequential", "p3", "p3") * 4 + ("sequential", "p3", "p3", "sequential")
SCOUT_PACED = 50_000
SCOUT_ORDER = ("sequential", "p3")
SCOUT_PLANS = dict(PLANS,
    util_50="74454e8338660583def808e7cfba311130c004dd4a65f165a09b0afcb5ed5f19",
    util_80="a212e92ab3abc7ba1d8a3843bd983d2aacb1953ff48b26aa91f4abfef3d5afb7")
BINARIES = ("member_binary_sha256", "measurement_binary_sha256")


class FixedStream(FirstReadStream):
    """Same independent issue, completion and status checks, no saturation ladder."""

    schedules = (LOADS,)


def is_scout(profile):
    return profile is not None and profile.get("schema_version") == 2


def count_for(label, comparison):
    return SCOUT_PACED if is_scout(comparison) and label in COUNTS else MIN_SAMPLES


def registration(plan, position, *, scout=False):
    order = SCOUT_ORDER if scout else ORDER
    need(type(scout) is bool and type(position) is int and 1 <= position <= len(order), "position outside comparison")
    identity = {k: plan[k] for k in ("run_id", "registration_sha256", *BINARIES)}
    for name, value in identity.items():
        size = 32 if name == "run_id" else 64
        need(isinstance(value, str) and re.fullmatch("[0-9a-f]{%d}" % size, value), "invalid " + name)
    return dict(schema_version=2 if scout else 1, mode=order[position - 1], position=position, **identity,
                source_manifest_sha256=SOURCE, rates={k: [n * 10**9, DEN] for k, n in COUNTS.items()},
                seed=SEED, payload_bytes=128, samples=SCOUT_PACED if scout else MIN_SAMPLES, release_eligible=False)


def prepare(directory, test, daemon, position, *, scout=False):
    """Call only the V3 no-spawn planner. Never issue an admission or start a member."""
    import rv7_v3 as v3
    root, plan, commands = v3.prepare(directory, test, daemon)
    cluster = root / "private/cluster"
    need(cluster.is_dir() and not cluster.is_symlink(), "invalid cluster directory")
    cluster.chmod(0o700)
    profile = registration(plan, position, scout=scout)
    v3.write_new(root / "comparison.json", profile)
    (root / "comparison.json").chmod(0o600)
    mode = profile["mode"]
    members = [replace(c, env=dict(c.env, HC_OD7_P3_MODE=mode)) for c in commands]
    return root, profile, members, {"OD7_RV7_V3_COMPARISON": mode}


def bind_position(root, profile, members, *, disposable_synthetic, owner_class=None):
    """Bind the no-spawn planner's independent profile, never one inferred from the export."""
    import rv7_v3 as v3
    need(disposable_synthetic is True, "fixed comparison requires a disposable group")
    plan = read(root / "private/member-plan.json")
    cls = v3.Owner if owner_class is None else owner_class
    need(issubclass(cls, v3.Owner), "invalid V2 owner")
    owner = cls(run_id=plan["run_id"], registration_sha256=plan["registration_sha256"],
                disposable_synthetic=disposable_synthetic, journal=root.parent / "owner.jsonl",
                comparison=profile)
    owner.check_profile(root)
    v3.check_launch(root, plan, members, owner)
    return plan, owner


def check_offsets(label, rows, comparison=None):
    need(len(rows) == count_for(label, comparison), "incomplete ID set")
    previous = 0
    divisor = COUNTS.get(label)
    rate = PACER_RATES.get(label)
    for i, row in enumerate(rows):
        offset = (i * DEN + divisor // 2) // divisor if divisor else previous
        # At exact half-ns ties the pacer converts the binary quotient to Duration.
        if divisor and 2 * ((i * DEN) % divisor) == divisor:
            offset = round(Fraction.from_float(i / rate) * 10**9)
        need(row["id"] == i and row["scheduled_ns"] == offset, "V3 schedule drift")
        previous = row["done_ns"]


def check_cells(root, idle_end, comparison=None):
    """Validate original inputs or the cell subset of a fixed run, never attest V2."""
    evidence = pre.V3Evidence(root)
    profile = pre._profile(read(root / "grid.json"), 128)
    cells = {}
    previous = idle_end + 1
    for label in LOADS:
        prefix = f"i5-native/128-{label}"
        n = COUNTS.get(label)
        rate = Fraction(n * 10**9, DEN) if n else None
        size = count_for(label, comparison)
        report = pre.phase_report(evidence, profile, label, size, ACTIVE_LIMIT if n else 1, rate)
        need(previous <= report["clock_start_ns"], "phase overlap or reversed order")
        previous = report["clock_start_ns"] + report["drained_elapsed_ns"]
        phase = evidence.read(prefix + "/phase.json")
        need(phase["offered_ops_per_sec"] == PACER_RATES.get(label), "V3 binary rate drift")
        plans = SCOUT_PLANS if is_scout(comparison) else PLANS
        need(phase["plan_sha256"] == plans[label], "V3 plan drift")
        attempts = phase["measurement"]["ledger"]["attempts"]
        check_offsets(label, attempts, comparison)
        same_fields(evidence.read(prefix + "/summary.json"), {
            "sample_count": size, "p99_ns": report["p99_ns"],
            "completed_in_release_window": report["completed_in_release_window"],
            "completed_in_drain": report["completed_in_drain"], "peak_active": report["peak_active"],
            "r8_linux_absolute": bool(n),
        }, "fixed cell summary")
        report["pre_sdk_p99_ns"] = sorted(row["primary"]["start_ns"] - row["scheduled_ns"]
                                         for row in attempts)[report["rank"] - 1]
        cells[label] = report
    return cells


def archive_inputs(root):
    """Pin the original public export and check every ID before preparing any comparison."""
    from rv7_v2_export import inventory, manifest_digest
    need(manifest_digest(inventory(root)) == SOURCE, "different V3 source")
    idle = pre.single_idle(pre.read_grid(root))
    return check_cells(root, idle["last_bounds_ns"][1])


def check_stream(root, events, comparison=None):
    """Exercise the fixed stream offline. This alone cannot authorize a forced stop."""
    from rv7_v2_export import check_bounds, check_issues
    grid = read(root / "grid.json")
    stream = FixedStream(grid["registration_id"], grid["registration_sha256"],
                         [m["pid"] for m in grid["members"]], grid, comparison=comparison)
    for event in events:
        stream.event(event)
    need(tuple(p.label for p in stream.phases) == LOADS, "missing fixed cells")
    # Keep this probe unusable as a stop receipt. It has no free-space or export witness.
    witness = stream.observation(root, 4, 0, 0, ())
    count = check_issues(root, witness, *check_bounds(root, grid), comparison=comparison)
    need(count == sum(count_for(label, comparison) for label in LOADS), "incomplete issue stream")
    return count


def check_copies(source, exported, profile, events):
    """Rehearse file verification without V2 stop authority or runtime observations."""
    from rv7_v2_export import inventory, required_paths, recheck, manifest_digest, check_comparison
    expected = required_paths(LOADS, comparison=profile)
    seen = set()
    files = inventory(source, seen=seen)
    need({name for name, _, _ in files} == expected, "unexpected comparison files")
    need(inventory(exported, seen=seen) == files, "copies differ")
    grid = read(exported / "grid.json")
    check_comparison(exported, grid, profile)
    idle = pre.single_idle(pre.read_grid(exported))
    count = check_stream(exported, events, profile)
    cells = check_cells(exported, idle["last_bounds_ns"][1], profile)
    recheck(source, exported, files)
    return dict(stop_authorized=False, release_eligible=False, checked=count, cells=cells,
                manifest_sha256=manifest_digest(files))


def _canonical(value):
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":"))


def scout_direction(positions):
    """Only for two independently verified V2 receipts. Never enter the A/A prefix."""
    need(len(positions) == 2, "one S and one P required")
    for ordinal, (profile, result) in enumerate(positions, 1):
        need(_canonical(profile) == _canonical(registration(profile, ordinal, scout=True)),
             "wrong scout profile or order")
        need(result["simulated"] is False and set(result["cells"]) == set(LOADS), "live cells required")
        for label, row in result["cells"].items():
            count = count_for(label, profile)
            need(row["rank"] == count * 99 // 100 and row["successful"] == row["terminal"] == count
                 and row["completed_in_release_window"] + row["completed_in_drain"] == count
                 and type(row["p99_ns"]) is int and row["p99_ns"] > 0, "incomplete scout cell")
    (s, left), (p, right) = positions
    need(all(s[k] == p[k] for k in BINARIES) and s["run_id"] != p["run_id"]
         and s["registration_sha256"] != p["registration_sha256"], "scout identity")
    need(all(left["early_starts"][k] == 0 and right["early_starts"][k] > 0 for k in COUNTS),
         "no independent P3 overlap")
    return dict(p3_over_sequential={label: [right["cells"][label]["p99_ns"],
                                            left["cells"][label]["p99_ns"]] for label in LOADS},
                direction_only=True, release_eligible=False)


def compare_prefix(positions):
    """Arithmetic over already verified positions. A rejection terminates the prefix."""
    need(len(positions) <= len(ORDER), "extra position")
    seen_runs, seen_registrations = set(), set()
    contrasts = []
    for i, (profile, cells) in enumerate(positions):
        need(_canonical(profile) == _canonical(registration(profile, i + 1)),
             "different registration or order")
        need(all(profile[k] == positions[0][0][k] for k in BINARIES), "changed binary")
        need(profile["run_id"] not in seen_runs and profile["registration_sha256"] not in
             seen_registrations, "reused run or registration")
        seen_runs.add(profile["run_id"])
        seen_registrations.add(profile["registration_sha256"])
        need(cells.keys() == set(LOADS), "missing or extra cell")
        for label in LOADS:
            row = cells[label]
            need(row["rank"] == 9900 and row["successful"] == row["terminal"] == MIN_SAMPLES
                 and row["completed_in_release_window"] + row["completed_in_drain"] == MIN_SAMPLES
                 and type(row["p99_ns"]) is int and row["p99_ns"] > 0, "incomplete position")
        if i % 2:
            left = positions[i - 1][1]
            ratios = {}
            for label in LOADS:
                a, b = left[label]["p99_ns"], cells[label]["p99_ns"]
                if i < 16:
                    need(20 * abs(b - a) <= a, f"A/A failed at {i + 1} {label}")
                else:
                    ratios[label] = [b, a] if profile["mode"] == "p3" else [a, b]
            if ratios:
                contrasts.append(ratios)
    return dict(checked=len(positions), p3_over_sequential=contrasts, release_eligible=False)
