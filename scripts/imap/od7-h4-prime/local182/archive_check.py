"""Verify every drain against the original slot, then use the P reader for the GET/ReadIndex join."""
from collections import Counter
import csv
from pathlib import Path
import re
import sys
import archive_replay as ar
from archive_replay import need, load, save, old, previous
import phase_cost

# The replay domain is exactly the successful GET traces in the pinned archives.
# n = u64, w = u128, h = fixed hexadecimal context, b = bool, e = empty field.
SHAPE = {
    "applied":"nn", "apply_lock":"nn", "begin":"bnnnnn", "h2_get_read_index_context":"nnh",
    "hc2_dispatch":"nne", "hc2_dispatch_done":"nne", "hc2_read_quorum":"nnn",
    "hc2_reply_enqueued":"nn", "hc2_reply_grpc_poll":"nn", "index_done":"n",
    "owner_read":"bnnnnnn", "read_state":"nn", "send_cancelled":"mnnw",
    "send_finished":"mnnbw", "send_started":"mnne", "step":"mnnbnnnnn",
}
MESSAGES = {"MsgHeartbeat", "MsgHeartbeatResponse", "MsgReadIndex", "MsgReadIndexResp"}
HEX = re.compile("[0-9a-f]{32}")


def number(field, bits):
    return field.isascii() and field.isdecimal() and len(field) <= 39 and int(field) < (1 << bits)


def parse(line, slot):
    need(line.endswith("\n") and "\r" not in line, "truncated TSV")
    clock, event, context, *fields = line[:-1].split("\t")
    need(event in SHAPE and len(fields) == len(SHAPE[event]) and HEX.fullmatch(context)
         and number(clock, 128), "event header or field count")
    for code, text in zip(SHAPE[event], fields, strict=True):
        if code in "nw":
            valid = number(text, 64 if code == "n" else 128)
        elif code == "m":
            valid = text in MESSAGES
        elif code == "b":
            valid = text in ("true", "false")
        elif code == "h":
            valid = HEX.fullmatch(text)
        else:
            valid = code == "e" and text == ""
        need(valid, "malformed event field")
    if event in ("applied", "read_state"):
        need(int(fields[1]) > 0, "zero Raft index")
    return dict(slot=slot, event=event, context=context, server_mono_ns=int(clock), fields=fields)


def as_measurement(data, seen, size):
    need(len(data["ids"]) == size and type(data["sdk"]) is bool, "identity roster")
    attempts, trace = [], []
    for expected, tag in enumerate(data["ids"]):
        i, slot, gen, corr = tag
        need(all(type(v) is int for v in tag) and i == expected and slot in range(3)
             and gen == 75001 + slot and corr > 0 and (gen, corr) not in seen, "route, ID or reuse")
        seen.add((gen, corr))
        attempts.append(dict(id=i, owner_slot=slot, endpoint_slot=slot))
        trace.append(dict(id=i, generation=gen, correlation=corr))
    phase = dict(passed=True, transport=None, phase=dict(planned=size, attempts=attempts))
    phase["transport" if data["sdk"] else "request_identities"] = dict(rows=trace, repeated_stages=0)
    return phase


def join(pair, rows, receipts, epoch, data, epochs, seen, label, size=12288):
    need(len(receipts)==3 and all(set(v) == {"written","dropped","total_file_bytes"} and
         all(type(x) is int for x in v.values()) and v["written"] > 0 and
         v["total_file_bytes"] > 0 and v["dropped"] == 0 for v in receipts), "missing or bad receipt")
    phase = as_measurement(data, seen, size)
    proof = dict(epoch=epoch, scope="process_relative_monotonic_ns", rows=rows, errors=[], receipts=receipts)
    # The original P reader checks the context but its clock check skips hc2_read_quorum.
    # Require the ordering of all five HC/2 stages as well, even with exact event counts.
    requests = {r["id"]:r for r in phase["phase"]["attempts"]}
    _, links = phase_cost.joined(dict(server_marks=proof, measurement=phase), requests, [0]*3, Counter())
    need(len(links) == size, "missing ordered GET")
    result = previous.verify_server(pair, proof, phase, data["sdk"], True, epochs, label)
    need(result["complete"] and result["joined"] == size and result["missing_joins"] == 0, "lost join")
    return result


def read_log(folder, tag, slot):
    result = {}
    total = 0
    for line in (folder/f"{tag}-s{slot}.log").read_text(encoding="ascii").splitlines():
        name, epoch, count, size, cumulative = line.split("\t")
        total += int(size)
        need(name not in result and int(cumulative) == total, "drain continuity")
        result[name] = (int(epoch),int(count),int(size),total)
    need(len(result)==4, "incomplete drain")
    return result


def read_slot(inputs, output, w, snapshot):
    slot, name = w["slot"], w["name"]
    need(name == ar.slot_name(w["tag"], w["block"], slot), "wrong slot name")
    path = output/name
    need(snapshot[:3] == (w["epoch"],w["rows"],w["bytes"]) and path.stat().st_size == w["bytes"]
         and old.sha(path) == old.sha(inputs/name) == w["sha256"], "TSV changed")
    if w["tag"] in ar.RAW:
        need((snapshot[1],snapshot[2],snapshot[3]) == (w["receipt_rows"],w["receipt_bytes"],
             w["receipt_cumulative_bytes"]), "full stream receipt")
    exported, counts = [], Counter()
    with path.open(encoding="ascii", newline="") as stream:
        for line in stream:
            row = parse(line,slot)
            counts[row["event"]] += 1
            if row["event"] in ar.EXPORTED:
                exported.append(row)
    need(counts == w["events"] and len(exported) == w["exported_rows"] and
         ar.encoded_rows(exported) == w["projected_sha256"], "projection mismatch")
    return exported, dict(written=w["rows"],dropped=0,total_file_bytes=snapshot[3])


def check(inputs, output, dest):
    dest.mkdir()
    plan = load(inputs/"plan.json")
    receipt = load(output/"build.json")
    need(old.sha(output/"replay") == receipt["binary"] and receipt["plan"] == old.sha(inputs/"plan.json")
         and all(old.sha(output/"src"/name) == h for name,h in receipt["sources"].items()), "replay build")
    pair, _ = previous.private_readers()
    index = {(w["tag"], w["block"], w["slot"]):w for w in plan["windows"]}
    need(len(plan["windows"]) == len(index) == 72 and len(plan["identities"]) == 24, "coverage")
    with (ar.DOC/"tables/windows.csv").open("r", encoding="utf-8") as f:
        refs = {(r["attempt"],int(r["block"]),int(r["slot"])):r["sha256"] for r in csv.DictReader(f)}
    need({key:w["sha256"] for key,w in index.items()} == refs, "historical window digest")
    controls, joins = [], []
    for tag in ar.TAGS:
        seen, epochs = set(), set()
        logs = [read_log(output, tag, i) for i in range(3)]
        blocks = sorted({block for name,block,_ in index if name == tag})
        for i in blocks:
            rows, receipts = [], []
            ids = f"{tag}-b{i:02}.json"
            need(old.sha(inputs/ids) == plan["identities"][ids], "ID input changed")
            data = load(inputs/ids)
            epoch = index[tag,i,0]["epoch"]
            for slot in range(3):
                w = index[tag,i,slot]
                need(epoch == w["epoch"], "cross-slot epoch mismatch")
                values, info = read_slot(inputs, output, w, logs[slot].pop(w["name"]))
                rows.extend(values)
                receipts.append(info)
                controls.append(dict(tag=tag,scope="raw" if tag in ar.RAW else "projection",
                    block=i,slot=slot,epoch=epoch,rows=w["rows"],bytes=w["bytes"],
                    exported=len(values),receipt_rows=w["receipt_rows"],sha256=w["sha256"],
                    cumulative=info["total_file_bytes"]))
            v = join(pair,rows,receipts,epoch,data,epochs,seen,tag)
            joins.append(dict(tag=tag,block=i,epoch=epoch,mode="both" if data["sdk"] else "server",
                              joined=v["joined"],missing=v["missing_joins"],
                              **dict(zip(("F0","F1","L2"), v["joined_by_slot"], strict=True))))
        need(not any(logs) and len(epochs)==4 and len(seen)==49152, "incomplete four-epoch replay")
        print(tag, len(seen), flush=True)
    for name, data in (("captures",controls),("joins",joins)):
        with (dest/(name+".csv")).open("x", encoding="utf8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(data[0]), lineterminator="\n")
            writer.writeheader()
            writer.writerows(data)
    totals = {scope:{field:sum(r[field] for r in controls if r["scope"]==scope)
                      for field in ("rows","bytes","exported","receipt_rows")} for scope in ("raw","projection")}
    need(totals["raw"]["rows"]==2761202 and totals["projection"]["rows"]==3489670, "§181 totals")
    save(dest/"result.json",dict(windows=len(controls),joined=sum(r["joined"] for r in joins),
        totals=totals,reader="repeat.reader.verify_server",source=receipt,live_traffic=False))


if __name__ == "__main__":
    check(*map(Path,sys.argv[1:]))
