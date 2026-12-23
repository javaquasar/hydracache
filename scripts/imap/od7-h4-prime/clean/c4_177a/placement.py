"""Verify local C4 placement handshakes and process snapshots."""

import hashlib
import json
from pathlib import Path

from c4_177.matrix import roster


BACKGROUND = (0, 5, 6, 7)
BACKGROUND_TEXT = "0,5-7"


def _require(condition, detail):
    if not condition:
        raise ValueError(f"placement: {detail}")


def _integer(value, description, minimum=1):
    _require(type(value) is int and value >= minimum, f"invalid {description}")
    return value


def _object(pairs):
    result = dict(pairs)
    _require(len(result) == len(pairs), "duplicate JSON key")
    return result


def _decode(raw):
    return json.loads(raw, object_pairs_hook=_object)


def _read(path):
    return _decode(path.read_bytes())


def _ok(value, label):
    _require(type(value) is dict and value.keys() == {"Ok"}, f"{label} is missing or failed")
    return value["Ok"]


def _member(member, slot):
    _require(type(member["slot"]) is int and member["slot"] == slot, "incorrect member slot")
    return (
        _integer(member["pid"], "member PID", 2),
        _integer(member["grid_tid"], "reactor TID", 2),
        _integer(member["grid_start_ticks"], "reactor start ticks"),
    )


def _native(notes, request, request_read):
    _require(type(notes["schema_version"]) is int and notes["schema_version"] == 1
             and notes["method"] == "executed_async_grid_drive" and notes["accepted"] is True
             and notes["harness_pid"] == request["harness_pid"], "native grid witness was not accepted")
    members = request["members"]
    _require(len(notes["members"]) == len(members), "incomplete native grid witness")
    samples = []
    for slot, (entry, member) in enumerate(zip(notes["members"], members, strict=True)):
        pid, tid, ticks = _member(member, slot)
        _require(entry["slot"] == slot and entry["pid"] == pid
                 and _ok(entry["selected"], "native reactor selection") == member,
                 "native reactor selection differs from the request")
        observed = _integer(member["grid_attested_mono_ns"], "grid attestation time")
        sampled = _integer(entry["sampled_mono_ns"], "native grid sample time")
        _require(observed <= sampled <= request_read, "native grid sample was outside its handshake")
        _require(_ok(entry["witness"], "grid drive witness") == dict(
            schema_version=1, event="grid_drive_completed", pid=pid, tid=tid, start_ticks=ticks,
            comm="hydracache-grid", observed_monotonic_ns=observed,
        ), "grid drive witness identity differs")
        tasks = [task for task in _ok(entry["tasks"], "native task list") if task["tid"] == tid]
        _require(len(tasks) == 1 and _ok(tasks[0]["comm"], "native reactor name") == "hydracache-grid"
                 and _ok(tasks[0]["start_ticks"], "native reactor start ticks") == ticks,
                 "native task identity differs")
        samples.append(sampled)
    return samples


def _handshake(evidence, boundary, notes):
    request_raw = (evidence / f"request-{boundary}.json").read_bytes()
    request = _decode(request_raw)
    ready = _read(evidence / f"place-{boundary}.json")
    _require(type(request["schema_version"]) is type(ready["schema_version"]) is int
             and request["schema_version"] == ready["schema_version"] == 1
             and ready["ok"] is True and ready["buffer_mode_by_slot"] == []
             and ready["request_sha256"] == hashlib.sha256(request_raw).hexdigest(),
             f"{boundary} placement response differs from the raw request")
    harness = _integer(request["harness_pid"], "harness PID", 2)
    start = _integer(ready["request_read_monotonic_ns"], f"{boundary} request read time")
    finish = _integer(ready["monotonic_ns"], f"{boundary} placement acknowledgement time")
    _require(start <= finish, f"{boundary} placement response predates request")
    members = request["members"]
    _require(len(members) == len(ready["before"]) == len(ready["after"]) == 3,
             f"{boundary} incomplete placement roster")
    identities = [harness]
    for slot, member in enumerate(members):
        pid, tid, ticks = _member(member, slot)
        identities.extend((pid, tid))
        inherited = list(BACKGROUND) if boundary == "before" else [slot + 1]
        for field, mask in (("before", inherited), ("after", [slot + 1])):
            sample = ready[field][slot]
            _require(all(type(cpu) is int for cpu in sample["mask"]) and sample["mask"] == mask
                     and tuple(_integer(sample[name], name) for name in ("pid", "tid", "start_ticks"))
                     == (pid, tid, ticks),
                     f"{boundary} {field} reactor identity or affinity differs for slot {slot}")
            _integer(sample["processor"], "reported processor", 0)
    _require(len(set(identities)) == len(identities), "repeated process or reactor ID")
    sampled = _native(_read(evidence / notes), request, start)
    return request, finish, min(sampled)


def _threads(sample, member, lower, upper):
    _require(_ok(sample["affinity"], "process affinity") == BACKGROUND_TEXT,
             "process background CPU affinity differs")
    reactor = member["grid_tid"] if member is not None else None
    tasks = _ok(sample["threads"], "phase task list")
    seen = set()
    latest = lower
    for task in tasks:
        tid = _integer(task["tid"], "phase task TID", 2)
        _require(tid not in seen, "duplicate phase task TID")
        seen.add(tid)
        begin = _integer(task["read_begin_mono_ns"], "phase task sample start")
        end = _integer(task["read_end_mono_ns"], "phase task sample end")
        _require(latest <= begin <= end <= upper, "phase task sample lies outside its placement interval")
        latest = end
        ticks = _integer(_ok(task["counters"], "phase task counters")["start_ticks"], "phase task start ticks")
        affinity = _ok(task["affinity"], "phase task affinity")
        if tid == reactor:
            _require(affinity == str(member["slot"] + 1)
                     and _ok(task["name"], "phase reactor name") == "hydracache-grid"
                     and ticks == member["grid_start_ticks"], "phase reactor identity or affinity differs")
        else:
            _require(affinity == BACKGROUND_TEXT, "phase background CPU affinity differs")
        if tid == sample["process"]["pid"]:
            _require(ticks == sample["usage"]["Ok"]["start_ticks"], "process leader start ticks differ")
    _require(sample["process"]["pid"] in seen and (reactor is None or reactor in seen),
             "process leader or reactor is missing from phase task list")
    return latest, seen


def _snapshot(samples, request, processes, process_starts, lower, upper, with_threads):
    _require(type(samples) is list and len(samples) == len(processes), "incomplete phase resource snapshot")
    latest = lower
    seen = set()
    for index, (sample, expected) in enumerate(zip(samples, processes, strict=True)):
        process = sample["process"]
        _require(type(process["pid"]) is int and (process["slot"] is None or type(process["slot"]) is int)
                 and process == expected, "phase resource process differs from S2 roster")
        begin = _integer(sample["read_begin_mono_ns"], "phase process sample start")
        latest = _integer(sample["read_end_mono_ns"], "phase process sample end")
        _require(lower <= begin <= latest <= upper, "phase process sample lies outside its interval")
        ticks = _integer(_ok(sample["usage"], "phase process CPU counters")["start_ticks"], "process start ticks")
        _require(process_starts.setdefault(process["pid"], ticks) == ticks, "phase process incarnation changed")
        if with_threads:
            member = request["members"][index - 1] if index else None
            latest, tids = _threads(sample, member, latest, upper)
            _require(not (seen & tids), "phase task ID belongs to multiple processes")
            seen.update(tids)
        lower = latest
    return latest


def _phase(path, request, processes, process_starts, previous, post_sample):
    data = _read(path)
    _require(data["passed"] is True, "phase did not complete successfully")
    clock = data["clock"]
    _require(clock["start_lead_ns"] == 0, "C4 phase uses a scheduled lead")
    bridge_before = _integer(clock["bridge_before_ns"], "clock bridge start")
    start = _integer(clock["start_mono_ns"], "phase start")
    bridge_after = _integer(clock["bridge_after_ns"], "clock bridge end")
    window = _integer(data["window_end_ns"], "issue window duration")
    elapsed = _integer(data["phase"]["elapsed_ns"], "phase duration")
    _require(previous <= bridge_before <= start <= bridge_after
             and window < elapsed and bridge_after + elapsed <= post_sample, "phase placement interval is invalid")
    snapshots = data["resources"]
    def snapshot(name, lower, upper, with_threads):
        return _snapshot(snapshots[name], request, processes, process_starts, lower, upper, with_threads)

    snapshot("before", previous, bridge_before, True)
    window_sample = snapshot("window_end", bridge_before + window, bridge_after + elapsed, False)
    latest = snapshot("after", max(window_sample, bridge_before + elapsed), post_sample, True)
    return latest, dict(start_mono_ns=start, window_end_mono_ns=start + window, drain_end_mono_ns=start + elapsed)


def verify(row, source: Path) -> dict:
    """Read the S2 and placement evidence for every phase of one registered position."""
    _require(row in roster(), "unknown C4 position")
    evidence = source / "evidence"
    try:
        before, admitted, _ = _handshake(evidence, "before", "placement-threads-admission.json")
        after, post, post_sample = _handshake(evidence, "after", "placement-threads-post.json")
        _require(before == after and admitted < post_sample <= post, "placement handshakes differ or overlap")
        s2 = _ok(_read(evidence / "s2-admission.json"), "S2 admission")["roster"]
        harness = before["harness_pid"]
        _require(harness == s2["parent"] and len(s2["members"]) == 3, "S2 harness or member count differs")
        processes = [dict(pid=harness, role="generator", slot=None)]
        process_starts = {}
        for slot, (member, s2_member) in enumerate(zip(before["members"], s2["members"], strict=True)):
            _require(s2_member["slot"] == slot and s2_member["pid"] == member["pid"],
                     "placement PID differs from S2 roster")
            processes.append(dict(pid=member["pid"], role="member", slot=slot))
            process_starts[member["pid"]] = _integer(s2_member["start"], "S2 process start ticks")
        last_sample = admitted
        windows = []
        expected_blocks = {f"block-{index:03d}" for index in range(len(row.order))}
        _require({path.name for path in evidence.glob("block-*")} == expected_blocks, "partial or extra block")
        for index in range(len(row.order)):
            block = evidence / f"block-{index:03d}"
            local = _read(block / "local.json")
            _require(local["position"] == row.attempt_id and local["order"] == row.order
                     and type(local["block_index"]) is int and local["block_index"] == index,
                     f"wrong position or order for {block.name}")
            for phase in ("warmup", "measurement"):
                phase_path = block / f"{phase}.json"
                last_sample, interval = _phase(phase_path, before, processes, process_starts, last_sample, post_sample)
                windows.append(dict(block=index, phase=phase, **interval))
    except (OSError, KeyError, TypeError, IndexError) as error:
        raise ValueError(f"placement: incomplete S2 or placement evidence: {error}") from error
    return dict(passed=True, harness_pid=harness, harness_start_ticks=process_starts[harness],
                admitted_mono_ns=admitted, post_mono_ns=post, windows=windows,
                measurement_windows=len(row.order), background_cpus=list(BACKGROUND),
                reactors=[dict(slot=slot, pid=member["pid"], tid=member["grid_tid"], cpu=slot + 1,
                               process_start_ticks=process_starts[member["pid"]],
                               thread_start_ticks=member["grid_start_ticks"])
                          for slot, member in enumerate(before["members"])])
