"""Normalize the sealed §162 observations. Raw events stay within their own process clocks."""
from collections import Counter, defaultdict
from pathlib import Path, PurePosixPath
import argparse
import gzip
import hashlib
import json
import re
import tarfile

from anchor import RUNS, emit, pins, read, require, sha
from raftpath import decode

BLOCK = re.compile(r"evidence/block-(\d{3})\.json")
TAGS = re.compile(r"t(0[5-9]|1[012])-(server|both)-(legacy|buffered)")
EVENTS = ("hc2_dispatch", "h2_get_read_index_context", "hc2_read_quorum",
          "hc2_dispatch_done", "hc2_reply_grpc_poll")
TSV = [f"raw/member-{s}/od7-read-trace.tsv" for s in range(3)]


def inventory(tar, case, build):
    tag = case["tag"]
    report = read(tar.with_name(tag + ".json"))
    require(sha(tar) == case["sha256"] == report["sha256"] and
            tar.stat().st_size == case["bytes"] == report["bytes"], "archive changed")
    hashes, raw, names = {}, {}, set()
    with tarfile.open(tar, "r|gz") as handle:
        for entry in handle:
            name = entry.name
            p = PurePosixPath(name)
            require(entry.isfile() and entry.size <= 256 * 1024**2 and p.parts and ".." not in p.parts
                    and not p.is_absolute() and p.as_posix() == name and ":" not in name
                    and "\\" not in name and name.casefold() not in names, "unsafe or repeated entry")
            names.add(name.casefold())
            data = handle.extractfile(entry).read()
            require(len(data) == entry.size, "short input")
            if name == "SHA256SUMS":
                expected = {}
                for line in data.decode().splitlines():
                    digest, key = line.split("  ", 1)
                    require(key not in expected, "repeated hash")
                    expected[key] = digest
                continue
            hashes[name] = hashlib.sha256(data).hexdigest()
            if name in TSV:
                raw[name] = data
            elif name == "receipt.json":
                r = json.loads(data)
    require(expected == hashes and len(names) == case["files"] == report["files"], "inner hashes")
    number, mask, mode = TAGS.fullmatch(tag).groups()
    require(report["receipt"] == r and r["tag"] == tag and r["scope"] == "local_loopback"
            and not r["qualification"] and r["shape"] == "full" and r["mask"] == mask
            and r["mode"] == mode and r["build"] == case["build"] == "buffer03"
            and r["runner_sha256"] == case["runner_sha256"]
            and r["native_exit"] == case["native_exit"] and r["exit_code"] == case["wrapper_exit"]
            and r["order"] == ("ABBABAAB" if int(number) < 9 else "BAABABBA")
            and r["overlay_sha256"] == build["overlay_sha256"]
            and {r["server_sha256"], r["harness_sha256"]} == set(build["files"].values()),
            "receipt mismatch")
    return r, [raw[n] for n in TSV], hashes


def sdk(window, kind, stopped):
    attempts = window["phase"]["attempts"]
    refused = [v for v in attempts if v["issue"] or v["primary"]["issue"]]
    require(len(refused) == int(stopped) and {v["id"] for v in attempts} == set(range(len(attempts)))
            and window["phase"]["planned"] == 12288, "unexpected failed ID or schedule")
    if stopped:
        r, = refused
        require(r["id"] == 4059 and r["permit_ns"] is None and r["issue"]["kind"] == "in_flight_limit"
                and r["issue"]["limit"] == 1024 and r["released_ns"] == 2326521167, "unexpected stop")
    ids = window.get("transport" if kind == "both" else "request_identities")
    bound = kind != "off" and not stopped
    require((ids is not None) == bound, "identity coverage differs")
    match = {}
    if bound:
        require(not ids["repeated_stages"], "repeated client stage")
        match = {v["id"]: v for v in ids["rows"]}
        require(len(match) == len(ids["rows"]) == len(attempts), "duplicate ID")
    calls, pairs = [], {}
    for c in sorted(attempts, key=lambda x: x["id"]):
        if c["issue"]:
            continue
        i, s = c["id"], c["owner_slot"]
        scheduled, a, b = c["scheduled_ns"], c["primary"]["start_ns"], c["primary"]["reply_ns"]
        require(s == c["endpoint_slot"] and s in range(3) and i == len(calls) and
                0 <= scheduled <= a < b <= window["phase"]["elapsed_ns"], "client call")
        item = dict(id=i, slot=s, schedule=scheduled, start=a, reply=b)
        if bound:
            row = match[i]
            key = row["generation"], row["correlation"]
            require(key[0] == 75001+s and key not in pairs, "bad client generation or correlation")
            pairs[key] = i
            item.update(generation=key[0], correlation=key[1])
            if kind == "both":
                q, z = row["grpc_request_stream_poll_ns"], row["grpc_decoded_response_ns"]
                require(a <= row["invoke_submit_ns"] <= q <= z <= row["invoke_done_ns"] <= b, "client marks")
                item.update(request=q, decoded=z)
        calls.append(item)
    require(len(calls) == (4059 if stopped else 12288)
            and sum(c["schedule"] < 10**9 for c in calls) == 1746, "successful calls")
    return calls, pairs


def timed_events(slot, context, traces):
    origin, leader = traces[slot][context], traces[2].get(context, {})
    first = ("begin", "read_state", "applied", "index_done")
    require(all(origin.get(m) is not None for m in first) and
            origin["begin.is_leader"] == int(slot == 2), "missing or wrong local Raft stages")
    row = {m: origin[m] for m in first}
    row.update(begin_lock=origin["begin.lock_ns"], begin_ready=origin["begin.ready_ns"],
               apply_lock=origin.get("apply_lock.lock_ns"))

    def step(data, event, prefix):
        for suffix, name in (("", ""), (".lock_ns", "_lock"), (".step_ns", "_work"),
                             (".ready_ns", "_ready"), (".accepted", "_ok")):
            row[prefix+name] = data.get(event+suffix)

    if slot < 2:
        key = str(slot)
        row.update(forward=origin.get("send_started.MsgReadIndex.2"),
                   forward_finished=origin.get("send_finished.MsgReadIndex.2"),
                   forward_cancelled=origin.get("send_cancelled.MsgReadIndex.2"),
                   answer=leader.get("send_started.MsgReadIndexResp."+key),
                   answer_finished=leader.get("send_finished.MsgReadIndexResp."+key),
                   answer_cancelled=leader.get("send_cancelled.MsgReadIndexResp."+key))
        step(leader, "step.MsgReadIndex."+key, "request_step")
        step(origin, "step.MsgReadIndexResp.2", "answer_step")
    for peer in range(2):
        j = str(peer)
        row["heartbeat_"+j] = leader.get("send_started.MsgHeartbeat."+j)
        step(leader, "step.MsgHeartbeatResponse."+j, "ack_"+j)
        remote = traces[peer].get(context, {})
        row["hb_step_"+j] = remote.get("step.MsgHeartbeat.2")
        row["hb_return_"+j] = remote.get("send_started.MsgHeartbeatResponse.2")
    return row


def enqueue_marks(slices):
    result = {}
    for slot, raw in enumerate(slices):
        for line in raw.splitlines():
            if b"\thc2_reply_enqueued\t" not in line:
                continue
            stamp, _, _, generation, seq, *_ = line.split(b"\t")
            key = int(generation), int(seq)
            require(key[0] == 75001+slot and key not in result, "queue witness")
            result[key] = int(stamp)
    return result


def join(rows, traces, calls, pairs, enqueued):
    by_key, proofs = defaultdict(dict), defaultdict(dict)
    for r in rows:
        s, event, f = r["slot"], r["event"], r["fields"]
        if event in EVENTS:
            k = int(f[0]), int(f[1])
            require(k[0] == 75001+s, "server generation")
            source = by_key[k]
        elif event in ("owner_read", "index_done"):
            source = proofs[s, r["context"]]
        else:
            continue
        require(event not in source, "duplicate server stage")
        source[event] = r
    require(len(by_key) == len(calls) and (not pairs or by_key.keys() == pairs.keys()), "key mismatch")
    require(by_key.keys() == enqueued.keys(), "missing reply channel binding")
    seen, work = set(), []
    for key, group in by_key.items():
        gen, seq = key
        slot, i = gen-75001, pairs.get(key)
        require(set(group) == set(EVENTS), "incomplete dispatch")
        ctx = group["h2_get_read_index_context"]["fields"][2]
        require(ctx not in seen and ctx in traces[slot], "missing or repeated proof context")
        seen.add(ctx)
        markers = timed_events(slot, ctx, traces)
        proof = proofs[slot, ctx]
        require(proof.get("index_done", {}).get("server_mono_ns") == markers["index_done"] and
                proof["owner_read"]["fields"][0] == "true", "unmatched index or owner")
        dispatch, bridge, quorum, done, poll = [group[n]["server_mono_ns"] for n in EVENTS]
        require(dispatch <= markers["begin"] <= markers["read_state"] <= markers["applied"]
                <= markers["index_done"] <= bridge <= quorum <= proof["owner_read"]["server_mono_ns"]
                <= done <= enqueued[key] <= poll, "stage order")
        markers["enqueued"] = enqueued[key]
        if i is not None:
            require(calls[i]["slot"] == slot, "wrong call owner")
        work.append(dict(slot=slot, id=i, generation=gen, correlation=seq, context=ctx,
                         dispatch=dispatch, done=done, poll=poll, **markers))
    work.sort(key=lambda v: (v["slot"], v["dispatch"]))
    require(Counter(c["slot"] for c in calls) == Counter(v["slot"] for v in work), "slot count")
    for l, r in zip(work, work[1:]):
        if l["slot"] == r["slot"]:
            # Concurrent producers may submit distinct correlations out of allocation order.
            require(l["done"] <= r["dispatch"], "nonserial dispatch")
    return work


def replay(tar, case, folder, build):
    r, raw, hashes = inventory(tar, case, build)
    tag = case["tag"]
    starts = [0]*3
    summary = dict(tag=tag, mode=r["mode"], mask=r["mask"], order=r["order"],
                   exit_code=r["exit_code"], sha256=case["sha256"], files=case["files"],
                   build=r["build"], blocks=[])
    with tarfile.open(tar, "r|gz") as tf:
        for entry in tf:
            if not BLOCK.fullmatch(entry.name):
                continue
            body = tf.extractfile(entry).read()
            require(hashlib.sha256(body).hexdigest() == hashes[entry.name], "changed replay")
            block = json.loads(body)
            del body
            i = len(summary["blocks"])
            stopped = tag.startswith("t12-") and i == 6
            marked = r["order"][i] == "B"
            require(block["index"] == i and block["arm"] == r["order"][i]
                    and block["marked"] == marked and block["passed"] != stopped
                    and block["placement_stable"] and block["generator"] == "linux", "block binding")
            for edge in ("before", "after"):
                placement = block["placement"][edge]["Ok"]
                require(placement["leader"]["node_id"] == placement["members"][2]["node_id"]
                        and placement["leader"]["term"] == 1, "leader changed")
            window = block["measurement"]
            calls, pairs = sdk(window, r["mask"] if marked else "off", stopped)
            record = dict(index=i, arm=block["arm"], marked=marked, stopped=stopped, success=len(calls),
                          plan=block["plan_sha256"], peak=window["phase"]["peak_active"],
                          end=window["window_end_ns"], elapsed=window["phase"]["elapsed_ns"],
                          identities=len(pairs), raw_slices=[], warmup=block["warmup_count"])
            server = []
            if marked:
                evidence = block["server_marks"]
                require(not evidence["errors"] and len(evidence["receipts"]) == 3, "server evidence")
                slices = []
                for s, rec in enumerate(evidence["receipts"]):
                    stop = rec["total_file_bytes"]
                    chunk = raw[s][starts[s]:stop]
                    require(not rec["dropped"] and stop <= len(raw[s]) and chunk.endswith(b"\n")
                            and chunk.count(b"\n") == rec["written"], "trace slice")
                    slices.append(chunk)
                    record["raw_slices"].append([starts[s], stop])
                    starts[s] = stop
                traces, audit = decode(slices)
                server = join(evidence["rows"], traces, calls, pairs, enqueue_marks(slices))
                record["extra_origins"] = sum(z["origins"] for z in audit["slots"]) - len(server)
                record["out_of_order"] = sum(l["slot"] == r["slot"] and l["correlation"] > r["correlation"]
                                            for l, r in zip(server, server[1:]))
                emit(folder/f"{tag[:3]}-{i}-audit.json", audit)
                del traces, evidence, audit, slices
            name = folder/f"{tag[:3]}-{i}.jsonl.gz"
            with name.open("xb") as file, gzip.GzipFile(filename="", mode="wb", fileobj=file,
                                                        compresslevel=2, mtime=0) as sink:
                for rows in (calls, server):
                    for row in rows:
                        sink.write((json.dumps(row, separators=(",", ":"), sort_keys=True)+"\n").encode())
            record["sha256"] = sha(name)
            summary["blocks"].append(record)
            print(tag, i, len(calls), len(pairs), len(server), flush=True)
            del block, window, server, calls, pairs
    require(starts == list(map(len, raw)) and len(summary["blocks"]) == (7 if r["exit_code"] else 8),
            "unexamined raw suffix or blocks missing")
    emit(folder/(tag[:3]+".json"), summary)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    parser.add_argument("series", nargs="*", help="t05..t12. Default is all eight.")
    args = parser.parse_args()
    checks = pins(162)
    cases = {c["tag"][:3]: c for c in checks["cases"] if TAGS.fullmatch(c["tag"])}
    require(len(cases) == 8, "coverage")
    args.out.mkdir(exist_ok=False)
    for key in args.series or sorted(cases, reverse=True):
        item = cases[key]
        replay(RUNS/(item["tag"]+".tar.gz"), item, args.out, checks["builds"]["buffer03"])
