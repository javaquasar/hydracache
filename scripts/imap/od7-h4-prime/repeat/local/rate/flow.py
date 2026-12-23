"""Replay local GET queue growth and p99 observations without server-side marks."""
from bisect import bisect_left, bisect_right
from collections import Counter
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "control"))
from blocks import BLOCK, archive, clock_bridge, operation, queue_events, require, unique


SLICE_NS = 500_000_000
MATCH_NS = 7_000_000_000
SLOTS = (0, 1, 2)
METRICS = ("reply_from_schedule", "reply_from_sdk")


class SdkEvents:
    """Track observed SDK starts and replies on one slot, on native phase clocks."""

    def __init__(self, rows):
        entered = Counter(row["start_ns"] for row in rows if row["start_ns"] is not None)
        left = Counter(row["reply_ns"] for row in rows if row["reply_ns"] is not None)
        self.starts = sorted(entered.elements())
        self.replies = sorted(left.elements())
        self.points = sorted(entered.keys() | left.keys())
        self.depths = [0]
        self.zero_duration = Counter(row["start_ns"] for row in rows
                                     if row["start_ns"] == row["reply_ns"] is not None)
        for t in self.points:
            self.depths.append(self.depths[-1] + entered[t] - left[t])
        require(min(self.depths) >= 0, "negative observed depth")

    def interval(self, left, right):
        """Count events at timestamps left < t <= right, with left state as baseline."""
        a, b = [bisect_right(self.points, t) for t in (left, right)]
        starts = bisect_right(self.starts, right) - bisect_right(self.starts, left)
        replies = bisect_right(self.replies, right) - bisect_right(self.replies, left)
        net = starts - replies
        require(self.depths[b] - self.depths[a] == net, "SDK interval does not balance")
        return dict(starts=starts, replies=replies, surplus=net, pending_start=self.depths[a],
                    pending_end=self.depths[b], peak_pending=max(self.depths[a:b+1]))

    def older_at_start(self, stamp):
        older = (bisect_left(self.starts, stamp) - bisect_right(self.replies, stamp)
                 + self.zero_duration[stamp])
        require(older >= 0, "negative earlier unresolved calls")
        return older

    def coincident_starts(self, stamp):
        return bisect_right(self.starts, stamp) - bisect_left(self.starts, stamp) - 1


def queue_rows(attempts, reaps):
    """Include error responses in flow. Keep admitted rows with missing stages visible."""
    rows = []
    for ident, op in attempts.items():
        if op["permit_ns"] is None:
            continue
        primary = op["primary"]
        stamps = [op["permit_ns"], op["worker_start_ns"], primary["start_ns"], primary["reply_ns"],
                  op["done_ns"], reaps[ident]["reaped_ns"]]
        present = [v for v in stamps if v is not None]
        require(present == sorted(present) and all(type(v) is int and v >= 0 for v in present),
                "admitted operation stages out of order")
        endpoint = op.get("endpoint_slot")
        slot = op["owner_slot"]
        require(slot in (*SLOTS, None) and (endpoint is None or endpoint == slot),
                "SDK slot differs from owner")
        require(primary["reply_ns"] is None or primary["start_ns"] is not None,
                "SDK reply before a recorded start")
        require(primary["start_ns"] is None or endpoint in SLOTS, "SDK start has no slot")
        rows.append(dict(zip(("permit_ns", "worker_ns", "start_ns", "reply_ns", "done_ns", "reap_ns"),
                             stamps, strict=True), id=ident, slot=slot))
    return rows


def state(rows, stamp, ids=None):
    """Partition occupied places by the last known stage at an end point."""
    counts = Counter()
    sdk_ages, ages = [], []
    for row in rows:
        if ids is None:
            if row["permit_ns"] > stamp or row["reap_ns"] <= stamp:
                continue
        elif row["id"] not in ids:
            continue
        ages.append(stamp - row["permit_ns"])
        worker, entered, reply, done = (row["worker_ns"], row["start_ns"], row["reply_ns"], row["done_ns"])
        # A missing SDK reply can be censored by another terminal stage.
        if reply is not None and reply <= stamp:
            stage = "after_reply_before_reap"
        elif done is not None and done <= stamp:
            stage = "done_without_sdk_reply"
        elif entered is not None and entered <= stamp:
            stage = "sdk_unanswered"
            sdk_ages.append(stamp - entered)
        elif worker is not None and worker <= stamp:
            stage = "worker_before_sdk"
        else:
            stage = "before_worker"
        counts[stage] += 1
    return dict(active=len(ages), max_age_since_permit_ns=max(ages, default=None),
                max_age_sdk_pending_ns=max(sdk_ages, default=None),
                stages={key: counts[key] for key in ("before_worker", "worker_before_sdk", "sdk_unanswered",
                                                     "done_without_sdk_reply", "after_reply_before_reap")})


def aggregate_interval(owners, sdk, left, right):
    entries = []
    for slot in (*SLOTS, None):
        values = sdk[slot].interval(left, right) if slot in SLOTS else None
        before = state(owners[slot], left)
        after = state(owners[slot], right)
        if values is not None:
            values.update(known_unanswered_end=after["stages"]["sdk_unanswered"])
            ages = []
            for row in owners[slot]:
                start = row["start_ns"]
                if start is None or start >= right:
                    continue
                edge = next((t for t in (row["reply_ns"], row["done_ns"], row["reap_ns"])
                             if t is not None), None)
                if edge > left and start < edge:
                    ages.append(min(edge, right)-start)
            values["max_pending_age_ns"] = max(ages, default=None)
        entries.append(dict(slot=slot, sdk=values, before=before, after=after))
    return dict(begin_ns=left, end_ns=right, slots=entries)


def group_ranges(issue_end):
    for left in range(0, issue_end, SLICE_NS):
        yield left, min(left + SLICE_NS, issue_end)


def top_ranks(rows, field):
    if not rows:
        return dict(count=0, p99=None, above_rank_ids=[], sdk_majority=0,
                    earlier_on_slot=0, slot_counts=[0, 0, 0], rank_value_ties=0)
    ordered = sorted(rows, key=lambda row: (row[field], row["block"], row["id"]))
    rank = (99 * len(ordered) + 99) // 100
    selected = ordered[rank - 1]
    above = ordered[rank:]
    return dict(count=len(ordered), p99=selected, p99_rank=rank,
                above_rank_ids=[[r["block"], r["id"]] for r in above],
                sdk_majority=sum(2*r["reply_from_sdk"] > r["reply_from_schedule"] for r in above),
                earlier_on_slot=sum(r["older_unanswered"] > 0 for r in above),
                slot_counts=[sum(r["slot"] == slot for r in above) for slot in SLOTS],
                rank_value_ties=sum(r[field] == selected[field] for r in ordered))


def summarize(rows, all_metrics=True, subpopulations=True):
    groups = {"all": rows}
    if subpopulations:
        for slot in SLOTS:
            groups[f"slot_{slot}"] = [row for row in rows if row["slot"] == slot]
    return {name: {metric: top_ranks(group, metric)
                   for metric in (METRICS if all_metrics else METRICS[:1])} for name, group in groups.items()}


def depth_groups(rows):
    # Positive net growth refers to the same slot and fixed time slice, not causality.
    empty = [r for r in rows if r["older_unanswered"] == r["coincident_starts"] == 0]
    growing = [r for r in rows if r["older_unanswered"] > 0 and r["slice_slot_surplus"] is not None
               and r["slice_slot_surplus"] > 0]
    other = len(rows) - len(empty) - len(growing)
    return dict(no_earlier_or_tied_starts=summarize(empty, subpopulations=False),
                earlier_calls_and_positive_slice_surplus=summarize(growing, subpopulations=False),
                other_count=other)


def annotate(op, block, sdk, intervals):
    stamp = op["start_ns"]
    counter = sdk[op["slot"]]
    if intervals and intervals[0]["begin_ns"] < stamp <= intervals[-1]["end_ns"]:
        cell = intervals[(stamp - 1) // SLICE_NS]
        surplus = cell["slots"][op["slot"]]["sdk"]["surplus"]
    else:
        surplus = None
    return dict(block=block, id=op["id"], slot=op["slot"], scheduled_ns=op["scheduled_ns"],
                release_ns=op["released_ns"], sdk_start_ns=stamp, sdk_reply_ns=op["reply_ns"],
                pre_sdk_ns=op["before_sdk_ns"], reply_from_schedule=op["total_ns"],
                reply_from_sdk=op["sdk_ns"], reply_to_reap_ns=op["reap_ns"]-op["reply_ns"],
                producer_lag_ns=op["producer_lag_ns"],
                older_unanswered=counter.older_at_start(stamp),
                coincident_starts=counter.coincident_starts(stamp), slice_slot_surplus=surplus)


def measurement(window, idx):
    phase = window["phase"]
    attempts = unique(phase["attempts"], "id")
    releases = unique(window["releases"], "id")
    reaps = unique(window["reaps"], "id")
    require(attempts.keys() == releases.keys() and reaps.keys() <= attempts.keys()
            and set(attempts) == set(range(len(attempts))), "measurement census")
    require(window.get("transport") is None and window.get("request_identities") is None,
            "off/off analysis received request marks")
    elapsed, native_end = phase["elapsed_ns"], window["window_end_ns"]
    require(0 <= native_end <= elapsed < 240_000_000_000, "measurement boundary order")
    bridge = clock_bridge(window["clock"], releases)
    depth, _, refused = queue_events(attempts, releases, reaps, native_end,
                                     window["active_at_window_end"], phase["peak_active"])
    rows = queue_rows(attempts, reaps)
    require(all(row["reap_ns"] <= elapsed for row in rows), "reap after elapsed phase")
    owners = {slot: [row for row in rows if row["slot"] == slot] for slot in (*SLOTS, None)}
    sdk = {slot: SdkEvents(owners[slot]) for slot in SLOTS}
    missing_replies = [row["id"] for row in rows if row["start_ns"] is not None and row["reply_ns"] is None]
    terminal = phase["first_failure_id"]
    stop_ids = None
    issue_end = native_end
    if terminal in refused:
        issue_end, stop_ids = refused[terminal]
        require(issue_end <= native_end, "refusal after issue")
    intervals = [aggregate_interval(owners, sdk, a, b) for a, b in group_ranges(issue_end)]
    last = aggregate_interval(owners, sdk, issue_end-SLICE_NS, issue_end) if issue_end >= SLICE_NS else None
    snapshot = [dict(slot=slot, **state(owners[slot], issue_end, stop_ids)) for slot in (*SLOTS, None)]
    successes = []
    failures = []
    for ident in sorted(attempts):
        attempt = attempts[ident]
        op = operation(attempt, releases[ident], reaps.get(ident), depth.get(ident), None)
        if op is not None:
            successes.append(annotate(op, idx, sdk, intervals))
        else:
            failures.append(dict(id=ident, admitted=ident in reaps,
                                 kind=(attempt["issue"] or attempt["primary"]["issue"])["kind"]))
    if window["passed"]:
        require(len(successes) == phase["planned"] and terminal is None and not failures, "incomplete measurement")
    return dict(planned=phase["planned"], successes=len(successes), failures=failures, first_failure_id=terminal,
                issue_end_ns=issue_end, uses_refusal_edge=stop_ids is not None, native_end_ns=native_end,
                drain_ns=elapsed-native_end, peak_joinset=phase["peak_active"], native_passed=window["passed"],
                active_at_native_end=window["active_at_window_end"], stop_reason=window.get("stop_reason"),
                clock_bridge=bridge, started_without_sdk_reply_ids=missing_replies,
                intervals=intervals, final_500ms=last, issue_end_slots=snapshot,
                summary=summarize(successes), depth_groups=depth_groups(successes), observations=successes)


def analyze(runs_dir: Path, tag: str) -> dict:
    """Verify the archive, then compute flow and rank observations from the sealed blocks."""
    digest, receipt, docs = archive(runs_dir, tag)
    require(receipt["mask"] == "off", "off/off only")
    blocks, arms = [], {"A": [], "B": []}
    verdict = docs.get("evidence/verdict.json")
    for path in sorted(docs):
        match = BLOCK.fullmatch(path)
        if match is None:
            continue
        doc = docs[path]
        index, arm = doc["index"], doc["arm"]
        require(index == int(match[1]) == len(blocks) and arm == receipt["order"][index],
                "block identity mismatch")
        native = doc.get("measurement")
        evidence = None
        if native is not None and native.get("phase"):
            evidence = measurement(native, index)
            arms[arm].extend(evidence["observations"])
        blocks.append(dict(index=index, arm=arm, native_passed=doc["passed"], measurement=evidence))
    if verdict is not None:
        require(len(blocks) == verdict["attempted_blocks"], "block count fails reconciliation")
    complete = receipt["exit_code"] == 0
    arm_summaries = None
    if complete:
        require(len(blocks) == len(receipt["order"]) == 8 and
                all(x["native_passed"] and x["measurement"]["native_passed"] and
                    x["measurement"]["planned"] == 12_288 for x in blocks),
                "nominally successful incomplete trial")
        require(len(arms["A"]) == len(arms["B"]) == 49_152, "arm denominator")
        arm_summaries = {label: dict(ranks=summarize(group), depth_groups=depth_groups(group))
                         for label, group in arms.items()}
    return dict(tag=tag, archive_sha256=digest, rate_percent=receipt.get("rate_percent"),
                order=receipt["order"], native_exit=receipt.get("native_exit"), complete=complete,
                blocks=blocks, arms=arm_summaries, qualification=False)


def public(result):
    """Drop individual successful observations after matched replays; rank witnesses remain."""
    rows = []
    for block in result["blocks"]:
        payload = block["measurement"]
        rows.append(dict(block, measurement={k: v for k, v in payload.items() if k != "observations"}
                         if payload is not None else None))
    return dict(result, blocks=rows)


def prefix(rows):
    result = []
    for row in rows:
        if row["id"] != len(result):
            break
        result.append(row)
    return result


def compare_time(first, second):
    shared_end = min(MATCH_NS, first["issue_end_ns"], second["issue_end_ns"])
    count = shared_end // SLICE_NS
    end = count * SLICE_NS
    if not count:
        return None
    lists = [first["intervals"][:count], second["intervals"][:count]]
    for intervals in lists:
        require([i["end_ns"] for i in intervals] == list(range(SLICE_NS, end+1, SLICE_NS)),
                "noncontiguous full intervals")
    def aggregate(intervals):
        slots = []
        for slot in SLOTS:
            cells = [i["slots"][slot]["sdk"] for i in intervals]
            starts, replies = [sum(x[key] for x in cells) for key in ("starts", "replies")]
            slots.append(dict(slot=slot, starts=starts, replies=replies, surplus=starts-replies,
                              pending_start=cells[0]["pending_start"], pending_end=cells[-1]["pending_end"],
                              peak_pending=max(x["peak_pending"] for x in cells)))
        return slots
    matched_intervals = [
        dict(begin_ns=full["begin_ns"], end_ns=full["end_ns"],
             full=[r["sdk"] for r in full["slots"][:3]],
             half=[r["sdk"] for r in half["slots"][:3]])
        for full, half in zip(*lists, strict=True)
    ]
    return dict(end_ns=end, count=count, full=aggregate(lists[0]), half=aggregate(lists[1]),
                intervals=matched_intervals)


def compare_ids(first, second):
    left, right = [prefix(x["observations"]) for x in (first, second)]
    n = min(len(left), len(right))
    if not n:
        return None
    left, right = left[:n], right[:n]
    require(all(a["id"] == b["id"] and a["slot"] == b["slot"] for a, b in zip(left, right, strict=True)),
            "scheduled route differs in shared ID prefix")
    def describe(rows):
        return dict(last_scheduled_ns=rows[-1]["scheduled_ns"], last_release_ns=rows[-1]["release_ns"],
                    last_reply_ns=max(row["sdk_reply_ns"] for row in rows),
                    older_unanswered_p99=top_ranks(rows, "older_unanswered")["p99"]["older_unanswered"],
                    schedule_p99=summarize(rows, all_metrics=False))
    return dict(count=n, full=describe(left), half=describe(right))


def matched(full_result, half_result) -> dict:
    """Compare corresponding measurement blocks of one round by time and by ID."""
    require((full_result["rate_percent"], half_result["rate_percent"]) == (100, 50)
            and full_result["order"] == half_result["order"], "expected full/half pair in one block order")
    rows = []
    for a, b in zip(full_result["blocks"], half_result["blocks"]):
        require((a["index"], a["arm"]) == (b["index"], b["arm"]), "different block identities")
        if a["measurement"] is not None and b["measurement"] is not None:
            rows.append(dict(index=a["index"], arm=a["arm"], time=compare_time(a["measurement"], b["measurement"]),
                             id_prefix=compare_ids(a["measurement"], b["measurement"])))
    return dict(full=full_result["tag"], half=half_result["tag"], order=full_result["order"],
                compares_complete_trials=full_result["complete"] and half_result["complete"], blocks=rows,
                qualification=False)
