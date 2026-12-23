"""Read existing collector receipts. No service startup, SDK calls or disk probes."""
from __future__ import annotations

import gzip
import hashlib
from pathlib import Path, PurePosixPath
import sys

BASE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BASE / k) for k in ("local211", "local212", "local189")]
import d1_211 as d1
import evidence211 as gate
import uap211
from binding212 import KEYS, inventory
from i5_common import need, same_fields, uint, RESERVE

NO_PUBLICATION = dict(release_eligible=False, publishable=False, measurement_allowed=False)
ERRORS = (ValueError, KeyError, TypeError, IndexError, OSError, OverflowError, EOFError)


def checked_plan(campaign, build, pins):
    plan = d1.read_pin(campaign/"plan.json", pins["plan_sha256"])
    receipt = d1.pinned_build(build, pins["build_sha256"])
    d1.validate_plan(plan, receipt)
    need(plan["build_sha256"] == pins["build_sha256"] and plan["binaries"] == pins["binaries"],
         "foreign pairing build")
    need(all(d1.sha(d1.ROOT / path) == digest for path, digest in receipt["candidate_sources"].items()),
         "candidate no longer matches pinned source")
    return {k: plan[k] for k in ("cpu", "kernel", "machine_id_sha256", "boot_id_sha256",
                                "build_sha256", "binaries", "prepared_unix_ns")}


def paired(campaign, build, pins):
    """Import only completed v2. A prepared plan cannot produce a local rank."""
    end = d1.read_pin(campaign/"completed.json", pins["completed_sha256"])
    need(end.get("schema_version") == 2 and end.get("plan_sha256") == pins["plan_sha256"],
         "unrelated or unversioned D1 campaign")
    report = d1.inspect_campaign(campaign, build, pins["completed_sha256"])
    need(report["release_eligible"] is False and set(report["cells"]) == set(KEYS),
         "incomplete D1 campaign")
    cells = {}
    for key in KEYS:
        row = report["cells"][key]
        ref = row["reference"]
        need(row["local_p99_ns"] is None and ref["cell"] == key and len(ref["arms"]) == 27
             and row["rank"] == 148500 and row["candidate_samples"] == 150000, "D1 rank or role")
        cells[key] = dict(reference=ref, observed_p99_ns=row["observed_p99_ns"],
                          paired_method_pass=row["paired_method_pass"], local_p99_ns=None)
    return dict(cells=cells, source=report["source"], end_unix_ns=end["end_unix_ns"])


def image_digest(path):
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read_preflight(directory, binary, spec):
    from observations213 import inspect_standalone_preflight
    pin = spec["daemon_sha256"]
    need(image_digest(binary) == pin, "unverified daemon")
    before = inventory(directory)
    need(all(before.get(f"{mode}/prefix.json") == spec["prefix_sha256"][mode]
             for mode in gate.MODES), "unsealed preflight")
    actual = uap211.replay(directory, pin)
    groups = {}
    for group in actual["groups"]:
        mode = group["mode"]
        raw = d1.read_pin(directory/mode/"prefix.json", spec["prefix_sha256"][mode])
        members = []
        for slot, member in enumerate(raw["roster"]["members"]):
            tid = raw["s2"][f"grid-{slot}"]["tid"]
            members.append(dict(slot=slot, pid=member["pid"], process_start_ticks=member["start"],
                                grid_tid=tid, grid_cpu=raw["snapshots"][0]["grid_cpu"][slot]))
        seen = dict(**group, roster_id=raw["roster"]["id"], members=members,
                    prefix_sha256=spec["prefix_sha256"][mode],
                    issued_gets=raw["issued_gets"], exit_codes=raw["exit_codes"],
                    graceful_departure_proved=raw["graceful_departure_proved"],
                    snapshots_ns=[[s["start_ns"], s["end_ns"]] for s in raw["snapshots"]])
        if mode != "U":
            reg = raw["registration"]
            seen.update(not_before_unix_ms=reg["not_before_unix_ms"],
                        expires_unix_ms=reg["expires_unix_ms"])
            for index, row in enumerate(reg["members"]):
                members[index].update(generation=row["generation"],
                                      tls_leaf_sha256=bytes(row["leaf_sha256"]).hex())
        if mode == "P":
            trial = raw["preflight"]
            seen["probe"] = inspect_standalone_preflight(trial, group["registration"])
            seen["bridges_ns"] = [[r["bridge_before_ns"], r["bridge_after_ns"]]
                                  for r in trial["receipts"]]
        groups[mode] = seen
    need(inventory(directory) == before and image_digest(binary) == pin,
         "changed preflight during export")
    return dict(groups=groups, inputs=before, scope=actual["plan"]["scope"],
                cost_accepted=False, **NO_PUBLICATION)


def journal(root, process, expected):
    """Keep the original post-run measurement separate from a pre-issue journal."""
    receipt = d1.read_pin(root/"fsync.json", expected)
    same_fields(receipt, dict(probe_version=1, complete=True, release_eligible=False,
                              samples=10000, payload_bytes=4096, raw_file="samples.csv",
                              method="sequential_write_then_File::sync_data", probe_file_cleaned=True,
                              separate_probe_file=True), "journal source")
    for name, key in (("d1_fsync.rs", "source_sha256"), ("d1-fsync", "binary_sha256"),
                      ("samples.csv", "evidence_sha256")):
        need(d1.sha(root/name) == receipt[key], "changed journal evidence")
    need(d1.sha(BASE/"local189"/"d1_fsync.rs") == receipt["source_sha256"], "foreign sync source")
    mount = receipt["mount"]
    need(mount["fstype"] == "ext4" and mount["maj:min"] == receipt["device_id"]
         and uint(receipt["free_before_bytes"], "reserve") >= RESERVE + 40960000
         and uint(receipt["free_after_bytes"], "reserve") >= RESERVE, "journal device or reserve")
    values = []
    for i, line in enumerate((root/"samples.csv").read_text().splitlines()):
        ordinal, value = line.split(",")
        need(ordinal == str(i) and value.isdecimal() and int(value) > 0, "sync order or duration")
        values.append(int(value))
    values.sort()
    need(len(values) == 10000 and values[9899] == receipt["p99_ns"]
         and values[4999] == receipt["p50_ns"] and values[-1] == receipt["max_ns"]
         and receipt["p99_us"] == values[9899] / 1000, "journal rank")
    grid = gate.read(process/"grid.json")
    machine = [line.split()[0] for line in (process/"machine.txt").read_text().splitlines()]
    need(machine == [receipt["machine_id_sha256"], receipt["boot_id_sha256"]], "journal machine")
    location = PurePosixPath(receipt["dir"])
    need(location.is_absolute() and location.parts[-5:] == (
        "run-" + process.name, "private", "cluster", grid["members"][2]["node_id"], "imap-hc2"),
        "foreign journal directory")
    first, last = map(int, (process/"wall.txt").read_text().split())
    start, end = receipt["start_unix_ns"], receipt["end_unix_ns"]
    need(0 < first < last <= uint(start, "probe start") < uint(end, "probe end")
         and sum(values) <= end - start, "journal chronology")
    snapshots = [gate.read(process/f"native-{position}.json")["journals"]
                 for position in ("before", "after")]
    rows = snapshots[0]
    need(rows == snapshots[1] and len(rows) == 3 and len({j["inode"] for j in rows}) == 3 and
         all(j["mount"].split() == [receipt["device_id"], "ext4"]
             and j["member"] == grid["members"][i]["node_id"] for i, j in enumerate(rows)),
         "journal moved")
    return dict(position="post_run", count=len(values), rank=9900, journal_p99_ns=values[9899],
                payload_bytes=4096, machine_id_sha256=machine[0], boot_id_sha256=machine[1],
                sample_sha256=receipt["evidence_sha256"], device_id=receipt["device_id"],
                start_unix_ns=start, end_unix_ns=end, raw_sync_flags_observed=False,
                per_write_offsets_observed=False, **NO_PUBLICATION)
