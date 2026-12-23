"""Measure §175 paced Linux tails from a complete, verified local attempt."""
import argparse
from dataclasses import dataclass
from itertools import groupby
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import archive_reader
import controller as ctl

CLOCKS = ctl.CLOCKS
OPERATIONS = 12_288
SHA = ctl.file_sha
need = ctl.need


@dataclass(slots=True)
class Sample:
    id: int
    slot: int
    scheduled_ns: int
    start_ns: int
    reply_ns: int
    streak: int
    planned_next_id: int | None = None
    sdk_next_id: int | None = None
    sdk_next_ambiguous: bool = False
    pending_by_id: bool = False
    pending_by_start: bool = False

    def latency(self, clock):
        start = self.scheduled_ns if clock == CLOCKS[0] else self.start_ns
        return self.reply_ns - start


def _chronology(rows):
    by_start = sorted(rows, key=lambda row: row.start_ns)
    active_replies = 0
    cohorts = [list(cohort) for _, cohort in groupby(by_start, key=lambda row: row.start_ns)]
    for index, cohort in enumerate(cohorts):
        following = cohorts[index + 1] if index + 1 < len(cohorts) else []
        for row in cohort:
            row.pending_by_start = row.start_ns < active_replies
            row.sdk_next_ambiguous = len(cohort) > 1 or len(following) > 1
            if following and not row.sdk_next_ambiguous:
                row.sdk_next_id = following[0].id
        active_replies = max(active_replies, *(row.reply_ns for row in cohort))


def _start_order(rows):
    by_start = sorted(rows, key=lambda row: row.start_ns)
    tied = 0
    moved = 0
    inversions = 0
    offset = 0
    # Count pairs whose starts reversed a strict ID order. Add tied cohorts together.
    tree = [0] * (len(rows) + 1)
    for _, cohort in groupby(by_start, key=lambda row: row.start_ns):
        cohort = list(cohort)
        end = offset + len(cohort)
        if len(cohort) > 1:
            tied += len(cohort)
        moved += sum(not offset <= row.id < end for row in cohort)
        for row in cohort:
            index, lower_id_count = row.id, 0
            while index > 0:
                lower_id_count += tree[index]
                index -= index & -index
            inversions += offset - lower_id_count
        for row in cohort:
            index = row.id + 1
            while index < len(tree):
                tree[index] += 1
                index += index & -index
        offset = end
    ambiguous = sum(row.sdk_next_ambiguous for row in rows)
    unequal = sum(not row.sdk_next_ambiguous and row.planned_next_id != row.sdk_next_id for row in rows)
    return dict(adjacent_start_regressions=sum(a.start_ns > b.start_ns for a, b in zip(rows, rows[1:])),
                ids_outside_actual_start_rank_interval=moved, strict_start_inversions=inversions,
                ids_with_tied_start_ns=tied,
                successor_mismatches=unequal, successor_ambiguous=ambiguous,
                successor_comparable=len(rows)-ambiguous)


def reduce_block(block, plan_slots, block_index, arm, plan_sha256):
    """Use one measured phase. Streak and planned successor are based on scheduled IDs."""
    raw = block["measurement"]
    need(block["index"] == block_index and block["arm"] == arm and block["generator"] == "linux"
         and block["passed"] is True and block["marked"] is False
         and block["server_marks"] is None and block["server_off"]["Ok"]["unchanged"] is True
         and block["write_counters_unchanged"] is True and block["plan_sha256"] == plan_sha256
         and raw["passed"] is True and raw["transport"] is None and "request_identities" not in raw
         and raw["stop_reason"] is None, "invalid, marked, or failed measured Linux block")
    planned = raw["phase"]["planned"]
    attempts = sorted(raw["phase"]["attempts"], key=lambda row: row["id"])
    need(planned == len(attempts) == len(plan_slots), "missing Linux rows")
    by_slot = {slot: [] for slot in range(3)}
    rows = []
    previous_scheduled = -1
    latest_reply = [0, 0, 0]
    for index, r in enumerate(attempts):
        p = r["primary"]
        slot = r["owner_slot"]
        scheduled, release = r["scheduled_ns"], r["released_ns"]
        start, reply = p["start_ns"], p["reply_ns"]
        need(type(r["id"]) is int and r["id"] == index and type(slot) is int and slot in by_slot
             and slot == r["endpoint_slot"] == plan_slots[index] and r["issue"] is None
             and p["issue"] is None and r["restore"] is None, "unexpected Linux ID or owner")
        need(all(type(v) is int for v in (scheduled, release, start, reply))
             and previous_scheduled < scheduled <= release <= start < reply, "invalid Linux clocks")
        previous_scheduled = scheduled
        streak = rows[-1].streak + 1 if rows and rows[-1].slot == slot else 1
        entry = Sample(index, slot, scheduled, start, reply, streak,
                       pending_by_id=start < latest_reply[slot])
        if by_slot[slot]:
            by_slot[slot][-1].planned_next_id = index
        by_slot[slot].append(entry)
        latest_reply[slot] = max(reply, latest_reply[slot])
        rows.append(entry)
    for colocated in by_slot.values():
        _chronology(colocated)
    return rows, _start_order(rows)


def _rank(sorted_times, q):
    rank = (q * len(sorted_times) + 99) // 100
    return (rank, sorted_times[rank - 1]) if rank else (None, None)


def _band(rows):
    n = len(rows)
    actual = sum(row.pending_by_start for row in rows)
    by_id = sum(row.pending_by_id for row in rows)
    mismatch = sum(row.pending_by_start != row.pending_by_id for row in rows)
    return dict(n=n, overlap_actual_start=actual, overlap_actual_fraction=actual/n if n else None,
                overlap_planned_id=by_id, overlap_planned_id_fraction=by_id/n if n else None,
                overlap_definitions_differ=mismatch)


def _streak(rows, k):
    return [row for row in rows if min(5, row.streak) == k]


def _group(rows, clock, global_p99, with_streaks=False):
    sorted_times = sorted(row.latency(clock) for row in rows)
    rank, p99 = _rank(sorted_times, 99)
    tail = [row for row in rows if row.latency(clock) > global_p99]
    rest = [row for row in rows if row.latency(clock) <= global_p99]
    result = dict(n=len(rows), median_ns=_rank(sorted_times, 50)[1], p99_rank=rank, p99_ns=p99,
                  count_strictly_above_global_p99=len(tail), tail=_band(tail), rest=_band(rest))
    if with_streaks:
        result["ols_tail_at_global_p99"] = ols_tail(tail, clock)
        result["streaks"] = {("5+" if k == 5 else str(k)): _group(_streak(rows, k), clock, global_p99)
                             for k in range(1, 6)}
    return result


def ols_tail(rows, clock):
    """Fit latency against the next scheduled ID distance within its own block and slot."""
    xs, ys, unequal, ambiguous = [], [], 0, 0
    no_next = 0
    for row in rows:
        bit = row.sdk_next_ambiguous
        mismatch = not bit and row.planned_next_id != row.sdk_next_id
        unequal += mismatch
        ambiguous += bit
        if row.planned_next_id is None:
            no_next += 1
        else:
            xs.append(row.planned_next_id - row.id)
            ys.append(row.latency(clock))
    n = len(xs)
    xsum, ysum = sum(xs), sum(ys)
    xx = n * sum(x*x for x in xs) - xsum*xsum
    yy = n * sum(y*y for y in ys) - ysum*ysum
    covariance = n * sum(x*y for x,y in zip(xs, ys)) - xsum*ysum
    slope = covariance / xx if xx else None
    intercept = (ysum - slope*xsum)/n if slope is not None else None
    r_squared = covariance*covariance/(xx*yy) if xx and yy else None
    return dict(n=n, tail_count=len(rows), no_next=no_next, slope_ns_per_slot=slope,
                slope_us_per_slot=slope/1000 if slope is not None else None, intercept_ns=intercept,
                r_squared=r_squared, k_min=min(xs) if xs else None, k_max=max(xs) if xs else None,
                successor_mismatches=unequal, successor_ambiguous=ambiguous)


def _summarize(rows, block_orders, independent, arm):
    output = {}
    groups = {str(slot): [row for row in rows if row.slot == slot] for slot in range(3)}
    for clock in CLOCKS:
        sorted_times = sorted(r.latency(clock) for r in rows)
        rank, p99 = _rank(sorted_times, 99)
        tail = [row for row in rows if row.latency(clock) > p99]
        above, rest = _band(tail), _band([row for row in rows if row.latency(clock) <= p99])
        by_slot = {slot: _group(group, clock, p99, with_streaks=True) for slot, group in groups.items()}
        for pop, value, n in (
            ("all", p99, len(rows)), ("follower_slot_0", by_slot["0"]["p99_ns"], by_slot["0"]["n"]),
            ("follower_slot_1", by_slot["1"]["p99_ns"], by_slot["1"]["n"]),
        ):
            need(independent["ranks"][arm][pop][clock] == value
                 and independent["rank_denominators"][arm][pop] == n, "Linux p99 differs from independent crosscheck")
        output[clock] = dict(p99_ns=p99, p99_rank=rank, n=len(rows), count_strictly_above=len(tail),
                             count_equal_to_p99=sum(x==p99 for x in sorted_times), tail=above, rest=rest,
                             by_slot=by_slot, followers=_group(groups["0"]+groups["1"], clock, p99, True),
                             ols_tail=ols_tail(tail, clock))
    return dict(clocks=output, blocks=sorted(block_orders),
                start_order={k: sum(b[k] for b in block_orders.values()) for k in next(iter(block_orders.values()))},
                block_start_order={str(k):v for k,v in sorted(block_orders.items())})


def _check_input(folder):
    passport = folder / "passport.json"
    spec = ctl._read(passport)["attempt"]
    hold = folder / "crosscheck.json"
    cross_sha = SHA(hold)
    need(cross_sha == ctl._read(folder / "witness.json")["sha256"], "crosscheck SHA differs")
    cross = ctl._read(hold)
    ind = cross["independent"]
    report_path = folder / "analysis.json"
    seal_path = folder / "repeat-seal.json"
    report = ctl._read(report_path)
    seal = ctl._read(seal_path)
    archive = folder / "archive/evidence.tar.gz"
    need(SHA(seal_path)==cross["seal"]==cross["summary"]["seal_sha256"]
         and SHA(report_path)==cross["summary"]["analysis_sha256"]==seal["seals"]["analysis.json"]
         and SHA(passport)==seal["seals"]["passport.json"]
         and SHA(archive)==cross["summary"]["archive_sha256"]==ind["archive_sha256"],
         "different archive, analysis, or attempt seal")
    need(spec["attempt_id"]==folder.name==report["attempt_id"]==ind["attempt_id"]
         and spec["scope"]==report["execution_scope"] and spec["stage"]==ind["stage"]
         and spec["stage"] in ("aa","policy_comparison") and spec["kind"]=="owner_get"
         and spec["quickack_variant"] in ("B","E") and report["status"] in ("verified","not_admitted")
         and report["qualification"] is False and ind["qualification"] is False
         and not report.get("prime_stops") and spec["sensors"]==report["sensors"]=="off"
         and spec["arm_a"]==spec["arm_b"]=={"generator":"linux","marked":False}
         and spec["operations_per_block"]==OPERATIONS and spec["warmup_operations"]==1024
         and spec["map_sha256"]==ctl.MAP and spec["order"] in ("ABBABAAB","BAABABBA"),
         "expected a complete unmarked Linux registration")
    manifest = report["manifest_sha256"]
    need(ctl.is_sha(manifest) and ind["manifest_sha256"]==manifest
         and ind["export_sha256"]==report["export_manifest_sha256"]==
             SHA(folder / "archive/data/export-receipt.json")
         and SHA(hold)==cross_sha, "archive manifest or crosscheck changed")
    return spec, ind, archive_reader.source(folder,manifest), manifest, cross_sha


def analyze(folder: Path) -> dict:
    """Summarize both clocks, earlier requests and next planned releases for one full position."""
    folder = Path(folder)
    spec, ind, read, manifest, cross_sha = _check_input(folder)
    owners = read("owners-before-preload.json")
    plan = read("plan.json")
    run = read("run.json")
    need(owners["observation"]["Ok"]["leader_slot"]==2 and owners["map_sha256"]==ctl.MAP
         and owners["quickack_variant"]==spec["quickack_variant"] and owners["passed"] is True
         and owners["reference_sha256"]==spec["reference_sha256"] and plan["seed"]==run["seed"]==75007
         and plan["payload_bytes"]==run["payload_bytes"]==128 and plan["family"]=="read" and plan["route"]=="owner"
         and run["map_sha256"]==ctl.MAP and run["network_kind"]=="private_netns"
         and run["observation_sensors"]=="off"
         and all(run[k]==spec[k] for k in ("arm_a","arm_b","order","stage","quickack_variant",
                                           "warmup_operations","operations_per_block"))
         and len(plan["slots"])==OPERATIONS, "different Linux plan or owner map")
    positions = plan["slots"]
    need(all(r["id"]==i and r["owner"]==r["endpoint"] and r["operation"]=="get"
             for i,r in enumerate(positions)), "invalid owner schedule")
    slots = [r["owner"] for r in positions]
    plan_sha = SHA(folder / "archive/data/evidence/plan.json")
    samples, counters = {"A": [], "B": []}, {"A": {}, "B": {}}
    for i, arm in enumerate(spec["order"]):
        rows, order = reduce_block(read(f"block-{i:03}.json"), slots, i, arm, plan_sha)
        samples[arm].extend(rows)
        counters[arm][i] = order
    arms = {}
    for arm in ctl.ARMS:
        need(len(samples[arm])==4*OPERATIONS, "wrong denominator")
        arms[arm] = _summarize(samples[arm], counters[arm], ind, arm)
    return dict(attempt_id=spec["attempt_id"], scope=spec["scope"], policy=spec["quickack_variant"],
                order=spec["order"], archive_sha256=ind["archive_sha256"],
                manifest_sha256=manifest, crosscheck_sha256=cross_sha, qualification=False,
                definitions=dict(overlap_actual_start="Earlier SDK start on same slot with reply strictly after current start",
                                 overlap_planned_id="Lower planned ID on same slot with reply strictly after current start",
                                 tail="Strictly above the separate arm-wide p99 for each clock",
                                 k="Difference between next same-slot planned ID and current ID within one measured block"),
                arms=arms)


if __name__=="__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("folder", type=Path)
    cli.add_argument("--out", type=Path)
    args = cli.parse_args()
    ctl._write(args.out, analyze(args.folder))
