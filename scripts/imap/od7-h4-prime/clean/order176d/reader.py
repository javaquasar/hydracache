"""Read the §176d workflow and replay archived §176b loopback GETs offline."""
import argparse
from collections import Counter
import csv
from fractions import Fraction
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import tarfile

RATE = 1745.185762579507
LIMIT = 1024
MAP = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"
VALUE = "005b6774edce2ecfaa4cf78bf8090daa36cbca5d10b70bd28b855952c10a5698"
DOC = Path("docs/testing/imap/0.75")
MATRIX = DOC / "od7-local-176a/tables/matrix.csv"
ORDINAL = DOC / "od7-local-176/tables/order.csv"
MATRIX_SHA = "065c39355a369882f8f34203a2773bf9dace4019af8fd68a6a784b89a38d39a9"
ORDINAL_SHA = "aeb3a8e64997971b769166658bed127286858fe0f2d1b659784200b36a6fd196"
SOURCE_SHA = "728854a2fdb5ff438640acaa224902afb89e4f8935e5fbb1cb306ad1c09ce525"
PHASES = ("warmup", "measurement")
FROZEN_MANIFEST = "32c5070a1b678dbc05cbd0157dbee2633cfeeee7aba1c836741bd16e32b45a17"


class Refused(ValueError):
    """The evidence violates a contract."""


def need(ok, explanation):
    if not ok:
        raise Refused(explanation)


def sha(path):
    need(path.is_file() and not path.is_symlink(), "missing or linked required file")
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def read(path):
    def unique(pairs):
        items = dict(pairs)
        need(len(items) == len(pairs), "duplicate JSON key")
        return items
    return json.loads(path.read_bytes(), object_pairs_hook=unique)


def write(path, report):
    with path.open("x", encoding="utf-8", newline="\n") as f:
        json.dump(report, f, sort_keys=True, indent=2)
        f.write("\n")


def safe(folder, text):
    name = PurePosixPath(text)
    need(not name.is_absolute() and ".." not in name.parts and name.parts and name.as_posix() == text
         and not any(":" in p or "\\" in p for p in name.parts), "invalid manifest path")
    path = folder / text
    need(path.resolve().is_relative_to(folder.resolve()), "manifest path escaped bundle")
    return path


def verify_hashes(folder, pins, excluded):
    actual = {p.relative_to(folder).as_posix() for p in folder.rglob("*")
              if p.is_file() and p.relative_to(folder).as_posix() not in excluded}
    need(set(pins) == actual, "missing or extra manifest member")
    for name, digest in pins.items():
        need(re.fullmatch(r"[a-f0-9]{64}", digest) and sha(safe(folder, name)) == digest,
             f"file digest differs: {name}")


def sha_manifest(folder):
    lines = (folder / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
    need(all(re.fullmatch(r"[a-f0-9]{64}  [^\r\n]+", row) for row in lines), "bad SHA256SUMS line")
    pins = {row[66:]: row[:64] for row in lines}
    need(len(pins) == len(lines), "duplicate member in SHA256SUMS")
    verify_hashes(folder, pins, {"SHA256SUMS"})
    return len(pins)


def csv_rows(file, expected):
    need(sha(file) == expected, "source CSV checksum")
    with file.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def position_binding(row):
    pos = {k: (int(v) if k in {"warmup", "measured", "traversal"} else v) for k, v in row.items()
           if k not in {"policy", "generator", "sensors"}}
    return dict(schema_version=1, diagnostic_only=True, qualification=False, matrix_sha256=MATRIX_SHA,
                ordinal_sha256=ORDINAL_SHA, source_sha256=SOURCE_SHA, position=pos)


def deadlines(count):
    return [round(Fraction.from_float(i / RATE) * 1_000_000_000) for i in range(count)]


def contract_maps(measured, original, warmup, order, scope):
    total = scope["measured"]
    first = scope["warmup"]
    orig = original["slots"]
    actual = measured["slots"]
    permutation = order[:total] if scope["variant"] == "cap4" else list(range(total))
    backward = [0] * total
    need(len(orig) == 12288 and len(actual) == total and sorted(permutation) == list(range(total)),
         "ordinal mapping mismatch or dropped ID")
    for i, j in enumerate(permutation):
        backward[j] = i
        need(orig[j]["id"] == j and orig[j]["operation"] == "get" and actual[i] == (orig[j] | {"id": i})
             and actual[i]["owner"] == actual[i]["endpoint"], f"movement changed item {i}")
    for plan in (measured, warmup):
        need({k: v for k, v in plan.items() if k != "slots"} == {k: v for k, v in original.items() if k != "slots"},
             "route, placement, or values differ")
    need(warmup["slots"] == orig[:first], "warmup must be original prefix")
    return dict(original_by_ordinal=permutation, ordinal_by_original=backward,
                scheduled_ns=deadlines(total), warmup_scheduled_ns=deadlines(first))


def owners_boundaries(read_doc, plan, ref):
    pairs = ref["owners"]
    sequences = [0, 0, 0]
    logits = []
    for label in ("initial", "preload", "before", "before-issue", "after"):
        witness = read_doc(f"owners-{label}.json")["Ok"]
        need(all(witness[k] is True for k in ("leader_two_term_one", "passed", "same_digest", "same_pairs", "same_placement"))
             and witness["map_sha256"] == ref["map_sha256"] == MAP, "owner boundary did not pass")
        obs = witness["observation"]
        current = obs["placement"]
        need(obs["leader_slot"] == ref["leader_slot"] == 2 and current == plan["placement"]
             and current["leader"]["term"] == 1 and len(obs["owners"]) == 271
             and obs["owners"] == pairs and current["primary"] == [x["primary"] for x in pairs],
             "observed owner term, epoch, or pairs differ")
        need(len(obs["pages"]) == 3, "missing owner page")
        for slot, p in enumerate(obs["pages"]):
            need(p["conflicts"] == 0 and type(p["sequence"]) is int and p["sequence"] >= sequences[slot],
                 "owner page regressed")
            sequences[slot] = p["sequence"]
            for role in ("primary", "backup"):
                need(sorted(p[role]) == [j for j, pair in enumerate(pairs) if pair[role] == slot],
                     "owner page does not match adopted map")
        logits.append(label)
    return logits


def phase_outcome(raw, plan, scheduled, require_full=False):
    """Join planner IDs, absolute timer, actual SDK events and controller reaps."""
    need(raw["transport"] is None and "request_identities" not in raw and raw["stop_reason"] is None,
         "unexpected tracing or external stop")
    summary = raw["phase"]
    slots = plan["slots"]
    attempts = sorted(summary["attempts"], key=lambda a: a["id"])
    releases, reaps = raw["releases"], raw["reaps"]
    n, m = len(attempts), len(reaps)
    count = len(slots)
    need(summary["planned"] == count == len(scheduled) and 0 < m <= n <= count, "phase counts differ")
    need([a["id"] for a in attempts] == [r["id"] for r in releases] == list(range(n)),
         "release count, missing ID or duplicate")
    by_id = {r["id"]: r for r in reaps}
    need(sorted(by_id) == list(range(m)) and len(by_id) == m, "admitted ID not reaped once")
    by_sequence = sorted([(r["sequence"], 1, r) for r in releases] + [(r["sequence"], -1, r) for r in reaps],
                         key=lambda item: item[0])
    need([s for s, _, _ in by_sequence] == list(range(n + m)), "dispatch sequence missing or duplicated")
    complete = raw["passed"] is True
    need(complete or raw["passed"] is False, "invalid completed status")
    timer = raw["timer"]
    need(timer["error"] is None and timer["thread"]["affinity"] == [4], "timer witness differs")
    timer_origin = raw["clock"]["start_mono_ns"]
    need(timer["producer_terminal"] == ("completed" if complete else "receiver_closed"), "timer termination differs")
    if complete:
        need(count == m == n and summary["first_failure_id"] is None, "false positive on incomplete phase")
    else:
        last = attempts[-1]
        need(not require_full and m == n - 1 and last["id"] == summary["first_failure_id"] == m
             and last["issue"] == {"kind": "in_flight_limit", "limit": LIMIT} and last["owner_slot"] is None
             and last["permit_ns"] is None and last["primary"]["start_ns"] is None
             and last["primary"]["reply_ns"] is None, "incomplete phase does not describe genuine refusal")
    observed_peak = peak = 0
    active = set()
    for _, op, row in by_sequence:
        i = row["id"]
        if op == 1:
            if i < m:
                need(i not in active and len(active) < LIMIT, "invalid admission before release")
                active.add(i)
                peak = max(peak, len(active))
            else:
                observed_peak = len(active)
        else:
            need(i in active, "reap without release")
            active.remove(i)
    need(not active and peak == summary["peak_active"], "undrained phase or peak mismatch")
    if not complete:
        need(observed_peak == LIMIT, "refusal did not reach inflight cap")
    counts = Counter()
    end = raw["window_end_ns"]
    for row, ticket in zip(attempts, releases, strict=True):
        i = row["id"]
        due = scheduled[i]
        need(row["scheduled_ns"] == due == ticket["deadline_mono_ns"] - timer_origin
             and due <= ticket["producer_release_ns"] <= ticket["ticket_receive_ns"] <= row["released_ns"],
             f"release or absolute deadline differs for ID {i}")
        if i >= m:
            continue
        slot, rpc, reap = slots[i], row["primary"], by_id[i]
        need(row["owner_slot"] == row["endpoint_slot"] == slot["owner"] == slot["endpoint"]
             and row["issue"] is None and rpc["issue"] is None and row["restore"] is None
             and row["observed_value_sha256"] == VALUE, f"route or payload differs for ID {i}")
        need("read_key_sha256" not in row and ticket["sequence"] < reap["sequence"]
             and row["released_ns"] <= row["permit_ns"] <= row["worker_start_ns"] <= row["key_ready_ns"]
             <= rpc["start_ns"] <= rpc["reply_ns"] <= row["done_ns"] <= reap["reaped_ns"] <= summary["elapsed_ns"],
             f"execution clock or unexpected key instrumentation for ID {i}")
        counts[row["owner_slot"]] += 1
    post = Counter(attempts[r["id"]]["owner_slot"] for r in reaps if r["reaped_ns"] > end)
    late_start = sum(row["primary"]["start_ns"] > end for row in attempts[:m])
    if not complete:
        refused = releases[-1]
        need(all(row["permit_ns"] <= end for row in attempts[:m])
             and sum(r["sequence"] > refused["sequence"] for r in reaps) == LIMIT == sum(post.values()),
             "refusal to drain boundary differs")
    need(sum(post.values()) == raw["active_at_window_end"], "window active and observed reaps differ")
    sdk = sorted(attempts[:m], key=lambda row: row["primary"]["start_ns"])
    streaks = Counter()
    previous = None
    length = 0
    for row in sdk:
        owner = row["owner_slot"]
        length = length + 1 if owner == previous else 1
        previous = owner
        if length >= 5:
            streaks[owner] += 1
    return dict(complete=complete, planned=count, released=n, reaped=m,
                refused_id=summary["first_failure_id"], peak=peak, after_window=[post[i] for i in range(3)],
                entered_sdk_after_window=late_start, successful_by_owner=[counts[i] for i in range(3)],
                sdk_streak_5_plus=[streaks[i] for i in range(3)],
                tied_sdk_starts=m-len({a["primary"]["start_ns"] for a in sdk}))


def series_inputs(frozen, matrix=MATRIX, ordinal=ORDINAL):
    need(sha(frozen / "manifest.json") == FROZEN_MANIFEST, "unexpected §176b archive catalog")
    manifest = read(frozen / "manifest.json")
    verify_hashes(frozen, manifest["files"], {"manifest.json"})
    matrix_rows = csv_rows(matrix, MATRIX_SHA)
    permutation_rows = csv_rows(ordinal, ORDINAL_SHA)
    permutation = [int(x["original_id"]) for x in permutation_rows]
    need([int(x["proposed_ordinal"]) for x in permutation_rows] == list(range(12288))
         and sorted(permutation) == list(range(12288)), "cap4 source order not a permutation")
    plans = read(frozen / "plans.json")
    original = plans["b467ce72f2753fb36c44a7b61f0f7843d194b371af9afd532122e08fe86958ec"]
    docs = read(frozen / "positions.json")
    positions = {}
    need(len(matrix_rows) == len(docs["positions"]) == 14, "unexpected position catalog size")
    for row, doc in zip(matrix_rows, docs["positions"], strict=True):
        pos = row["position"]
        need(pos not in positions and doc["position"] == pos and doc["binding"] == position_binding(row),
             "position or scope differs")
        scope = doc["binding"]["position"]
        by_phase = {p: plans[doc["plans"][p + "_sha256"]] for p in PHASES}
        mapping = contract_maps(by_phase["measurement"], original, by_phase["warmup"], permutation, scope)
        positions[pos] = dict(doc=doc, plans=by_phase, mapping=mapping)
    return positions


def quickack(raw, stamp, stats, plan):
    expected = Counter(s["owner"] for s in plan["slots"])
    need(raw["map_sha256"] == MAP and raw["quickack_variant"] == "E" and raw["reference_sha256"] == stamp
         and raw["planned"] == stats["planned"] and raw["passed"] is stats["complete"]
         and [s["slot"] for s in raw["slots"]] == [0, 1, 2], "QUICKACK stamp or verdict differs")
    for i, row in enumerate(raw["slots"]):
        need(row["expected_values"] == expected[i] and row["variant"] == "E", "QUICKACK owner scope differs")
        for family in ("value", "window_update"):
            before, after = row["before"][family], row["after"][family]
            for counter in ("attempts", "successes", "failures", "unbound", "skipped"):
                need(type(before[counter]) is int and type(after[counter]) is int and
                     0 <= before[counter] <= after[counter], "QUICKACK counter regressed")
            need(before["attempts"] == before["successes"] and after["attempts"] == after["successes"]
                 and before["failures"] == after["failures"] == before["unbound"] == after["unbound"] == 0,
                 "QUICKACK counter failed")
            if family == "value":
                need(after["successes"] - before["successes"] == stats["successful_by_owner"][i]
                     and after["skipped"] == before["skipped"], "QUICKACK actual prefix differs")


def loopback_attempt(folder, expected, reference):
    count = sha_manifest(folder)
    evidence = folder / "evidence"
    get = lambda file: read(evidence / file)
    local = get("local.json")
    order = get("order176b.json")
    doc = expected["doc"]
    binding = doc["binding"]
    position = binding["position"]["position"]
    need(local["dispatch_scope"] == "planned_only" and local["network"] == "loopback"
         and local["grid_verified"] is local["netem"] is local["qualification"] is False
         and local["local_loopback"] is local["diagnostic_only"] is True,
         "unexpected archive runtime scope")
    need(local["binding"] == order["binding"] == binding and local["plans"] == order["plans"] == doc["plans"]
         and order["mapping"] == expected["mapping"] and local["map_sha256"] == MAP
         and local["block_index"] == 0 and local["limit"] == LIMIT and local["rate"] == RATE and local["pacer_cpu"] == 4,
         "local bundle phase, scope, position, or mapping changed")
    need(get("preload.json") == {"Ok": 271}, "preload result differs")
    s2 = get("s2-admission.json")
    need(s2 == get("s2-final.json") and s2["Ok"]["order"] == [2, 0, 1]
         and s2["Ok"]["profile"] == "clean-s2" and len(s2["Ok"]["proofs"]) == 7, "observed local S2 proof differs")
    bounds = owners_boundaries(get, expected["plans"]["measurement"], reference)
    need(get("contracts-before.json") == get("contracts-after.json") == [doc["blocks"][0][p] for p in PHASES],
         "local block boundary contracts differ")
    phases = {}
    for p, dispatch in zip(PHASES, ("warmup_scheduled_ns", "scheduled_ns"), strict=True):
        file = "warmup-plan.json" if p == "warmup" else "plan.json"
        plan = expected["plans"][p]
        need(sha(evidence / file) == doc["plans"][p + "_sha256"] and get(file) == plan,
             "local phase plan identity differs")
        stats = phase_outcome(get(p + ".json"), plan, order["mapping"][dispatch], require_full=p == "warmup")
        issue = None if stats["complete"] else "QUICKACK did not reconcile with fixed owner GETs and variant"
        need(get(p + "-issue.json") == issue, "archived phase issue differs")
        quickack(get(f"quickack-block-000-{p}.json"), sha(evidence / "local.json"), stats, plan)
        phases[p] = stats
    result = get("result.json")
    passed = all(p["complete"] for p in phases.values())
    need(result["passed"] is passed and result["local_reference_sha256"] == sha(evidence / "local.json")
         and result["position"] == position and result["qualification"] is False
         and int((folder / "result.code").read_text()) == (0 if passed else 101), "phase completion or run seal differs")
    return dict(position=position, kind=doc["phase"], variant=doc["variant"], manifests=count,
                owner_boundaries=bounds, phases=phases, attempt_completed=passed, real_gets=True,
                station_evidence=False, can_close_position=False, qualification=False)


def loopback(previous):
    build = previous / "rust02"
    positions = series_inputs(build / "export")
    report = {}
    for label, root in (("first", build), ("isolated", build / "isolated")):
        rows = []
        need(len(list(root.glob("local-*"))) == len(positions), "unexpected local attempt count")
        for index, (pos, expected) in enumerate(positions.items(), 1):
            folder = root / f"local-{index:02}-{pos}"
            ref = read(previous / "registration-01" / pos / "reference.json")
            rows.append(loopback_attempt(folder, expected, ref))
        totals = Counter()
        for row in rows:
            for phase in PHASES:
                stats = row["phases"][phase]
                totals[phase + "_reaped"] += stats["reaped"]
                totals["reaped_after_window"] += sum(stats["after_window"])
                totals["sdk_starts_after_window"] += stats["entered_sdk_after_window"]
            measure = row["phases"]["measurement"]
            if measure["refused_id"] is not None:
                totals["stops"] += 1
                totals["after_refusals"] += sum(measure["after_window"])
                totals["sdk_starts_after_refusals"] += measure["entered_sdk_after_window"]
        report[label] = dict(positions=len(rows), passed=sum(x["attempt_completed"] for x in rows), rows=rows,
                             totals=dict(totals))
        print(label, report[label]["passed"], "complete", totals, flush=True)
    return dict(result="PASS", historical_loopback_only=True, can_close_position=False, qualification=False,
                series=report)


MODEL_SCOPE = "local_registered_model"
STEADY = ("admission", "placement", "write-counters", "readiness", "warmup",
          "admission", "readiness", "measurement", "write-counters", "readiness", "placement", "admission")
FINAL = ("after-placement", "admission", "cleanup")
FAULTS = {
    # position, number of written blocks, index for a block-scoped error, phase
    "before-issue-late": ("comparison-1-cap4", 3, 2, "before-issue"),
    "warmup-and-before-issue": ("aa-2-original", 2, 1, "warmup"),
    "measurement-failure": ("comparison-2-original", 2, 1, "measurement"),
    "after-block-failure": ("comparison-2-cap4", 3, 2, "after"),
    "final-failure": ("calibration-1-cap4", 4, None, "final"),
    "cleanup-failure": ("calibration-1-original", 4, None, "cleanup"),
}


def model_stamp(doc, stamp):
    need(doc["schema_version"] == 2 and doc["quickack_variant"] == "E"
         and doc["reference_sha256"] == stamp and doc["map_sha256"] == MAP, "native receipt stamp differs")
    need(doc["scope"] == MODEL_SCOPE and doc["synthetic"] is True, "model scope missing or substituted")


def can_close_real_position(document):
    """The offline reader recognizes evidence but has no external acceptance authority."""
    scope = document.get("scope")
    if scope == MODEL_SCOPE or document.get("synthetic") is True or document.get("actual_io") is False:
        raise Refused("model cannot close an externally measured position")
    if document.get("historical_loopback_only") or document.get("local_loopback"):
        raise Refused("historical local execution cannot close a new position")
    raise Refused("no independently issued real position in this offline reader")


def reference_binding(ref, expect, build):
    doc = expect["doc"]
    phases = [block[p] for block in doc["blocks"] for p in PHASES]
    need(ref["order176b"] == doc["binding"] and ref["build"] == build and ref["map_sha256"] == MAP
         and ref["quickack_variant"] == "E" and ref["leader_slot"] == 2
         and len(ref["owners"]) == 271, "registered scope or build differs")
    need(ref["blocks"] == [x["block"] for x in phases]
         and ref["plans"] == {x["block"]["name"]: x["contract"] for x in phases},
         "registered block sequence or ordered contracts differ")
    need(ref["cpu"]["grid"] == ["1", "2", "3"], "registered CPU grid differs")


def model_boundary(doc, stamp, label, phase_docs, plans, expected_ref, sequence, failed=False):
    model_stamp(doc, stamp)
    need(doc["boundary"] == label and doc["label"] == label and doc["passed"] is (not failed),
         "block boundary identity or outcome differs")
    need((doc["error"] is None) is (not failed) and (doc["issue"] is None) is (not failed)
         and doc["error"] == doc["issue"],
         "admission failure did not retain reason")
    expected = []
    contracts = {}
    for p in phase_docs:
        name = p["block"]["name"]
        kind = "warmup" if p["block"]["prefix"] else "measurement"
        expected.append(p | {"plan_sha256": plans[kind + "_sha256"]})
        contracts[name] = {"Ok": p["contract"]}
    need(doc["phases"] == expected and doc["plans"] == contracts, "block boundary plan/phase differs")
    obs = doc["observation"]["Ok"]
    need(doc["observation_source"] == "modeled_from_verified_reference" and not doc["member_pids"]
         and set(doc["runtime"]) == {"Err"}, "modeled map promoted to runtime evidence")
    need(obs["leader_slot"] == 2 and obs["placement"]["leader"]["term"] == (2 if failed else 1)
         and obs["owners"] == expected_ref["owners"]
         and obs["placement"]["primary"] == [x["primary"] for x in expected_ref["owners"]],
         "model owner term or complete map differs")
    need(len(obs["pages"]) == 3, "missing modeled owner page")
    for i, page in enumerate(obs["pages"]):
        need(page["sequence"] == sequence and page["conflicts"] == 0 and page["page_ages_ms"] == [0] * 5,
             "modeled owner page sequence or freshness differs")
        for role in ("primary", "backup"):
            need(page[role] == [j for j, pair in enumerate(obs["owners"]) if pair[role] == i],
                 "modeled owner page differs from map")
    return obs["placement"]


def model_cycle(evidence, expected, ref, stamp, case, config_sha):
    doc = expected["doc"]
    selected = doc["binding"]["position"]
    target = doc["position"]
    fault = FAULTS.get(case)
    if fault:
        need(fault[0] == target, "negative control uses another position")
        _, block_count, failure_index, failure = fault
    else:
        block_count, failure_index, failure = len(doc["blocks"]), None, None
        need(case == target, "unknown model control")
    def get(name):
        file = evidence / name
        need(file.is_file() and not file.is_symlink(), f"missing required native receipt: {name}")
        return read(file)

    manifest = get("manifest.json")
    need(manifest["schema_version"] == 1, "unexpected manifest schema")
    verify_hashes(evidence, manifest["files"], {"manifest.json"})
    wrapped = get("owners-reference.json")
    need(wrapped == {"reference": ref, "sha256": stamp}, "actual admitted reference differs from configured bytes")
    scope = get("scope.json")
    need(scope["scope"] == MODEL_SCOPE and scope["position"] == target and scope["case"] == case
         and scope["diagnostic_only"] is scope["synthetic"] is True
         and scope["execution_authorized"] is scope["qualification"] is scope["actual_io"] is False
         and scope["dispatch_scope"] == "planned_only" and scope["native_readiness"] is False and scope["grid_verified"] is False
         and scope["network"] == "model" and scope["netem"] is False and scope["reference_scope"] == "native_admission"
         and scope["config_sha256"] == config_sha,
         "model scope or authority invalid")
    run = get("run.json")
    stage = "policy_comparison" if selected["phase"] == "comparison" else selected["phase"]
    model_stamp(run, stamp)
    need(run["order176b"] == doc["binding"] and run["order"] == selected["block_order"] and run["stage"] == stage
         and run["observation_sensors"] == "off" and run["paced_in_flight_limit"] == LIMIT and run["rate"] == RATE
         and run["operations_per_block"] == selected["measured"] and run["warmup_operations"] == selected["warmup"]
         and run["diagnostic_only"] is True and run["qualification"] is False and run["config_sha256"] == config_sha,
         "run position or controller parameters differ")
    for p, filename in (("measurement", "plan.json"), ("warmup", "warmup-plan.json")):
        need(sha(evidence / filename) == doc["plans"][p + "_sha256"] and get(filename) == expected["plans"][p],
             "plan reordered, or cap4 leaked into warmup")
    order = get("order176b.json")
    need(order["mapping"] == expected["mapping"] and order["plans"] == doc["plans"]
         and order["binding"] == doc["binding"] and order["qualification"] is False,
         "run mapping, scheduled times or phase scope differs")
    blocks = doc["blocks"]
    plans = doc["plans"]
    events = get("events.json")
    need([v["sequence"] for v in events] == list(range(len(events))), "event ID sequence differs")
    need(sorted(p.name for p in evidence.glob("block-*.json")) == [f"block-{i:03}.json" for i in range(block_count)],
         "block omission or progress after stop")
    all_phases = [block[p] for block in blocks for p in PHASES]
    allowed = get("native-admission.json")
    model_stamp(allowed, stamp)
    need(allowed["passed"] is True and allowed["config_sha256"] == config_sha
         and allowed["build"] == ref["build"] and allowed["cpu"] == ref["cpu"]
         and allowed["verified_phase_contracts"] == len(all_phases)
         and allowed["cpu_scope"] == {"harness": "observed", "members": "registered", "grid": "registered"},
         "native admission or CPU observations differ")
    need(events[0]["event"] == "admission" and events[0]["data"] ==
         {"label": "before-preload", "passed": True, "plans": len(all_phases), "issue": None}, "missing preload admission")
    model_boundary(get("owners-before-preload.json"), stamp, "before-preload", all_phases, plans, ref, 1)
    cursor = 1
    counted = Counter(boundaries=2)
    retained_issue = None
    for i, block in enumerate(blocks[:block_count]):
        bad = failure_index == i
        no_measure = bad and failure in ("before-issue", "warmup")
        expected_order = STEADY if not no_measure else STEADY[:7] + STEADY[8:]
        window = events[cursor:cursor + len(expected_order)]
        need(tuple(e["event"] for e in window) == expected_order, "admission, warmup, and measurement order differs")
        cursor += len(expected_order)
        gate_events = iter(event for event in window if event["event"] == "admission")
        label = f"block-{i:03}"
        for tag in ("before", "before-issue", "after"):
            phase_docs = [block["measurement"]] if tag == "before-issue" else [block[p] for p in PHASES]
            gate_event = next(gate_events)
            gate = gate_event["data"]
            reject = (no_measure and tag == "before-issue") or (bad and failure == "after" and tag == "after")
            boundary = label + "-" + tag
            receipt = get(f"owners-{boundary}.json")
            place = model_boundary(receipt, stamp, boundary, phase_docs, plans, ref, gate_event["sequence"] + 1, reject)
            planned_place = expected["plans"]["measurement"]["placement"]
            target_place = (planned_place | {"leader": planned_place["leader"] | {"term": 2}}) if reject else planned_place
            need(place == target_place
                 and gate["label"] == boundary and gate["passed"] is (not reject)
                 and gate["plans"] == len(phase_docs) and gate["issue"] == receipt["issue"],
                 "observed boundary, place or runtime event differs")
            counted["boundaries"] += 1
        raw = get(label + ".json")
        model_stamp(raw, stamp)
        need(raw["index"] == i and raw["arm"] == block["label"] and raw["plan_sha256"] == plans["measurement_sha256"]
             and raw["warmup_plan_sha256"] == plans["warmup_sha256"]
             and raw["order176b"] == doc["binding"] and raw["config_sha256"] == config_sha,
             "block stamp or bound phase plans differ")
        statuses = raw["readiness"]
        planned_place = expected["plans"]["measurement"]["placement"]
        for boundary in ("before", "at_window", "after"):
            entries = statuses[boundary]["Ok"]
            need(len(entries) == 3 and all(x["scope"] == MODEL_SCOPE and x["status"] == 200 and
                 x["imap"]["reason"] == "ready" and x["imap"]["epoch"] == planned_place["leader"]["epoch"] and
                 x["consensus"]["quorum_ok"] is True for x in entries), "modeled readiness receipt differs")
        need(raw["placement"]["before"] == raw["placement"]["after"] == {"Ok": planned_place},
             "modeled placement check differs")
        phase_failed = bad and failure in ("before-issue", "warmup", "measurement")
        need(raw["passed"] is (not phase_failed) and (raw["issue"] is not None) is phase_failed,
             "block verdict masks phase failure")
        for p in PHASES:
            called = [event["data"] for event in window if event["event"] == p]
            poll_file = evidence / f"owners-{label}-{p}-poll-successors.json"
            if no_measure and p == "measurement":
                need(not called and raw[p] is None and not poll_file.exists(), "measurement issued after refused boundary")
                continue
            need(len(called) == 1 and raw[p] == called[0], "phase call and persisted body disagree")
            phase = called[0]
            failed = bad and failure == p
            need(phase["scope"] == MODEL_SCOPE and phase["synthetic"] is True
                 and phase["index"] == i and phase["phase"] == p and phase["pacer_cpu"] == 4
                 and phase["declared_count"] == phase["plan_slot_count"] == selected["warmup" if p == "warmup" else "measured"]
                 and phase["plan_sha256"] == plans[p + "_sha256"] and phase["passed"] is (not failed),
                 "model phase count, clock parameters or source plan differs")
            poll = read(poll_file)
            model_stamp(poll, stamp)
            need({k: v for k, v in poll.items() if k not in ("schema_version", "reference_sha256", "map_sha256", "quickack_variant")} == phase,
                 "poll receipt or phase status differs")
            counted[p] += 1
        if phase_failed:
            first = (raw["warmup"]["issue"] if failure == "warmup" else raw["measurement"]["issue"]
                     if failure == "measurement" else get(f"owners-{label}-before-issue.json")["issue"])
            need(isinstance(first, str) and first and raw["issue"] == first, "first failure lost or replaced")
            retained_issue = first
    ending = events[cursor:]
    need(tuple(e["event"] for e in ending) == FINAL, "after-placement, final or cleanup missing")
    final = get("owners-final.json")
    model_boundary(final, stamp, "final", all_phases, plans, ref, ending[1]["sequence"] + 1, failure == "final")
    need(ending[1]["data"]["label"] == "final" and ending[1]["data"]["passed"] is final["passed"]
         and ending[1]["data"]["issue"] == final["issue"], "final state and event disagree")
    after_placement = {"scope": MODEL_SCOPE, "slots": [0, 1, 2], "simulated": True}
    need(ending[0]["data"] == get("placement-after.json") == get("placement-threads-after.json") == after_placement,
         "missing modeled final placement")
    cleanup = get("cleanup-local.json")
    need(cleanup["scope"] == MODEL_SCOPE and cleanup["passed"] is ending[2]["data"]["passed"]
         and cleanup["passed"] is (failure not in ("warmup", "cleanup"))
         and (cleanup["issue"] is None) is cleanup["passed"], "cleanup did not preserve result")
    verdict = get("verdict.json")
    model_stamp(verdict, stamp)
    need(verdict["attempted_blocks"] == block_count and verdict["planned_blocks"] == len(blocks)
         and verdict["config_sha256"] == config_sha and verdict["passed"] is (fault is None)
         and (verdict["error"] is None) is (fault is None),
         "run verdict masks incomplete work or cleanup")
    try:
        can_close_real_position(run)
    except Refused as e:
        need(str(e) == "model cannot close an externally measured position", "model refusal has wrong cause")
    else:
        raise AssertionError("model accepted for real position")
    return dict(case=case, position=target, format="short" if selected["phase"] == "calibration" else "long",
                native_manifest_sha256=sha(evidence / "manifest.json"), actual_reference_sha256=stamp,
                events=len(events), counts=dict(counted), blocks=block_count, first_phase_issue=retained_issue,
                local_model_completed=verdict["passed"], can_close_position=False, model=True)


def candidate_identity(directory):
    expected = {}
    for row in (directory / "binaries.sha256").read_text(encoding="utf-8").splitlines():
        h, filename = row.split()
        name = PurePosixPath(filename).name
        need(name not in expected and re.fullmatch(r"[a-f0-9]{64}", h), "invalid binary manifest")
        expected[name] = h
    with tarfile.open(directory / "binaries.tar.gz") as tar:
        seen = {}
        for member in tar:
            name = PurePosixPath(member.name).name
            need(member.isfile() and name not in seen and name in expected, "unexpected packaged binary")
            with tar.extractfile(member) as f:
                seen[name] = hashlib.file_digest(f, "sha256").hexdigest()
    need(seen == expected and len(seen) == 2 and "hydracache-server" in seen, "packaged SHA-256 differs")
    executable, = [v for k, v in seen.items() if k.startswith("hc2_daemon_process-")]
    return dict(daemon_sha256=seen["hydracache-server"], harness_sha256=executable)


def check_model_trial(trial, frozen, output_pin, candidate=None):
    positions = series_inputs(frozen / "export")
    journal = trial / "registry.json"
    need(sha(journal) == output_pin, "foreign registry manifest")
    reg = read(journal)
    need(reg["schema"] == "od7-176d-local-v1" and reg["observations_simulated"] is reg["diagnostic_only"] is True
         and reg["execution_authorized"] is reg["issued"] is reg["qualification"] is False
         and reg["matrix_sha256"] == MATRIX_SHA and reg["export_sha256"] == FROZEN_MANIFEST
         and reg["source_sha256"] == SOURCE_SHA, "trial registry scope differs")
    if candidate is not None:
        need(candidate_identity(candidate) == reg["build"] and sha(candidate / "od7-order176d.json") == reg["overlay_sha256"],
             "trial build or test overlay differs from registered bytes")
    expected = [("matrix", pos, pos) for pos in positions] + [
        ("controls", case, fault[0]) for case, fault in FAULTS.items()]
    entries = reg["entries"]
    need(len(entries) == len(expected), "registration missing or duplicate")
    reports = []
    for index, (entry, (group, case, pos)) in enumerate(zip(entries, expected, strict=True), 1):
        need((entry["group"], entry["case"], entry["position"], entry["ordinal"], entry["state"], entry["issued"])
             == (group, case, pos, index, "prepared_local", False), "position order, replay or issue state differs")
        spec = positions[pos]
        scope = spec["doc"]["binding"]["position"]
        need((entry["stage"], entry["order"], entry["traversal"], entry["plans"]) ==
             (scope["phase"], scope["block_order"], scope["traversal"], spec["doc"]["plans"]),
             "registry pinned plans or traversal differ")
        directory = trial / "registration" / case
        cfg, ref_file = directory / "config.json", directory / "reference.json"
        stamp = sha(ref_file)
        need(stamp == entry["reference_sha256"] and sha(cfg) == entry["config_sha256"],
             "position or reference bytes substituted")
        ref = read(ref_file)
        reference_binding(ref, spec, reg["build"])
        c = read(cfg)
        stage = "policy_comparison" if scope["phase"] == "comparison" else scope["phase"]
        target = PurePosixPath(reg["base"]) / group / case
        need(c["stage"] == stage and c["order"] == scope["block_order"]
             and c["operations_per_block"] == scope["measured"] and c["warmup_operations"] == scope["warmup"]
             and c["arm_a"] == c["arm_b"] == {"generator": "linux", "marked": False}
             and c["quickack_variant"] == "E" and c["observation_sensors"] == "off"
             and c["network"]["kind"] == "private_netns" and c["network"]["host_namespace_inode"] != c["network"]["namespace_inode"]
             and c["control"]["pacer_cpu"] == 4 and c["evidence_dir"] == (target / "evidence").as_posix()
             and PurePosixPath(c["private_root"]).parent == target,
             "native entry configuration differs")
        need((directory / "test.exit").read_text().strip() == "0", "registration failed")
        output = trial / group / case
        need((output / "test.exit").read_text().strip() == "0", "model harness assertion failed")
        results = model_cycle(output / "evidence", spec, ref, stamp, case, sha(cfg))
        reports.append(results)
        print(group, case, results["format"], results["blocks"], results["local_model_completed"], flush=True)
    ledger = read(trial / "ledger.json")
    rows = reports[:len(positions)]
    need(ledger["registry_sha256"] == output_pin and ledger["state"] == "complete_local"
         and ledger["issued"] is ledger["qualification"] is ledger["execution_authorized"] is False
         and len(ledger["transitions"]) == 14, "local ledger is incomplete or promoted")
    for idx, (step, row) in enumerate(zip(ledger["transitions"], rows, strict=True), 1):
        need(step["issued"] is False and step["passed"] is True
             and type(step["index"]) is int and step == dict(case=row["case"], index=idx, issued=False, passed=True,
                          state="complete_local" if idx == len(rows) else "open",
                          manifest_sha256=row["native_manifest_sha256"]), "advance after failure, reorder or replay")
    control_rows = reports[len(rows):]
    need(len(ledger["controls"]) == len(control_rows) == len(FAULTS), "incomplete control ledger")
    for note, row in zip(ledger["controls"], control_rows, strict=True):
        need(note["passed"] is note["issued"] is False and note == dict(case=row["case"],
             manifest_sha256=row["native_manifest_sha256"], passed=False, issued=False), "control ledger status, order or identity differs")
    return dict(result="PASS", matrix=len(rows), controls=len(reports) - len(rows),
                native_registered_model=reports, can_close_position=False, qualification=False)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    modes = cli.add_subparsers(dest="mode", required=True)
    local = modes.add_parser("loopback")
    local.add_argument("previous", type=Path)
    local.add_argument("output", type=Path)
    model = modes.add_parser("model")
    model.add_argument("trial", type=Path)
    model.add_argument("preceding_build", type=Path)
    model.add_argument("registry_sha256")
    model.add_argument("output", type=Path)
    model.add_argument("--candidate-build", type=Path, required=True)
    args = cli.parse_args()
    result = (loopback(args.previous) if args.mode == "loopback" else
              check_model_trial(args.trial, args.preceding_build, args.registry_sha256, args.candidate_build))
    write(args.output, result)
