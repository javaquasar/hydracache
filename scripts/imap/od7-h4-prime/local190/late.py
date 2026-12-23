"""Reconstruct the archived R9 deadline misses and concurrent IMap work."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "local189"))
from read_grid import EDGES, read_grid

STEP = 15_000_000
NEAR = 250_000_000
ATTEMPTS = {"02": "write-on", "03": "write-on", "04": "read-128-util_80-on",
            "05": "read-4096-util_80-on"}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def read(path):
    return json.loads(path.read_bytes())


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify(root, manifest):
    expected = {}
    for line in manifest.read_text(encoding="ascii").splitlines():
        match = re.fullmatch(r"([a-f0-9]{64})  \./(.+)", line)
        require(match is not None, "malformed manifest")
        digest, name = match.groups()
        require(name not in expected and all(p not in ("", ".", "..") for p in name.split("/"))
                and "\\" not in name and ":" not in name, "unsafe or duplicate entry")
        expected[name] = digest
    paths = {p.relative_to(root).as_posix(): p for p in root.rglob("*") if p.is_file()}
    require(bool(expected) and paths.keys() == expected.keys(), "file set changed")
    for name, path in paths.items():
        require(sha(path) == expected[name], f"content mismatch: {name}")
    return len(expected)


def classify(edge, focal):
    source, target = edge
    origin, destination = focal
    if edge == focal:
        return "same"
    if edge == focal[::-1]:
        return "reverse"
    if target == destination:
        return "other_incoming_target"
    if source == destination:
        return "other_outgoing_target"
    if source == origin:
        return "other_outgoing_source"
    return "other_incoming_source"


def queue_at(attempts, t):
    slots = [{"active": 0, "pre_sdk": 0, "sdk_waiting": 0, "post_reply": 0,
              "eldest_admitted_ns": 0, "eldest_sdk_ns": 0} for _ in range(3)]
    for row in attempts:
        if not row["permit_ns"] <= t < row["done_ns"]:
            continue
        slot = slots[row["owner_slot"]]
        slot["active"] += 1
        slot["eldest_admitted_ns"] = max(slot["eldest_admitted_ns"], t-row["permit_ns"])
        sent, reply = row["primary"]["start_ns"], row["primary"]["reply_ns"]
        if t < sent:
            slot["pre_sdk"] += 1
        elif t < reply:
            slot["sdk_waiting"] += 1
            slot["eldest_sdk_ns"] = max(slot["eldest_sdk_ns"], t-sent)
        else:
            slot["post_reply"] += 1
    return slots


def probe_rows(root, sequence):
    all_rows = []
    for slot in range(3):
        receipt = read(root / f"results/{sequence}-{slot}.json")
        base = receipt["start_ns"]
        width = receipt["bridge_after_ns"] - receipt["bridge_before_ns"]
        for row in receipt["series"]["samples"]:
            require(row["issue"] is None, "unexpected failed exchange")
            planned, sent, received = (row[k] for k in ("planned_ns", "sent_ns", "received_ns"))
            all_rows.append(dict(id=row["id"], edge=[row["from"], row["to"]],
                                 planned_ns=base+planned, sent_ns=base+sent, received_ns=base+received,
                                 bridge_width_ns=width, lag_ns=sent-planned, rtt_ns=received-sent,
                                 remaining_ns=STEP-(received-planned),
                                 stop=receipt["series"]["stopped"]))
    return sorted(all_rows, key=lambda row: row["id"])


def phase(root, label):
    data = read(root / label / "phase.json")["measurement"]
    attempts = data["ledger"]["attempts"]
    require([a["id"] for a in attempts] == list(range(len(attempts))) and
            [r["id"] for r in data["dispatch"]["releases"]] == list(range(len(attempts))) and
            sorted(r["id"] for r in data["dispatch"]["reaps"]) == list(range(len(attempts))),
            "IMap IDs/time dispatch changed")
    for a in attempts:
        sent, reply = a["primary"]["start_ns"], a["primary"]["reply_ns"]
        require(a["issue"] is None and a["primary"]["issue"] is None and
                0 <= a["owner_slot"] <= 2 and a["endpoint_slot"] == a["owner_slot"] and
                a["scheduled_ns"] <= a["released_ns"] <= a["permit_ns"] <= sent <= reply <= a["done_ns"],
                "IMap route or terminal chronology changed")
    return data["clock"]["start_mono_ns"], attempts


def summarize(rows, pivot, origin, attempts, off_attempts):
    sent, received = pivot["sent_ns"], pivot["received_ns"]
    due = pivot["planned_ns"] + STEP
    near = [r for r in rows if due-NEAR <= r["planned_ns"] <= due]
    cohorts = {}
    for r in near:
        group = classify(r["edge"], pivot["edge"])
        cohorts.setdefault(group, []).append(r)
    estimates = {}
    for group, values in sorted(cohorts.items()):
        r = max(values, key=lambda row: row["rtt_ns"])
        estimates[group] = dict(n=len(values), max_rtt_id=r["id"], max_rtt_ns=r["rtt_ns"],
                                max_issue_lag_ns=max(x["lag_ns"] for x in values),
                                min_remaining_ns=min(x["remaining_ns"] for x in values))
    overlaps = [dict(id=r["id"], edge=r["edge"], rtt_ns=r["rtt_ns"], lag_ns=r["lag_ns"],
                     relation=classify(r["edge"], pivot["edge"]),
                     sent_relative_to_deadline_ns=r["sent_ns"]-due,
                     reply_relative_to_deadline_ns=r["received_ns"]-due)
                for r in rows if r["id"] != pivot["id"] and
                min(received, r["received_ns"]) - max(sent, r["sent_ns"]) >
                pivot["bridge_width_ns"] + r["bridge_width_ns"]]
    points = {"before_15ms": due-STEP, "sent": sent, "next_due": due, "reply": received}
    return dict(pivot, next_due_ns=due, deadline_from_imap_start_ns=due-origin,
                late_even_without_issue_lag=pivot["rtt_ns"] > STEP,
                r9_250ms=estimates, r9_overlaps=overlaps,
                imap_by_slot={k:queue_at(attempts, t-origin) for k,t in points.items()},
                imap_off_by_slot=({k:queue_at(off_attempts, t-origin) for k,t in points.items()}
                                  if off_attempts is not None else None))


def analyze(section):
    output = {}
    for n, label in ATTEMPTS.items():
        root = section / "unpacked" / n
        manifest = section / f"attempt-{n}.sha256"
        count = verify(root, manifest)
        check = read_grid(root, partial=True)
        interrupted = check["interruption"]
        require(interrupted["stage"] == "measurement" and interrupted["label"] == label,
                "unexpected interrupted measurement")
        rows = probe_rows(root, interrupted["sequence"])
        busy = [r for r in rows if r["remaining_ns"] < 0]
        origin, attempts = phase(root, label)
        off = phase(root, label.removesuffix("-on")+"-off")[1] if label.startswith("read-") else None
        each = [summarize(rows, r, origin, attempts, off) for r in busy]
        worst_other = {}
        for edge in EDGES:
            group = [r for r in rows if r["edge"] == list(edge) and r["remaining_ns"] >= 0]
            r = min(group, key=lambda x:x["remaining_ns"])
            worst_other[f"{edge[0]}->{edge[1]}"] = r
        full = {}
        for k, v in check["windows"].items():
            full[k] = dict(p99_ns=v["p99_ns"], directions_p99_ns=v["by_direction_ns"])
        output[n] = dict(label=label, manifest_sha256=sha(manifest), verified_files=count,
                         stop_by_slot=interrupted["slot_stops"], n_rtt=len(rows),
                         n_imap=len(attempts), complete_windows=full,
                         comparable_nonmiss_nearest_to_due=worst_other, events=each)
    require(sum(len(r["events"]) for r in output.values()) == 6, "number of late exchanges changed")
    return dict(section="189", directional_step_ns=STEP, comparison_window_ns=NEAR,
                cohorts_window="planned deadlines in [next deadline minus 250 ms, next deadline]",
                limits=["RTT is sender-observed and includes response delivery and sender wake.",
                        "Sender clock bridge does not supply receiver timestamps.",
                        "IMap counters show concurrent operations and do not assign causality.",
                        "OFF counters use the same elapsed phase time. 04 OFF failed accounting.",
                        "Intervals are host monotonic; do not compare absolute timestamps across attempts."],
                attempts=output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("section", type=Path)
    args = parser.parse_args()
    print(json.dumps(analyze(args.section), indent=2, allow_nan=False))
