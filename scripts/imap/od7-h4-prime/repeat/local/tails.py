"""Descriptive decomposition of the slowest scheduled GETs. No new eligibility test."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
import tarfile


def check(ok, text):
    if not ok:
        raise ValueError(text)


def read(path):
    return json.loads(path.read_bytes())


def observation(block, op, mark):
    start, reply = op["primary"]["start_ns"], op["primary"]["reply_ns"]
    due = op["scheduled_ns"]
    check(op["issue"] is None and op["primary"]["issue"] is None and
          due <= op["released_ns"] <= start <= reply, "inconsistent GET")
    r = dict(block=block, id=op["id"], slot=op["owner_slot"], scheduled_ns=reply-due,
             before_sdk_ns=start-due, sdk_ns=reply-start, release_lag_ns=op["released_ns"]-due)
    if mark is not None:
        poll, decode = mark["grpc_request_stream_poll_ns"], mark["grpc_decoded_response_ns"]
        check(start <= poll <= decode <= reply, "inconsistent poll or decode")
        r.update(start_to_poll_ns=poll-start, poll_to_decode_ns=decode-poll, decode_to_reply_ns=reply-decode)
    return r


def bind_durations(successes, marks, server_rows):
    """Use only same-member durations. Process-local mono origins are unrelated."""
    events = {}
    for raw in server_rows:
        event = raw["event"]
        if event not in {"hc2_dispatch", "hc2_read_quorum", "hc2_reply_grpc_poll"}:
            continue
        key = (raw["slot"], *map(int,raw["fields"][:2]))
        e = events.setdefault(key,{})
        check(event not in e, "duplicate server stamp")
        e[event] = raw["server_mono_ns"]
    for row in successes:
        mark = marks[row["id"]]
        key = row["slot"], mark["generation"], mark["correlation"]
        e = events.pop(key)
        start = e["hc2_dispatch"]
        quorum = e["hc2_read_quorum"]
        poll = e["hc2_reply_grpc_poll"]
        check(start <= quorum <= poll, "member order")
        row.update(dispatch_to_server_poll_ns=poll-start, dispatch_to_quorum_ns=quorum-start,
                   quorum_to_server_poll_ns=poll-quorum)
    check(not events, "unbound response time")


def group(items, tail=False):
    check(len(items) > 0, "empty group")
    result = dict(count=len(items), by_slot=dict(Counter(str(row["slot"]) for row in items)),
                  by_block=dict(Counter(str(row["block"]) for row in items)))
    for field in ("before_sdk_ns", "sdk_ns", "start_to_poll_ns", "poll_to_decode_ns", "decode_to_reply_ns",
                  "dispatch_to_server_poll_ns", "dispatch_to_quorum_ns", "quorum_to_server_poll_ns"):
        have = [row for row in items if field in row]
        if have:
            result[field] = dict(observed=len(have), over_half=sum(2*r[field] > r["scheduled_ns"] for r in have))
    result["max_release_lag_ns"] = max(row["release_lag_ns"] for row in items)
    if tail:
        result["id_order"] = [[r["block"],r["id"]] for r in items]
    return result


def inspect(work, row):
    tag = row["tag"]
    path = work / "runs" / (tag+".tar.gz")
    with path.open("rb") as file:
        check(hashlib.file_digest(file,"sha256").hexdigest() == row["archive_sha256"], "raw digest")
    pools = {"A":[], "B":[]}
    result = dict(tag=tag, status=row["status"], source_sha256=row["archive_sha256"])
    with tarfile.open(path, "r|gz") as archive:
        for record in archive:
            if not re.fullmatch(r"evidence/block-\d{3}\.json",record.name):
                continue
            block = json.load(archive.extractfile(record))
            measure = block.get("measurement")
            if not isinstance(measure, dict) or not measure.get("phase"):
                continue
            phase = measure["phase"]
            marks = {r["id"]:r for r in (measure.get("transport") or {}).get("rows", [])}
            successes = [observation(block["index"], op, marks.get(op["id"])) for op in phase["attempts"]
                         if op["issue"] is None and op["primary"]["issue"] is None]
            if block["passed"]:
                if row["mask"] == "both" and block["arm"] == "B" and "six_p99" in row:
                    bind_durations(successes, marks, block["server_marks"]["rows"])
                pools[block["arm"]].extend(successes)
            elif successes:
                result["stopped_measurement"] = dict(index=block["index"], arm=block["arm"],
                    successful=group(successes), peak_active=phase["peak_active"], first_failure_id=phase["first_failure_id"],
                    slowest=max(successes,key=lambda r:r["scheduled_ns"]),
                    active_at_window_end=measure["active_at_window_end"])
    if "six_p99" in row:
        for arm, values in pools.items():
            check(len(values)==49152 and len({(r["block"],r["id"]) for r in values})==49152, "GETs")
            values.sort(key=lambda r:(r["scheduled_ns"],r["block"],r["id"]))
            rank = (99*len(values)+99)//100
            threshold = values[rank-1]["scheduled_ns"]
            check(threshold == row["six_p99"]["all"]["reply_from_schedule"][arm.lower()+"_p99_ns"],
                  "rank does not reproduce")
            result[arm] = dict(rank=rank, threshold_ns=threshold, tie_above=values[rank]["scheduled_ns"]==threshold,
                               **group(values[rank:],tail=True))
    return result


def run(work, records, output):
    rows = [inspect(work,row) for row in read(records)["rows"] if row["status"] != "unissued"]
    with output.open("x", encoding="utf-8", newline="\n") as f:
        json.dump(dict(qualification=False, descriptive_only=True,
                       order=["scheduled_ns","block","id"], rows=rows), f, sort_keys=True, separators=(",",":"))
        f.write("\n")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("work",type=Path)
    cli.add_argument("records",type=Path)
    cli.add_argument("output",type=Path)
    args = cli.parse_args()
    run(args.work, args.records, args.output)
