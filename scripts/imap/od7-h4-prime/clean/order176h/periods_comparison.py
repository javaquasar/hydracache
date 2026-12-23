"""Reproduce the §176 period controls for one closed, eight-block comparison archive."""

import argparse
import hashlib
import json
from pathlib import Path
import sys
import tarfile

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from order176g import periods_aa as periods

SCOPE = "order176e-176h-comparison"
STAGE = "policy_comparison"
POSITIONS = {
    "comparison-1-original": ("original", 1, "ABBABAAB"),
    "comparison-1-cap4": ("cap4", 1, "ABBABAAB"),
    "comparison-2-cap4": ("cap4", 2, "BAABABBA"),
    "comparison-2-original": ("original", 2, "BAABABBA"),
}
MEASURED = 12288
PLAN_SHA = {"original": "b467ce72f2753fb36c44a7b61f0f7843d194b371af9afd532122e08fe86958ec",
            "cap4": "85fbbe0bded011fcd72d9f839f6abf874f3816fb3e12c0e383f11fad7b208a9c",
            "warmup": "467fae66e70b0e989944561a40d8e16924f3e1cd82e49319b58d92fcb5512494"}
need, read, sha = periods.need, periods.read, periods.sha


def verify_members(attempt, scope, keys):
    """Keep archived bytes authoritative and require the corresponding successful cleanup."""
    archive = attempt / "archive"
    transfer = read(archive / "verified-transfer.json")
    journal = attempt / "journal"
    cleanup = read(journal / "journal-disposal.json")
    need(transfer["area"] == "attempts" and transfer["scope"] == cleanup["scope"] == scope
         and transfer["key"] == cleanup["attempt_id"] == attempt.name and transfer["session"] == cleanup["session"]
         and cleanup["transfer_manifest_sha256"] == transfer["manifest_sha256"]
         and cleanup["journal_removed"] is True and (journal / "ssh.exit-code").read_text().strip() == "0",
         "cleanup does not close this transfer")
    path = archive / "evidence.tar.gz"
    need(sha(path) == transfer["archive_sha256"], "changed archive")
    raw_members = {}
    with tarfile.open(path, "r|gz") as stream:
        first = stream.next()
        need(first and first.isfile() and first.name == "export-receipt.json", "missing export seal")
        raw = stream.extractfile(first).read()
        need(hashlib.sha256(raw).hexdigest() == transfer["manifest_sha256"], "changed export seal")
        seal = json.loads(raw)
        need(all(seal[key] == transfer[key] for key in ("scope", "session", "area", "key"))
             and len(seal["files"]) == transfer["files_checked"], "export seal differs")
        seen = {"export-receipt.json"}
        for member in iter(stream.next, None):
            key = member.name
            need(key not in seen and member.isfile() and key in seal["files"]
                 and member.size == seal["files"][key]["bytes"], "unexpected archive member")
            seen.add(key)
            if key in keys:
                body = stream.extractfile(member).read()
                need(hashlib.sha256(body).hexdigest() == seal["files"][key]["sha256"], "changed data member")
                raw_members[key] = body
        need(seen == set(seal["files"]) | {"export-receipt.json"} and set(raw_members) == keys,
             "incomplete export inventory")
    return raw_members, transfer, cleanup


def read_position(attempt, *, scope=SCOPE, stage=STAGE, definitions=POSITIONS):
    name = attempt.name
    need(name in definitions and attempt.parent.name == "attempts" and attempt.parent.parent.name == scope,
         "expected a registered comparison attempt")
    variant, traversal, arms = definitions[name]
    blocks = [f"evidence/block-{index:03}.json" for index in range(8)]
    keys = set(blocks) | {"attempt-receipt.json", "config.json", "evidence/run.json", "evidence/order176b.json",
                          "evidence/plan.json", "evidence/warmup-plan.json", "stand-s2/gate/roster.json"}
    raw, transfer, cleanup = verify_members(attempt, scope, keys)
    parsed = {key: json.loads(value) for key, value in raw.items()}
    job = parsed["attempt-receipt.json"]
    run = parsed["evidence/run.json"]
    cfg = parsed["config.json"]
    order = parsed["evidence/order176b.json"]
    members = parsed["stand-s2/gate/roster.json"]
    need(raw["attempt-receipt.json"] == (attempt / "attempt-receipt.json").read_bytes()
         and job["status"] == "completed" and job["stop_reason"] is None and job["exit_code"] == 0
         and job["scope"] == scope == job["attempt"]["scope"] and name == job["attempt"]["attempt_id"]
         and job["host_qdisc_unchanged"] is True and run["map_sha256"] == job["attempt"]["map_sha256"] == periods.MAP,
         "attempt did not complete as registered")
    need(all(doc["order"] == arms and doc["stage"] == stage and doc["kind"] == "owner_get"
             and doc["quickack_variant"] == "E" and doc["warmup_operations"] == 1024
             and doc["operations_per_block"] == MEASURED
             and doc["arm_a"] == doc["arm_b"] == {"generator": "linux", "marked": False}
             for doc in (run, cfg, job["attempt"]))
         and cfg["observation_sensors"] == run["observation_sensors"] == job["attempt"]["sensors"] == "off",
         "not an E/Linux comparison")
    binding = order["binding"]
    measurement, warmup = parsed["evidence/plan.json"], parsed["evidence/warmup-plan.json"]
    need(order["diagnostic_only"] is True and order["qualification"] is False
         and run["order176b"] == binding
         and binding["position"] == dict(position=name, variant=variant, traversal=traversal, block_order=arms,
                                        phase="comparison" if stage == STAGE else stage,
                                        warmup=1024, measured=MEASURED), "different order binding")
    for role, key, expected in (("measurement", "evidence/plan.json", PLAN_SHA[variant]),
                                ("warmup", "evidence/warmup-plan.json", PLAN_SHA["warmup"])):
        need(hashlib.sha256(raw[key]).hexdigest() == order["plans"][role+"_sha256"] == expected, "different plan bytes")
    parsed_blocks = [parsed[key] for key in blocks]
    need(all(block["order176b"] == binding and block["plan_sha256"] == PLAN_SHA[variant]
             and block["warmup_plan_sha256"] == PLAN_SHA["warmup"] for block in parsed_blocks),
         "block plan differs from the frozen source")
    return dict(blocks=parsed_blocks, arms=arms, variant=variant, traversal=traversal, transfer=transfer,
                cleanup=cleanup, job=job, members=members, order=order, measurement=measurement, warmup=warmup)


def fit_forward(frame):
    train = (frame["block"] < 2) & (frame["same"] == 0) & (frame["sdk"] >= periods.FIXED)
    return periods.fit(frame["start"][train], 750*periods.MS)


def run(attempt, output):
    position = read_position(attempt)
    frame, warm, bridge = periods.observations(position["blocks"], position["arms"])
    ranks, centers, windows = periods.compare_windows(frame, warm, bridge)
    lag_rows = []
    for block, arm in enumerate(position["arms"]):
        use = (frame["block"] == block) & (frame["same"] == 0)
        for row in periods.lag_counts(frame["planned"][use], frame["sdk"][use] >= periods.FIXED):
            lag_rows.append(dict(block=block, arm=arm, **row))
    main = [dict(row) for row in windows
            if (row["method"], row["period_ms"], row["shift_ms"], row["radius_ms"]) == ("forward", 750, 0, 2)
            and row["arm"] == row["role"] == "all"
            and row["state"] in ("all", "no_same", "first_no_same", "sdk_series_first_no_same")]
    for row in main:
        row["outside"] = row["n"] - row["inside"]
        row["coverage"] = row["inside"] / row["n"] if row["n"] else None
        row["fixed_inside_rate"] = row["fixed_inside"] / row["inside"] if row["inside"] else None
        row["fixed_outside_rate"] = row["fixed_outside"] / row["outside"] if row["outside"] else None
    forward = fit_forward(frame)
    need(next(row["centers_ns"] for row in centers if row["method"] == "forward" and row["period_ms"] == 750)
         == " ".join(map(str, forward)), "different forward fit")
    transfer = position["transfer"]
    doc = dict(position=attempt.name, stage=STAGE, arm_order=position["arms"], traversal=position["traversal"],
               variant=position["variant"], measured_gets=len(frame["block"]), archive_sha256=transfer["archive_sha256"],
               manifest_sha256=transfer["manifest_sha256"], sdk_threshold_ns=periods.FIXED, arm_p99_ns=ranks,
               bridge_width_ns=bridge, forward_centers_ns=forward, main_forward_windows=main,
               start_tied_rows=int(np.count_nonzero(frame["ties"])), sdk_streak_equal_time_order="scheduled_id",
               lag_pairs_held_blocks=[
                   dict(lag_ms=lag,
                        pairs=sum(x["pairs"] for x in lag_rows if x["lag_ms"] == lag and x["block"] >= 2),
                        both_slow=sum(x["both_slow"] for x in lag_rows if x["lag_ms"] == lag and x["block"] >= 2))
                   for lag in periods.LAGS],
               treatment="descriptive timing analysis")
    output.mkdir()
    periods.save_csv(output, "centers.csv", centers)
    periods.save_csv(output, "windows.csv", windows)
    periods.save_csv(output, "lag-blocks.csv", lag_rows)
    with (output / "summary.json").open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(doc, stream, indent=2, sort_keys=True, allow_nan=False)
        stream.write("\n")
    print(attempt.name, doc["measured_gets"], "GETs,", len(centers), "fits,", len(windows), "window strata")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("attempt", type=Path)
    cli.add_argument("output", type=Path)
    run(**vars(cli.parse_args()))
