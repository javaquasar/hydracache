"""Validate a sealed local GET trial, recomputing ranks, CPU and raw server evidence."""
import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import tarfile


HEX64 = re.compile(r"[0-9a-f]{64}")
CONTEXT = re.compile(r"[0-9a-fA-F]{32}")
MASKS = {"off", "sdk", "server", "both"}
CAPTURED = {"hc2_dispatch", "hc2_dispatch_done", "hc2_reply_grpc_poll", "hc2_read_quorum",
            "owner_read", "h2_get_read_index_context", "index_done", "index_unavailable",
            "index_timeout", "send_started", "send_finished", "send_cancelled"}
MAP = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"


def check(ok, label):
    if not ok:
        raise ValueError(label)


def sha(body):
    return hashlib.sha256(body).hexdigest()


def members(path):
    selected, hashes, folded = {}, {}, set()
    with tarfile.open(path, "r|gz") as archive:
        for item in archive:
            name = PurePosixPath(item.name)
            check(not name.is_absolute() and ".." not in name.parts and name.parts
                  and "\\" not in item.name and name.as_posix() == item.name, "unsafe archive path")
            if item.isdir():
                continue
            check(item.isfile() and item.name.casefold() not in folded, "duplicate or nonregular member")
            check(item.size <= 256 * 1024**2, "oversized evidence member")
            folded.add(item.name.casefold())
            with archive.extractfile(item) as file:
                body = file.read()
            hashes[item.name] = sha(body)
            if item.name in {"SHA256SUMS", "config.json", "receipt.json", "reference.json"} or re.fullmatch(
                r"evidence/(?:block-\d{3}|owners-[\w-]+|preload|plan|run|verdict)\.json|"
                r"raw/member-[0-2]/od7-read-trace\.tsv|control/placement_(?:post_)?ready\.json",
                item.name,
            ):
                selected[item.name] = body
            if name.name == "od7-local-buffer-fault":
                selected[item.name] = body
    sums = {}
    for line in selected.pop("SHA256SUMS").decode("utf8").splitlines():
        digest, name = line.split(maxsplit=1)
        name = name.lstrip("*")
        check(HEX64.fullmatch(digest) and name not in sums, "bad checksum row")
        sums[name] = digest
    hashes.pop("SHA256SUMS")
    check(hashes == sums, "archive checksum or coverage")
    return selected, len(hashes)


def read(data, name):
    return json.loads(data[name])


def p99(values):
    check(values, "empty rank population")
    return sorted(values)[(99 * len(values) + 99) // 100 - 1]


def verify_ids(window, ops, mask, seen, poll_doc):
    sdk = mask in {"sdk", "both"}
    bridge = mask == "server"
    marks, identities = window["transport"], window.get("request_identities")
    check((marks is not None) == sdk and (identities is not None) == bridge
          and (poll_doc is not None) == sdk, "mask and SDK evidence disagree")
    if not (sdk or bridge):
        return {}
    source = marks if sdk else identities
    check(source["repeated_stages"] == 0, "duplicate SDK stage")
    rows = {}
    for row in source["rows"]:
        ident = row["id"]
        check(ident in ops and ident not in rows, "unknown or duplicate SDK ID")
        key = row["generation"], row["correlation"]
        check(key[0] == 75001 + ops[ident]["endpoint_slot"] and type(key[1]) is int
              and key[1] > 0 and key not in seen, "wrong generation or repeated correlation")
        rows[ident] = row
        seen.add(key)
    check(rows.keys() == ops.keys(), "missing SDK ID")
    if bridge:
        check(all(set(row) == {"id", "generation", "correlation"} for row in rows.values()),
              "server-only captured extra SDK stages")
        return rows
    polls = {}
    by_endpoint = defaultdict(list)
    for poll in poll_doc["rows"]:
        ident = poll["id"]
        check(ident in rows and ident not in polls, "unknown or duplicate poll ID")
        row, op = rows[ident], ops[ident]
        check((poll["generation"], poll["correlation"], poll["poll_ns"], poll["endpoint"]) ==
              (row["generation"], row["correlation"], row["grpc_request_stream_poll_ns"],
               op["endpoint_slot"]), "unbound SDK poll")
        check(op["primary"]["start_ns"] <= row["invoke_submit_ns"] <= poll["poll_ns"] <=
              row["grpc_decoded_response_ns"] <= row["invoke_done_ns"] <= op["primary"]["reply_ns"],
              "inverted SDK clock")
        polls[ident] = poll
        by_endpoint[poll["endpoint"]].append(poll)
    check(polls.keys() == rows.keys(), "missing SDK poll")
    for group in by_endpoint.values():
        group.sort(key=lambda poll: (poll["poll_ns"], poll["id"]))
        for poll, after in zip(group, group[1:] + [None], strict=True):
            check(poll["successor_id"] == (after["id"] if after else None), "SDK successor does not match")
    return rows


def raw_rows(body, slot):
    check(not body or body.endswith(b"\n"), "truncated raw TSV")
    records, count = [], Counter()
    for line in body.decode("utf8").splitlines():
        stamp, event, context, *fields = line.split("\t")
        check(stamp.isascii() and stamp.isdecimal() and re.fullmatch(r"[a-z0-9_]+", event)
              and CONTEXT.fullmatch(context), "invalid raw TSV row")
        count[event] += 1
        if (event in CAPTURED or event == "hc2_reply_enqueued") and all(
            re.fullmatch(r"[A-Za-z0-9_-]*", f) for f in fields
        ):
            records.append(dict(slot=slot, server_mono_ns=int(stamp), event=event,
                                context=context, fields=fields))
    return records, count


def verify_joins(records, ids):
    invocations = defaultdict(dict)
    proofs = defaultdict(dict)
    for row in records:
        event, slot = row["event"], row["slot"]
        if event in {"hc2_dispatch", "hc2_dispatch_done", "hc2_reply_grpc_poll",
                     "h2_get_read_index_context", "hc2_read_quorum", "hc2_reply_enqueued"}:
            generation, correlation = map(int, row["fields"][:2])
            target = invocations[slot, generation, correlation]
        elif event in {"index_done", "owner_read", "index_unavailable", "index_timeout"}:
            target = proofs[slot, row["context"]]
        else:
            continue
        check(event not in target, "duplicate server event")
        target[event] = row
    expected = {(r["generation"] - 75001, r["generation"], r["correlation"]) for r in ids.values()}
    check(invocations.keys() == expected, "unknown or missing server invocation")
    used = set()
    for key, events in invocations.items():
        required = {"hc2_dispatch", "h2_get_read_index_context", "hc2_read_quorum",
                    "hc2_dispatch_done", "hc2_reply_enqueued", "hc2_reply_grpc_poll"}
        check(required <= events.keys(), "missing server event")
        binding = events["h2_get_read_index_context"]
        context = key[0], binding["fields"][2]
        check(context not in used and context in proofs, "unbound or repeated ReadIndex proof")
        used.add(context)
        proof = proofs[context]
        check(set(proof) == {"index_done", "owner_read"} and proof["owner_read"]["fields"][0] == "true",
              "ReadIndex proof failed or incomplete")
        stamps = [r["server_mono_ns"] for r in (events["hc2_dispatch"], proof["index_done"], binding,
                  events["hc2_read_quorum"], proof["owner_read"], events["hc2_dispatch_done"],
                  events["hc2_reply_enqueued"], events["hc2_reply_grpc_poll"])]
        check(stamps == sorted(stamps), "inverted server response timeline")
    return len(expected)


def audit_sends(records):
    states = Counter()
    known = Counter()
    for r in records:
        event = r["event"]
        if event not in {"send_started", "send_finished", "send_cancelled"}:
            continue
        fields = r["fields"]
        expected = {"send_started": 4, "send_finished": 5, "send_cancelled": 4}
        check(len(fields) == expected[event] and all(x.isdecimal() for x in fields[1:3])
              and (event != "send_started" or fields[3] == "")
              and (event != "send_finished" or fields[3] in {"true", "false"} and fields[4].isdecimal())
              and (event != "send_cancelled" or fields[3].isdecimal()), "invalid send event payload")
        key = (r["slot"], r["context"], *fields[:3])
        states[key] += 1 if event == "send_started" else -1
        known[event] += 1
    return dict(counts=known, unmatched_starts=sum(n for n in states.values() if n > 0),
                unmatched_terminals=-sum(n for n in states.values() if n < 0))


def server_window(block, server, ids, epoch, offsets, raw, buffered=False):
    marks, off = block["server_marks"], block["server_off"]
    if not server:
        check(marks is None and off is not None and set(off) == {"Ok"}, "missing server off receipt")
        off = off["Ok"]
        check(off["epoch"] == epoch + 1 and off["unchanged"] is True
              and off["expected_total_file_bytes"] == offsets
              and off["receipts"] == [{"total_file_bytes": n, "written": 0, "dropped": 0} for n in offsets],
              "unmarked epoch or counter mismatch")
        return off["epoch"], offsets, Counter(), 0, {}
    check(off is None and marks is not None and marks["epoch"] == epoch + 2 and not marks["errors"]
          and len(marks["receipts"]) == 3, "marked epoch or receipt mismatch")
    records, total, ends = [], Counter(), []
    for slot, receipt in enumerate(marks["receipts"]):
        end = receipt["total_file_bytes"]
        check(offsets[slot] < end <= len(raw[slot]) and receipt["dropped"] == 0,
              "missing raw TSV range or dropped record")
        rows, kinds = raw_rows(raw[slot][offsets[slot]:end], slot)
        check(sum(kinds.values()) == receipt["written"], "raw row count differs")
        records.extend(rows)
        total.update(kinds)
        ends.append(end)
    check([r for r in records if r["event"] in CAPTURED] == marks["rows"], "raw and native filtered rows differ")
    sends = audit_sends(records)
    check(not buffered or not (sends["unmatched_starts"] or sends["unmatched_terminals"]),
          "buffered window lost a send start or completion")
    return marks["epoch"], ends, total, verify_joins(records, ids), sends


def cpu(window, run):
    before, after = [window["resources"][boundary] for boundary in ("before", "after")]
    check(len(before) == len(after) == len(run["processes"]) == 4, "four live CPU samples required")
    result = {}
    for a, b, process in zip(before, after, run["processes"], strict=True):
        check(a["process"] == b["process"] == process and a["read_end_mono_ns"] <= b["read_begin_mono_ns"],
              "CPU identity or boundary changed")
        left, right = a["usage"]["Ok"], b["usage"]["Ok"]
        check(left["start_ticks"] == right["start_ticks"], "CPU process incarnation changed")
        deltas = [right[key] - left[key] for key in ("user_ticks", "system_ticks")]
        check(min(deltas) >= 0, "CPU count went backwards")
        result[f"{process['role']}/{process['slot']}"] = sum(deltas)
    check(result.keys() == {"generator/None", "member/0", "member/1", "member/2"}, "CPU roles differ")
    return result


def paced_windows(window, ops, rate):
    released = {row["id"]: row for row in window["releases"]}
    reaped = {row["id"]: row for row in window["reaps"]}
    count = len(ops)
    check(len(window["releases"]) == len(window["reaps"]) == count
          and released.keys() == reaped.keys() == ops.keys(), "release or drain IDs")
    check(window["timer"]["error"] is None and window["timer"]["producer_terminal"] == "completed",
          "absolute timer failed")
    check(window["timer"]["thread"]["affinity"] == [4], "absolute timer ran outside CPU 4")
    unique = set(row["sequence"] for row in window["reaps"])
    check(len(unique) == count, "duplicated reap sequence")
    for ident, op in ops.items():
        release, reap = released[ident], reaped[ident]
        start = window["clock"]["start_mono_ns"]
        deadline = release["deadline_mono_ns"]
        emitted = release["producer_release_mono_ns"]
        wake, decision = release["wake_mono_ns"], release["decision_mono_ns"]
        asleep = (release["wake_kind"] == "slept" and wake is not None
                  and decision <= deadline <= wake <= emitted)
        already_due = (release["wake_kind"] == "already_due" and wake is None
                       and release["wake_ns"] is None and deadline <= decision <= emitted)
        check(abs(op["scheduled_ns"] - ident * 10**9 / rate) < 2 and
              start + op["scheduled_ns"] == deadline and (asleep or already_due)
              and op["done_ns"] <= reap["reaped_ns"], "absolute release or drain ordering")
    return max(r["reaped_ns"] for r in reaped.values()) - window["window_end_ns"]


def map_digest(ref):
    roster = ref["roster"]
    canonical = ["od7-fixed-owners-v1", dict(ports=roster["ports"], identities=roster["identities"]),
                 ref["leader_slot"], [dict(primary=p["primary"], backup=p["backup"]) for p in ref["owners"]]]
    return sha(json.dumps(canonical, ensure_ascii=False, separators=(",", ":")).encode())


def map_boundary(document, ref, reference_pin, boundary, plan_names):
    observed = document["observation"]["Ok"]
    check(document["passed"] and document["map_sha256"] == ref["map_sha256"]
          and document["reference_sha256"] == reference_pin and document["boundary"] == boundary
          and document["quickack_variant"] == ref["quickack_variant"]
          and document["adapter_variants"] == [ref["quickack_variant"]] * 3 and
          document["runtime"] == {"Ok": ref["cpu"]} and
          document["plans"] == {name: {"Ok": ref["plans"][name]} for name in plan_names} and
          observed["owners"] == ref["owners"] and observed["leader_slot"] == ref["leader_slot"],
          "placement, plan or owner binding " + boundary)
    return observed


def ranks(pools, order, plan):
    result = {}
    for pop in ("all", "follower_slot_0", "follower_slot_1"):
        rows_a, rows_b = (pools[arm][pop] for arm in "AB")
        count = len(plan) if pop == "all" else sum(row["owner"] == int(pop[-1]) for row in plan)
        check(len(rows_a) == len(rows_b) == count * (len(order) // 2), "p99 denominator")
        result[pop] = {}
        for i, key in enumerate(("reply_from_schedule", "reply_from_sdk")):
            a, b = [p99([row[i] for row in rows]) for rows in (rows_a, rows_b)]
            result[pop][key] = dict(a_p99_ns=a, b_p99_ns=b, count_per_arm=len(rows_a),
                                    within_5_percent=a > 0 and 20 * abs(b - a) <= a)
    return result


def attempt(path):
    data, checked = members(path)
    cfg, receipt = [read(data, n + ".json") for n in ("config", "receipt")]
    verdict = read(data, "evidence/verdict.json") if "evidence/verdict.json" in data else None
    check(receipt["scope"] == "local_loopback" and receipt["qualification"] is False
          and cfg["network"]["kind"] == "local_loopback", "wrong execution scope")
    tag, mask, order = [receipt[key] for key in ("tag", "mask", "order")]
    check(mask in MASKS and mask == cfg["observation_sensors"] and order == cfg["order"], "configuration binding")
    result = dict(tag=tag, mask=mask, order=order, qualification=False, files_checked=checked,
                  exit_code=receipt["exit_code"], mode=receipt["mode"], shape=receipt["shape"])
    with path.open("rb") as file:
        result["archive_sha256"] = hashlib.file_digest(file, "sha256").hexdigest()
    if receipt["exit_code"] != 0:
        check(verdict is None or verdict["passed"] is False or receipt.get("buffer_faults")
              or any(PurePosixPath(n).name == "od7-local-buffer-fault" for n in data),
              "nonzero exit with successful verdict")
        return dict(result, status="technical_stop", native_verdict=verdict)
    check(not any(PurePosixPath(n).name == "od7-local-buffer-fault" for n in data)
          and not receipt.get("buffer_faults"), "buffer recorded a sticky fault")
    check(verdict is not None and verdict["passed"] and verdict["attempted_blocks"] == len(order),
          "nominally successful incomplete fixture")
    run = read(data, "evidence/run.json")
    check(run["network_kind"] == "local_loopback" and run["clk_tck"] == 100
          and run["order"] == order and run["observation_sensors"] == mask, "unbound local run")
    check(1745.18 < run["rate"] < 1745.19, "changed Linux timer rate")
    check(receipt["shape"] in {"short", "full"}, "unsupported run shape")
    short = receipt["shape"] == "short"
    count, warm = (1024, 271) if short else (12288, 1024)
    check(order in ({"ABBA", "BAAB"} if short else {"ABBABAAB", "BAABABBA"})
          and (run["operations_per_block"], run["warmup_operations"]) == (count, warm)
          and (cfg["operations_per_block"], cfg["warmup_operations"]) == (count, warm)
          and run["payload_bytes"] == 128 and run["partitions"] == 271, "unexpected size")
    for arm in "ab":
        key = "arm_" + arm
        check(run[key] == cfg[key] == dict(generator="linux", marked=arm == "b" and mask != "off"),
              "wrong arm generator or mark")
    expected = read(data, "reference.json")
    native = read(data, "evidence/owners-reference.json")
    ref = native["reference"]
    reference_pin = sha(data["reference.json"])
    check(expected == ref and native["sha256"] == reference_pin and ref["leader_slot"] == 2
          and ref["quickack_variant"] == cfg["quickack_variant"]
          and ref["map_sha256"] == map_digest(ref) == MAP and len(ref["owners"]) == 271,
          "wrong preregistered placement")
    build = dict(daemon_sha256=receipt["server_sha256"], harness_sha256=receipt["harness_sha256"])
    check(ref["build"] == build and all(HEX64.fullmatch(v) for v in build.values())
          and HEX64.fullmatch(receipt["overlay_sha256"]), "unexpected test or server build")
    if receipt["family"] in {"buffer", "joint"}:
        expected_mode = ["1" if receipt["mode"] == "buffered" else "0"] * 3
        for boundary in ("placement_ready", "placement_post_ready"):
            proof = read(data, "control/" + boundary + ".json")
            check(proof["ok"] and proof["buffer_mode_by_slot"] == expected_mode, "live buffer mode differs")
    boundaries = [("initial", []), ("stable", []), ("before-preload", ref["plans"]),
                  ("final", ref["plans"])]
    for i in range(len(order)):
        base = f"block-{i:03}"
        ordinary = [f"{base}-warmup", f"{base}-measurement"]
        boundaries.extend((f"{base}-{phase}", ordinary if phase != "before-issue" else ordinary[1:])
                          for phase in ("before", "before-issue", "after"))
    initial = None
    member_pids = [p["pid"] for p in run["processes"] if p["role"] == "member"]
    for name, plan_names in boundaries:
        doc = read(data, f"evidence/owners-{name}.json")
        observed = map_boundary(doc, ref, reference_pin, name, plan_names)
        if initial is None:
            initial = observed["placement"]
        check(observed["placement"] == initial and doc["member_pids"] == member_pids
              and initial["leader"]["term"] > 0, "term, generation or live roster changed")
    plan = read(data, "evidence/plan.json")["slots"]
    check(len(plan) == count, "GET plan length")
    for i, slot in enumerate(plan):
        parts = slot["partitions"]
        check(slot["id"] == i and slot["operation"] == "get" and len(parts) == 1
              and 0 <= parts[0] < 271 and slot["endpoint"] == slot["owner"] == ref["owners"][parts[0]]["primary"],
              "owner plan mapping")
    preload = read(data, "evidence/preload.json")
    check(preload["issue"] is None and preload["operations"] == 271
          and HEX64.fullmatch(preload["value_sha256"]), "invalid preload evidence")
    raw = [data[f"raw/member-{slot}/od7-read-trace.tsv"] for slot in range(3)]
    if mask in {"server", "both"}:
        check(all(raw), "one or more full server TSVs are missing")
    windows, pools, ticks = [], {s: defaultdict(list) for s in "AB"}, {s: Counter() for s in "AB"}
    offsets, epoch, seen = [0, 0, 0], 0, set()
    for i, arm in enumerate(order):
        block = read(data, f"evidence/block-{i:03}.json")
        actual_mask = mask if arm == "B" else "off"
        active = actual_mask in {"server", "both"}
        cfg_arm = cfg["arm_" + arm.lower()]
        check(block["index"] == i and block["arm"] == arm and block["passed"] and
              block["marked"] == cfg_arm["marked"] and block["placement_stable"] and
              block["write_counters_unchanged"], "failed or substituted block")
        for period, n in [("warmup", warm), ("measurement", count)]:
            phase = f"block-{i:03}-{period}"
            window = block[period]
            measured = period == "measurement"
            observed = actual_mask if measured else "off"
            contract, = (r for r in ref["blocks"] if r["name"] == phase)
            dispatch = contract["dispatch"]
            check(contract["count"] == n and dispatch["arm"] == cfg_arm
                  and dispatch["namespace_isolated"] is False and dispatch["observation_sensors"] == mask
                  and dispatch["sdk_request_stages_observed"] == (observed in {"sdk", "both"})
                  and dispatch["server_request_events_observed"] == (observed in {"server", "both"}),
                  "reference observation mask")
            rows = window["phase"]["attempts"]
            ops = {row["id"]: row for row in rows}
            check(window["passed"] and not window["stop_reason"] and window["phase"]["first_failure_id"] is None
                  and len(rows) == len(ops) == window["phase"]["planned"] == n
                  and ops.keys() == set(range(n)), "failed, missing or duplicate GET")
            drain = paced_windows(window, ops, run["rate"])
            name = f"evidence/owners-{phase}-poll-successors.json"
            ids = verify_ids(window, ops, observed, seen, read(data, name) if name in data else None)
            for ident, op in ops.items():
                primary, owner = op["primary"], op["owner_slot"]
                start, reply = primary["start_ns"], primary["reply_ns"]
                check(op["issue"] is None and primary["issue"] is None and op["restore"] is None
                      and op["endpoint_slot"] == owner == plan[ident]["owner"]
                      and op["scheduled_ns"] <= op["released_ns"] <= start <= reply <= op["done_ns"]
                      and op["observed_value_sha256"] == preload["value_sha256"], "GET outcome, timestamp or owner")
                if measured:
                    row = (reply - op["scheduled_ns"], reply - start)
                    pools[arm]["all"].append(row)
                    if owner < 2:
                        pools[arm][f"follower_slot_{owner}"].append(row)
            if measured:
                epoch, offsets, types, joins, sends = server_window(
                    block, active, ids, epoch, offsets, raw, receipt["mode"] == "buffered"
                )
                cpu_ticks = cpu(window, run)
                ticks[arm].update(cpu_ticks)
                windows.append(dict(index=i, arm=arm, epoch=epoch, events=types, joins=joins,
                                    ids=len(ids), cpu_ticks=cpu_ticks, drain_ns=max(0, drain), sends=sends))
    check(offsets == list(map(len, raw)), "unaccounted raw server bytes after final boundary")
    six = ranks(pools, order, plan)
    cpu_a, cpu_b = [sum(ticks[arm].values()) for arm in "AB"]
    marker_pass = all(r["within_5_percent"] for population in six.values() for r in population.values())
    cpu_pass = cpu_a > 32 and 5 * (cpu_b + 32) <= 6 * (cpu_a - 32)
    return dict(result, status="verified" if short or marker_pass and cpu_pass else "not_admitted",
                measured=count * len(order), warmup=warm * len(order), six_p99=six, windows=windows,
                cpu_ticks=ticks, marker_p99_pass=marker_pass, cpu_within_20_percent=cpu_pass,
                diagnostic_only=short, owner_boundaries=len(boundaries),
                owner_map_sha256=ref["map_sha256"], plans=ref["plans"],
                term=initial["leader"]["term"], family=receipt["family"], build=build,
                overlay_sha256=receipt["overlay_sha256"], cpu_with_drain=receipt.get("cpu_with_drain"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--result", required=True, type=Path)
    args = parser.parse_args()
    try:
        result = attempt(args.archive)
    except (ValueError, KeyError, TypeError, OSError, tarfile.TarError) as error:
        result = dict(status="audit_rejected", reason=str(error), qualification=False)
    with args.result.open("x", encoding="utf-8") as file:
        json.dump(result, file, indent=2, sort_keys=True)
        file.write("\n")
    print(result["status"], result.get("reason", result.get("tag", "")))
    if result["status"] in {"audit_rejected", "technical_stop"}:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
