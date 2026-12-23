"""Recalculate §175c mirrored ranks and C1 tails from the archived GET IDs."""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
import tarfile


ARMS = ("A", "B")
POPS = ("all", "follower_slot_0", "follower_slot_1")
CLOCKS = ("reply_from_schedule", "reply_from_sdk")
BLOCK = re.compile(r"evidence/block-(\d{3})\.json")


def need(condition, reason):
    if not condition:
        raise ValueError(reason)


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def nearest(samples, numerator, denominator):
    need(len(samples) > 0, "empty rank population")
    return sorted(samples)[(len(samples) * numerator + denominator - 1) // denominator - 1]


def differences(base, candidate, aa=False):
    result = {}
    for pop in POPS:
        for clock in CLOCKS:
            a, b = base[pop][clock], candidate[pop][clock]
            row = dict(baseline_ns=a, candidate_ns=b, delta_ns=b - a)
            if aa:
                row["within_5_percent"] = 20 * abs(b - a) <= a
            result[f"{pop}/{clock}"] = row
    return result


def extract_block(block, work, i, policy_mode):
    need(block["index"] == i and block["generator"] == policy_mode and block["marked"] is False
         and block["passed"] is True and block["issue"] is None, "invalid completed block")
    measurement = block["measurement"]
    phase = measurement["phase"]
    attempts = phase["attempts"]
    count = len(work)
    need(measurement["passed"] is True and measurement["stop_reason"] is None
         and phase["first_failure_id"] is None and len(attempts) == phase["planned"] == count,
         "incomplete measurement window")
    ids = set(range(count))
    for kind in ("releases", "reaps"):
        journal = measurement[kind]
        need(len(journal) == count and {row["id"] for row in journal} == ids,
             f"incomplete or duplicated {kind} IDs")
    out = []
    for expected_id, (got, planned) in enumerate(zip(attempts, work, strict=True)):
        rpc = got["primary"]
        schedule, sdk, reply = got["scheduled_ns"], rpc["start_ns"], rpc["reply_ns"]
        need(got["id"] == planned["id"] == expected_id
             and got["owner_slot"] == planned["owner"] == got["endpoint_slot"] == planned["endpoint"]
             and got["owner_slot"] in (0, 1, 2) and planned["operation"] == "get"
             and got["issue"] is None and got["restore"] is None and rpc["issue"] is None
             and all(type(t) is int for t in (schedule, sdk, reply, got["done_ns"]))
             and 0 <= schedule <= sdk < reply <= got["done_ns"] <= phase["elapsed_ns"],
             f"invalid measured GET ID {expected_id} in block {i}")
        out.append((got["owner_slot"], reply - schedule, reply - sdk))
    return out


def ranks_from_tar(folder, spec):
    transfer = read(folder / "archive/verified-transfer.json")
    path = folder / "archive/evidence.tar.gz"
    pin = sha(path)
    need(pin == transfer["archive_sha256"] and transfer["key"] == folder.name
         and transfer["scope"] == spec["scope"], "archive transfer differs")
    with tarfile.open(path, "r:gz") as archive:
        names = archive.getnames()
        need(len(names) == len(set(names)), "duplicate archive member")

        def raw(name):
            member = archive.getmember(name)
            need(member.isfile(), "nonregular rank evidence")
            return archive.extractfile(member).read()

        export_raw = raw("export-receipt.json")
        export = json.loads(export_raw)
        need(digest(export_raw) == transfer["manifest_sha256"] and export["key"] == folder.name
             and export["scope"] == spec["scope"] and export["area"] == transfer["area"] == "attempts"
             and export["session"] == transfer["session"], "wrong export receipt")

        def exported(name):
            data = raw(name)
            need(export["files"][name] == dict(bytes=len(data), sha256=digest(data)),
                 "rank member disagrees with export receipt")
            return data

        native = json.loads(exported("evidence/manifest.json"))["files"]

        def evidence(name):
            data = exported("evidence/" + name)
            need(digest(data) == native[name], "rank member disagrees with native manifest")
            return json.loads(data)

        receipt = json.loads(exported("attempt-receipt.json"))
        verdict = evidence("verdict.json")
        order = spec["order"]
        mode = spec["arm_a"]["generator"]
        count = spec["operations_per_block"]
        need(receipt["attempt"] == spec and receipt["exit_code"] == 0 and receipt["status"] == "completed"
             and receipt["stop_reason"] is None and verdict["passed"] is True
             and verdict["planned_blocks"] == verdict["attempted_blocks"] == len(order)
             and spec["arm_a"] == spec["arm_b"] == dict(generator=mode, marked=False)
             and mode in ("c1", "linux") and spec["sensors"] == "off"
             and count == (16384 if mode == "c1" else 12288)
             and order in ("ABBABAAB", "BAABABBA"), "wrong launch or measurement scope")
        plan = evidence("plan.json")
        need(plan["family"] == "read" and plan["route"] == "owner" and plan["payload_bytes"] == 128
             and plan["seed"] == 75007 and len(plan["slots"]) == count, "wrong primary GET plan")
        expected = [f"block-{i:03}.json" for i in range(len(order))]
        need({name for name in names if BLOCK.fullmatch(name)} == {"evidence/" + n for n in expected},
             "unexpected primary measurement files")
        samples = {arm: [] for arm in ARMS}
        for i, name in enumerate(expected):
            block = evidence(name)
            arm = order[i]
            need(block["arm"] == arm, "block is assigned to the wrong inner arm")
            samples[arm].extend(extract_block(block, plan["slots"], i, mode))

    ranks, counts, rare = {}, {}, {}
    for arm, rows in samples.items():
        need(len(rows) == order.count(arm) * count, "wrong mirrored-arm denominator")
        ranks[arm], counts[arm] = {}, {}
        for owner, pop in zip((None, 0, 1), POPS, strict=True):
            population = [row for row in rows if owner is None or row[0] == owner]
            counts[arm][pop] = len(population)
            ranks[arm][pop] = {clock: nearest([row[i] for row in population], 99, 100)
                               for i, clock in enumerate(CLOCKS, 1)}
        if mode == "c1":
            sdk = [row[2] for row in rows]
            rare[arm] = dict(sdk_n=len(sdk), sdk_p9999_ns=nearest(sdk, 9999, 10000),
                             sdk_ge_25_ms=sum(v >= 25_000_000 for v in sdk),
                             sdk_ge_40_ms=sum(v >= 40_000_000 for v in sdk))
    need(counts["A"] == counts["B"], "asymmetric rank populations")
    return dict(archive_sha256=pin, p99=ranks, denominators=counts, c1_pauses=rare or None)


def check_receipt(folder, result):
    metric_receipt = read(folder / "crosscheck.json")
    primary = metric_receipt["primary"]
    independent = metric_receipt["independent"]
    need(primary["archive_sha256"] == independent["archive_sha256"] == result["archive_sha256"]
         and primary["ranks"] == independent["ranks"] == result["p99"]
         and primary["rare"] == independent["rare"] == result["c1_pauses"]
         and independent["rank_denominators"] == result["denominators"],
         "archived report differs from independently calculated ranks or pause counts")


def compare_policies(results):
    effects = []
    for (mode, replicate), rows in sorted(results.items()):
        if set(rows) != {"B", "E"}:
            continue
        b, e = rows["B"], rows["E"]
        need(b["order"] == e["order"] and b["denominators"] == e["denominators"],
             "policy pair has mismatched schedules or denominators")
        delta = {arm: differences(b["p99"][arm], e["p99"][arm]) for arm in ARMS}
        pauses = None
        if mode == "c1":
            pauses = {arm: {k: e["c1_pauses"][arm][k] - v for k, v in b["c1_pauses"][arm].items()}
                      for arm in ARMS}
        effects.append(dict(mode=mode, replicate=replicate, attempts={"B": b["attempt"], "E": e["attempt"]},
                            process_order=[r["policy"] for r in sorted(rows.values(), key=lambda r: r["slot"])],
                            p99_e_minus_b=delta, c1_pause_e_minus_b=pauses))
    return effects


def replay(root, phase, selected, compare_receipts):
    full = read(root / "full-plan.json")
    slots = [slot for slot in full["slots"] if phase != "aa" or slot["phase"] == "aa"]
    names = {slot["attempt_id"] for slot in slots}
    need(selected <= names, "requested attempt absent from full plan")
    results, statuses, pairs = [], Counter(), {}
    eligible = Counter()
    misses = set()
    stopped = False
    for slot in slots:
        key, kind = slot["attempt_id"], slot["phase"]
        if selected and key not in selected:
            continue
        row = dict(attempt=key, slot=slot["slot"], mode=slot["mode"], phase=kind, policy=slot["policy"],
                   replicate=slot["replicate"], order=slot["order"])
        cell = (row["mode"], row["policy"])
        ledger = root / "issued" / key
        if stopped:
            withheld = "prior_technical_stop"
        elif kind == "aa":
            withheld = "prior_aa_miss" if cell in misses else None
        else:
            withheld = "aa_not_admitted" if any((row["mode"], p) in misses for p in ("B", "E")) else None
            if withheld is None and not selected and any(eligible[row["mode"], p] != 4 for p in ("B", "E")):
                need(not ledger.exists(), f"comparison issued before A/A admission: {key}")
                row["status"] = "awaiting_aa"
        if withheld:
            need(not ledger.exists(), f"withheld slot was issued: {key}")
            row.update(status="withheld", reason=withheld)
        elif (ledger / "failure.json").is_file():
            row["status"] = "technical_stop"
            stopped = True
        elif not (ledger / "closed.json").is_file():
            row.setdefault("status", "issued_unclosed" if ledger.exists() else "unissued")
        else:
            suffix = "aa" if kind == "aa" else "be"
            phase_root = root / f"{full['scope']}-{suffix}"
            folder = phase_root / "attempts" / key
            registration = read(phase_root / "registration.json")
            spec, = [rec for rec in registration["attempts"] if rec["attempt_id"] == key]
            need(spec == read(ledger / "started.json")["spec"]
                 and spec["slot"] == slot["slot"] and spec["order"] == slot["order"]
                 and spec["quickack_variant"] == slot["policy"] and spec["operations_per_block"] == slot["ops"]
                 and spec["build_receipt_sha256"] == full["build_sha256"],
                 "closed measurement differs from registration")
            close = read(ledger / "closed.json")
            need(close["s2"] == sha(folder / "s2.json") and close["seal"] == sha(folder / "repeat-seal.json"),
                 "closed measurement seal differs")
            metrics = ranks_from_tar(folder, spec)
            if compare_receipts:
                check_receipt(folder, metrics)
            row.update(metrics)
            if kind == "aa":
                checks = differences(row["p99"]["A"], row["p99"]["B"], aa=True)
                passed = all(point["within_5_percent"] for point in checks.values())
                row.update(status="passed" if passed else "aa_miss", aa_checks=checks)
                if passed:
                    eligible[cell] += 1
                else:
                    misses.add(cell)
            else:
                row["status"] = "measured"
                pairs.setdefault((row["mode"], row["replicate"]), {})[row["policy"]] = row
        results.append(row)
        statuses[row["status"]] += 1
    return dict(counts=statuses, rows=results, effects=compare_policies(pairs),
                compared_archived_receipts=compare_receipts, qualification=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path)
    parser.add_argument("--phase", choices=("aa", "all"), default="all")
    parser.add_argument("--attempt", action="append", default=[], help="select a named control, repeatable")
    parser.add_argument("--compare-receipts", action="store_true", help="compare only after raw recalculation")
    parser.add_argument("--allow-incomplete", action="store_true")
    args = parser.parse_args()
    try:
        result = replay(args.work, args.phase, set(args.attempt), args.compare_receipts)
    except (OSError, EOFError, ValueError, KeyError, TypeError, tarfile.TarError) as error:
        print(json.dumps({"result": "FAIL", "reason": str(error)}))
        return 2
    counts = result["counts"]
    if counts["technical_stop"]:
        result["result"] = "TECHNICAL_STOP"
    elif any(counts[key] for key in ("unissued", "issued_unclosed", "awaiting_aa")):
        result["result"] = "INCOMPLETE"
    else:
        result["result"] = "REPLAYED"
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["result"] == "REPLAYED" or (
        result["result"] == "INCOMPLETE" and args.allow_incomplete) else 2


if __name__ == "__main__":
    raise SystemExit(main())
