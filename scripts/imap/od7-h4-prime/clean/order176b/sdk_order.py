"""Replay §176b loopback clocks and the §176a controls. No data are issued here."""
import argparse
import csv
import hashlib
import json
from collections import Counter
from fractions import Fraction
from functools import lru_cache
from pathlib import Path

RATE = 1745.185762579507
VALUE = "005b6774edce2ecfaa4cf78bf8090daa36cbca5d10b70bd28b855952c10a5698"
OWNERS = (0, 1, 2)
METRICS = tuple(f"{role}/{clock}" for role in ("all", "F0", "F1") for clock in ("schedule", "sdk"))
PHASES = ("warmup", "measurement")


def need(test, message):
    if not test:
        raise ValueError(message)


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def gate(a, b):
    for side in (a, b):
        need(set(side) == set(METRICS) and all(type(v) is int and v > 0 for v in side.values()),
             "expected six positive p99 values in ns per arm")
    return {key: 20 * abs(b[key] - a[key]) <= a[key] for key in METRICS}


def inversions(stamps):
    """Count strict pairs by merging consecutive sorted runs, keeping equal times stable."""
    work = list(stamps)
    size, distance = 1, 0
    while size < len(work):
        merged = []
        for off in range(0, len(work), size * 2):
            left, right = work[off:off + size], work[off + size:off + 2 * size]
            i = j = 0
            while i < len(left) and j < len(right):
                if left[i] <= right[j]:
                    merged.append(left[i])
                    i += 1
                else:
                    distance += len(left) - i
                    merged.append(right[j])
                    j += 1
            merged.extend(left[i:])
            merged.extend(right[j:])
        work = merged
        size *= 2
    return distance


def streaks(order, owners):
    # Filter by owner only AFTER walking the global list. A run resets at a phase boundary.
    prior, length = None, 0
    counts, examples = [0] * 3, [None] * 3
    for rank, i in enumerate(order):
        slot = owners[i]
        length = length + 1 if slot == prior else 1
        prior = slot
        if length >= 5:
            counts[slot] += 1
            if not examples[slot]:
                examples[slot] = order[rank - 4:rank + 1]
    return counts, examples


def clocks(stamps, owners):
    need(len(stamps) == len(owners), "clock coverage")
    ids = list(range(len(owners)))
    order = sorted(ids, key=stamps.__getitem__)
    reverse_ties = sorted(reversed(ids), key=stamps.__getitem__)
    actual, examples = streaks(order, owners)
    reverse, _ = streaks(reverse_ties, owners)
    scheduled, _ = streaks(ids, owners)
    # Choose the earliest fifth in the actual order, irrespective of the slot number.
    ranks = {ordinal: rank for rank, ordinal in enumerate(order)}
    earliest = min((x for x in examples if x), key=lambda x: ranks[x[-1]], default=None)
    results = {}
    for owner in (None, *OWNERS):
        def group(sequence):
            return [i for i in sequence if owner is None or owners[i] == owner]

        original, by_time, opposed = map(group, (ids, order, reverse_ties))
        values = [stamps[i] for i in original]
        drops = [(a, b) for a, b in zip(original, original[1:]) if stamps[a] > stamps[b]]
        counts = Counter(values)
        changed = [(k, a, b) for k, (a, b) in enumerate(zip(original, by_time)) if a != b]
        results["all" if owner is None else str(owner)] = dict(
            rows=len(values), adjacent_drops=len(drops),
            first_drop=[dict(id=i, stamp_ns=stamps[i]) for i in drops[0]] if drops else None,
            displaced=len(changed), first_changed_rank=changed[0] if changed else None,
            displaced_reverse_ties=sum(a != b for a, b in zip(original, opposed)),
            pair_inversions=inversions(values), excess_ties=len(values) - len(counts),
            tied_pairs=sum(n * (n - 1) // 2 for n in counts.values()),
            scheduled_5_plus=sum(scheduled) if owner is None else scheduled[owner],
            actual_5_plus=sum(actual) if owner is None else actual[owner],
            reverse_ties_5_plus=sum(reverse) if owner is None else reverse[owner],
            first_five=earliest if owner is None else examples[owner])
    return results


@lru_cache(maxsize=32768)
def offset(i, rate):
    return round(Fraction.from_float(i / rate) * 10**9)


def audit(raw, plan, rate, clean):
    phase, timer = raw["phase"], raw["timer"]
    dispatch = raw if clean else raw["dispatch"]
    rows = sorted(phase["attempts"], key=lambda a: a["id"])
    slots = plan["slots"]
    releases, reaps = dispatch["releases"], dispatch["reaps"]
    n, m = len(rows), len(reaps)
    need(0 < m <= n <= len(slots) == phase["planned"], "phase length")
    need(list(range(n)) == [a["id"] for a in rows] == [r["id"] for r in releases], "release IDs")
    need(sorted(r["id"] for r in reaps) == list(range(m)), "undrained or duplicate ID")
    need(sorted(r["sequence"] for r in releases + reaps) == list(range(n + m)), "sequence holes")
    for group in (releases, reaps):
        need(all(a["sequence"] < b["sequence"] for a, b in zip(group, group[1:])), "event order")
    need(timer["error"] is None and raw["stop_reason"] is None, "producer or external stop")
    if clean:
        need(raw["transport"] is None and "request_identities" not in raw and
             timer["thread"]["affinity"] == [4], "unexpected tracing or pacer")
    else:
        need(raw.get("rate", rate) == rate, "legacy rate mismatch")
    complete = raw["passed"]
    need(type(complete) is bool, "outcome type")
    if complete:
        need(n == m == len(slots) and phase["first_failure_id"] is None and
             timer["producer_terminal"] == "completed", "incomplete success")
    else:
        last = rows[-1]
        need(m == n - 1 and phase["first_failure_id"] == m and
             last["issue"] == {"kind": "in_flight_limit", "limit": 1024} and
             last["primary"]["start_ns"] is None and last["primary"]["reply_ns"] is None and
             last["permit_ns"] is None and last["owner_slot"] is None, "unexpected failed row")
    origin = raw["clock"]["start_mono_ns"]
    by_id = {r["id"]: r for r in reaps}
    for i, (row, ticket) in enumerate(zip(rows, releases)):
        due = offset(i, rate)
        need(row["scheduled_ns"] == due == ticket["deadline_mono_ns"] - origin and
             due <= ticket["producer_release_ns"] <= ticket["ticket_receive_ns"] <= row["released_ns"],
             f"deadline {i}")
        if i >= m:
            continue
        slot, call = slots[i], row["primary"]
        need(slot["id"] == i and slot["operation"] == "get" and
             row["owner_slot"] == row["endpoint_slot"] == slot["owner"] == slot["endpoint"], f"route {i}")
        need(row["issue"] is None and call["issue"] is None and row["restore"] is None and
             row["observed_value_sha256"] == VALUE, f"value {i}")
        if clean:
            need("read_key_sha256" not in row, "instrumented path")
        else:
            key = plan["keys"][slot["partitions"][0]][0]
            need(row["read_key_sha256"] == hashlib.sha256(key.encode()).hexdigest(), "legacy key")
        need(ticket["sequence"] < by_id[i]["sequence"] and row["released_ns"] <= row["permit_ns"]
             <= row["worker_start_ns"] <= row["key_ready_ns"] <= call["start_ns"] <= call["reply_ns"]
             <= row["done_ns"] <= by_id[i]["reaped_ns"] <= phase["elapsed_ns"], f"event order {i}")
    tail = [] if complete else [r for r in reaps if r["sequence"] > releases[-1]["sequence"]]
    need(complete or len(tail) == phase["peak_active"] == 1024, "incomplete drain")
    window = {}
    if clean:
        end = raw["window_end_ns"]
        active = [r for r in reaps if r["reaped_ns"] > end]
        need(len(active) == raw["active_at_window_end"] and
             (complete or active == tail), "window/drain mismatch")
        window = dict(active_at_close=len(active),
                      starts_after_close=sum(a["primary"]["start_ns"] > end for a in rows[:m]))
    owners = [r["owner_slot"] for r in rows[:m]]
    endpoints = Counter(owners[r["id"]] for r in tail)
    return dict(passed=complete, planned=phase["planned"], released=n, admitted=m, reaped=m,
                peak=phase["peak_active"], stop_id=phase["first_failure_id"], drained=len(tail),
                active_at_close=window.get("active_at_close"), starts_after_close=window.get("starts_after_close"),
                drained_by_slot=[endpoints[s] for s in OWNERS],
                drain_ns=0 if complete else reaps[-1]["reaped_ns"] - rows[-1]["released_ns"],
                counts=[owners.count(s) for s in OWNERS], clocks={
                    "release": clocks([a["released_ns"] for a in rows], [slot["owner"] for slot in slots[:n]]),
                    "permit": clocks([a["permit_ns"] for a in rows[:m]], owners),
                    "sdk": clocks([a["primary"]["start_ns"] for a in rows[:m]], owners)})


def check_boundary(boundary, plan, ref):
    check = boundary["Ok"]
    observation = check["observation"]
    need(all(check[k] is True for k in ("passed", "same_digest", "same_pairs", "same_placement",
                                        "leader_two_term_one")), "owner admission")
    need(check["map_sha256"] == ref["map_sha256"] and observation["leader_slot"] == ref["leader_slot"] == 2,
         "owner identity")
    need(observation["placement"] == plan["placement"] and plan["placement"]["leader"]["term"] == 1,
         "term or placement")
    pairs = observation["owners"]
    need(pairs == ref["owners"] and len(pairs) == 271 and len(observation["pages"]) == 3, "primary/backup")
    for slot, page in enumerate(observation["pages"]):
        need(page["conflicts"] == 0, "ownership conflict")
        for role in ("primary", "backup"):
            need(sorted(page[role]) == [i for i, pair in enumerate(pairs) if pair[role] == slot], "owner page")
    return [page["sequence"] for page in observation["pages"]]


def check_ack(event, expected, actual, reference, digest):
    need(event["quickack_variant"] == "E" and event["planned"] == actual["planned"]
         and event["map_sha256"] == reference["map_sha256"] and event["reference_sha256"] == digest
         and event["passed"] is actual["passed"] and len(event["slots"]) == 3, "ack scope")
    for i, slot in enumerate(event["slots"]):
        need(slot["slot"] == i and slot["expected_values"] == expected[i], "ack plan")
        for trigger in ("value", "window_update"):
            before, after = slot["before"][trigger], slot["after"][trigger]
            delta = {k: after[k] - before[k] for k in before}
            need(all(v >= 0 for v in delta.values()) and
                 all(s["attempts"] == s["successes"] and s["failures"] == s["unbound"] == 0
                     for s in (before, after)), "ack counters")
            if trigger == "value":
                need(delta["successes"] == actual["counts"][i] and delta["skipped"] == 0, "ack coverage")



def validate_reference(position, ref, build):
    need(ref["order176b"] == position["binding"] and ref["build"] == build, "position or build mismatch")
    phases = [block[k] for block in position["blocks"] for k in PHASES]
    need(ref["blocks"] == [x["block"] for x in phases], "block dispatch")
    need(ref["plans"] == {x["block"]["name"]: x["contract"] for x in phases}, "plan contracts")


def local_case(path, position, plans, order, ref):
    expected = (path / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
    actual = {f.relative_to(path).as_posix(): sha(f) for f in path.rglob("*")
              if f.is_file() and f != path / "SHA256SUMS"}
    need(len(actual) == len(expected) and actual == {line[66:]: line[:64] for line in expected},
         "local bundle differs")
    out = path / "evidence"
    local = read(out / "local.json")
    identity = read(out / "order176b.json")
    bound = position["binding"]
    need(local["binding"] == identity["binding"] == bound and
         local["plans"] == identity["plans"] == position["plans"], "swapped local binding")
    need(local["dispatch_scope"] == "planned_only" and local["network"] == "loopback"
         and local["netem"] is local["grid_verified"] is local["qualification"] is False
         and local["diagnostic_only"] is True and local["rate"] == RATE and local["limit"] == 1024
         and local["block_index"] == 0, "scope")
    mapping = order["measurement"][position["plans"]["measurement_sha256"]]
    need(identity["mapping"] == {**mapping, "warmup_scheduled_ns": order["warmup"][str(position["warmup"])]},
         "ID mapping or deadlines")
    first = position["blocks"][0]
    for boundary in ("before", "after"):
        need(read(out / f"contracts-{boundary}.json") == [first[k] for k in PHASES], "wrong phase contract")
    s2 = read(out / "s2-admission.json")
    need(s2["Ok"]["order"] == [2, 0, 1] and read(out / "s2-final.json") == s2
         and read(out / "preload.json") == {"Ok": 271}, "startup or preload")
    measured = plans[position["plans"]["measurement_sha256"]]
    prior = [0, 0, 0]
    for label in ("initial", "preload", "before", "before-issue", "after"):
        seq = check_boundary(read(out / f"owners-{label}.json"), measured, ref)
        need(all(p <= n for p, n in zip(prior, seq)), "owner sequence regressed")
        prior = seq
    rows = []
    digest = sha(out / "local.json")
    for phase in PHASES:
        planfile = out / ("warmup-plan.json" if phase == "warmup" else "plan.json")
        key = position["plans"][phase + "_sha256"]
        plan = plans[key]
        need(sha(planfile) == key and read(planfile) == plan, "plan mismatch")
        receipt = out / f"{phase}.json"
        data = audit(read(receipt), plan, RATE, True)
        issue = read(out / f"{phase}-issue.json")
        expected = Counter(s["owner"] for s in plan["slots"])
        check_ack(read(out / f"quickack-block-000-{phase}.json"), expected, data, ref, digest)
        need((data["passed"] and issue is None) or (not data["passed"] and
             issue == "QUICKACK did not reconcile with fixed owner GETs and variant"), "issue receipt")
        rows.append(dict(position=position["position"], variant=position["variant"], phase=phase,
                         source_sha256=sha(receipt), **data))
    result = read(out / "result.json")
    passed = all(row["passed"] for row in rows)
    need(result["position"] == position["position"] and result["local_reference_sha256"] == digest
         and result["passed"] is passed and result["qualification"] is False
         and int((path / "result.code").read_text()) == (0 if passed else 101), "runner outcome")
    return rows


def legacy(previous, plans):
    rows = []
    for i, variant, scale in ((1, "cap4", 1), (2, "original", 1), (3, "cap4", 1),
                              (4, "cap4", 4), (5, "original", 4)):
        name = f"loopback{i:02}"
        folder = previous / ("rust02" if i == 1 else "rust03") / name / "evidence"
        for phase in (("measurement",) if i == 1 else PHASES):
            source = folder / f"loopback-{variant}-{phase}.json"
            raw = read(source)
            data = audit(raw, plans[raw["plan_sha256"]], RATE / scale, False)
            rows.append(dict(series="176a", position=name, variant=variant, phase=phase,
                             source_sha256=sha(source), **data))
    return rows


def export_tables(dest, rows):
    dest.mkdir()
    with (dest / "replay.json").open("x", encoding="utf-8") as file:
        json.dump(rows, file, indent=2, sort_keys=True)
        file.write("\n")
    for name in ("phases", "clocks"):
        with (dest / f"{name}.csv").open("x", newline="", encoding="utf-8") as file:
            writer = None
            for record in rows:
                core = {k: record[k] for k in ("series", "position", "variant", "phase")}
                if name == "phases":
                    lines = [{k: v for k, v in record.items() if k != "clocks"}]
                else:
                    lines = [dict(**core, clock=clock, owner=slot, **values)
                             for clock, subset in record["clocks"].items() for slot, values in subset.items()]
                for line in lines:
                    if writer is None:
                        writer = csv.DictWriter(file, fieldnames=list(line), lineterminator="\n")
                        writer.writeheader()
                    writer.writerow({k: json.dumps(v, separators=(",", ":")) if isinstance(v, (list, tuple))
                                     else v for k, v in line.items()})


def run(stage, dest, series):
    build = stage / "rust02"
    export = build / "export"
    # This replay is pinned to the two retained local series. A new build needs its own registration.
    need(sha(export / "manifest.json") == "32c5070a1b678dbc05cbd0157dbee2633cfeeee7aba1c836741bd16e32b45a17"
         and sha(build / "od7-order176b.json") == "a407d834797a71efb1cefe63936dc22bbd0a4d14a46825eaf01c3ca74cb24745"
         and sha(stage / "registration-01/summary.json") == "5b41d2cdf3ce013e56dd6fbd88b461a21108902ef5b086121cbc94d09936e920",
         "unknown build or dry export")
    for filename, digest in read(export / "manifest.json")["files"].items():
        need(sha(export / filename) == digest, "dry export hash")
    positions = read(export / "positions.json")["positions"]
    plans = read(export / "plans.json")
    order = read(export / "order.json")
    registration = stage / "registration-01"
    binary = read(registration / "summary.json")["build"]
    hashes = [l.split()[0] for l in (build / "binaries.sha256").read_text().splitlines()]
    need(hashes == [binary["harness_sha256"], binary["daemon_sha256"]], "binary hashes")
    need(len(positions) == len({p["position"] for p in positions}) == 14, "matrix")
    rows = legacy(stage.parent / "section-176a", plans)
    for name in series:
        directory = build if name == "first" else build / name
        need(len(list(directory.glob("local-*"))) == 14, "incomplete set")
        for i, p in enumerate(positions, 1):
            filename = registration / p["position"] / "reference.json"
            expected = read(registration / "summary.json")["receipts"][p["position"]]
            need(sha(filename) == expected["reference_sha256"], "reference hash")
            ref = read(filename)
            validate_reference(p, ref, binary)
            current = local_case(directory / f"local-{i:02}-{p['position']}", p, plans, order, ref)
            rows.extend(dict(series=name, **record) for record in current)
    export_tables(dest, rows)
    for name in ("176a", *series):
        group = [r for r in rows if r["series"] == name]
        print(name, "phases", len(group), "complete", sum(r["passed"] for r in group),
              "admitted", sum(r["admitted"] for r in group), "drained", sum(r["drained"] for r in group))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("stage", type=Path)
    cli.add_argument("dest", type=Path)
    cli.add_argument("--series", choices=("first", "isolated"), nargs="+", default=["first", "isolated"])
    options = cli.parse_args()
    run(options.stage, options.dest, options.series)
