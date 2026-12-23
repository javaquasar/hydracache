"""Decode one marked block of the three OD-7 Raft traces.

Keys in per_slot[slot][context] are stage names or EVENT.MESSAGE.PEER.
All timestamps belong to the owning slot. A None value marks a repeated
observation. Absent keys mark unavailable events. Metadata has suffixes such
as .lock_ns or .accepted and uses the same uniqueness rule as its timestamp.
"""
from collections import Counter
import re


_CONTEXT = re.compile(rb"[0-9a-f]{32}")
_ZERO_CONTEXT = b"0" * 32
_TYPES = {
    b"MsgReadIndex",
    b"MsgReadIndexResp",
    b"MsgHeartbeat",
    b"MsgHeartbeatResponse",
}
_LOCAL = {
    b"begin": ("is_leader", "lock_ns", "ready_ns", "flushes", "flush_ns", "outbound"),
    b"read_state": ("elapsed_ns", "index"),
    b"applied": ("elapsed_ns", "index"),
    b"apply_lock": ("lock_ns", "snapshot_ns"),
    b"index_done": ("elapsed_ns",),
    b"index_timeout": ("elapsed_ns",),
    b"index_unavailable": ("elapsed_ns",),
    b"cancel": (),
}
_MESSAGES = {
    b"step": ("accepted", "lock_ns", "step_ns", "ready_ns", "flushes", "flush_ns"),
    b"send_started": (),
    b"send_finished": ("ok", "elapsed_ns"),
    b"send_cancelled": ("elapsed_ns",),
}
_BOOLS = {"is_leader", "accepted", "ok"}
_CHAIN = ("begin", "read_state", "applied", "index_done")
_LOCAL_EVENTS = tuple(name.decode("ascii") for name in _LOCAL)


def _number(field):
    if not field.isdigit():
        raise ValueError("invalid unsigned integer")
    return int(field)


def _values(fields, names):
    if not names and fields == [b""]:
        fields = []
    if len(fields) != len(names):
        raise ValueError("wrong number of event fields")
    result = []
    for field, name in zip(fields, names, strict=True):
        if name in _BOOLS:
            if field not in (b"false", b"true"):
                raise ValueError("invalid event boolean")
            result.append(int(field == b"true"))
        else:
            result.append(_number(field))
    return result


def _scan(data, slot, known):
    records, members, counts = [], set(), Counter()
    for line_no, line in enumerate(data.splitlines(), 1):
        if not line or line.startswith(b"#"):
            counts["blank_or_comment"] += 1
            continue
        fields = line.split(b"\t")
        try:
            if len(fields) < 3 or _CONTEXT.fullmatch(fields[2]) is None:
                raise ValueError("invalid TSV envelope or context")
            stamp, event, context = _number(fields[0]), fields[1], fields[2]
            if event in _MESSAGES:
                if len(fields) < 6 or fields[3] not in _TYPES:
                    raise ValueError("unknown Raft message type or missing endpoints")
                source, target = _number(fields[4]), _number(fields[5])
                if not (0 < source < 2**64 and 0 < target < 2**64 and source != target):
                    raise ValueError("invalid Raft endpoints")
                local, peer = (target, source) if event == b"step" else (source, target)
                if known is not None and local != known:
                    raise ValueError("message disagrees with supplied slot identity")
                members.add(local)
                if len(members) != 1:
                    raise ValueError("conflicting member identities in one slot")
                values = _values(fields[6:], _MESSAGES[event])
                if context != _ZERO_CONTEXT:
                    records.append((context, stamp, event, fields[3], peer, values))
                else:
                    counts["zero_context"] += 1
            elif event in _LOCAL and context != _ZERO_CONTEXT:
                values = _values(fields[3:], _LOCAL[event])
                records.append((context, stamp, event, None, None, values))
            else:
                counts["other." + event.decode("ascii")] += 1
        except ValueError as exc:
            raise ValueError(f"slot {slot}, TSV line {line_no}: {exc}") from exc
    return records, next(iter(members), known), counts


def _insert(stages, key, stamp, names, data, duplicates, slot, context):
    first = stages.get(key)
    values = dict(zip(names, data, strict=True))
    if key not in stages:
        stages[key] = stamp
        stages.update((f"{key}.{name}", value) for name, value in values.items())
        return
    duplicate_key = (slot, context, key)
    if first is not None:
        duplicates[duplicate_key] = [
            {"ns": first, **{name: stages[f"{key}.{name}"] for name in names}}
        ]
    duplicates[duplicate_key].append({"ns": stamp, **values})
    stages[key] = None
    stages.update((f"{key}.{name}", None) for name in names)


def _order(stages, start, end, kind, inversions):
    left, right = stages.get(start), stages.get(end)
    if left is not None and right is not None and left > right:
        inversions[kind] += 1


def _coverage(per_slot, seen, members, duplicates):
    origins, contexts = {}, set()
    kinds = ("MsgReadIndex", "MsgReadIndexResp", "MsgHeartbeat", "MsgHeartbeatResponse")
    per_slot_audit = []
    for slot, (entries, counts) in enumerate(zip(per_slot, seen, strict=True)):
        missing, inversions, peer_marks = Counter(), Counter(), Counter()
        complete, incomplete, origins_here = 0, 0, 0
        for context, stages in entries.items():
            contexts.add(context)
            if any(key in stages for key in _LOCAL_EVENTS):
                if "begin" in stages:
                    if context in origins:
                        raise ValueError("one ReadIndex context begins on multiple slots")
                    origins[context] = slot
                    origins_here += 1
                absent = [key for key in _CHAIN if stages.get(key) is None]
                complete += not absent
                incomplete += bool(absent)
                for key in absent:
                    missing[key] += 1
                for a, b in zip(_CHAIN, _CHAIN[1:]):
                    _order(stages, a, b, f"{a}>{b}", inversions)
            for peer in range(len(per_slot)):
                if peer == slot or members[peer] is None:
                    continue
                _order(stages, "begin", f"send_started.MsgReadIndex.{peer}",
                       "begin>send_started.MsgReadIndex", inversions)
                _order(stages, f"step.MsgReadIndexResp.{peer}", "read_state",
                       "step.MsgReadIndexResp>read_state", inversions)
                _order(stages, f"step.MsgReadIndex.{peer}", f"send_started.MsgReadIndexResp.{peer}",
                       "step.MsgReadIndex>send_started.MsgReadIndexResp", inversions)
                _order(stages, f"step.MsgHeartbeat.{peer}", f"send_started.MsgHeartbeatResponse.{peer}",
                       "step.MsgHeartbeat>send_started.MsgHeartbeatResponse", inversions)
                _order(stages, f"step.MsgHeartbeatResponse.{peer}", f"send_started.MsgReadIndexResp.{peer}",
                       "step.MsgHeartbeatResponse>send_started.MsgReadIndexResp", inversions)
                other = per_slot[peer].get(context, {})
                for kind in kinds:
                    send = f"send_started.{kind}.{peer}"
                    step = f"step.{kind}.{slot}"
                    finished = f"send_finished.{kind}.{peer}"
                    cancelled = f"send_cancelled.{kind}.{peer}"
                    if send in stages and step not in other:
                        peer_marks[f"send_without_step.{kind}"] += 1
                    if f"step.{kind}.{peer}" in stages and f"send_started.{kind}.{slot}" not in other:
                        peer_marks[f"step_without_send.{kind}"] += 1
                    if send in stages and finished not in stages and cancelled not in stages:
                        peer_marks[f"send_without_terminal.{kind}"] += 1
                    if send not in stages and (finished in stages or cancelled in stages):
                        peer_marks[f"terminal_without_send.{kind}"] += 1
                    if finished in stages and cancelled in stages:
                        peer_marks[f"both_terminal_kinds.{kind}"] += 1
                    for end in (finished, cancelled):
                        _order(stages, send, end, f"send_started>{end.rsplit('.', 1)[0]}", inversions)
        per_slot_audit.append(dict(
            slot=slot, contexts=len(entries), origins=origins_here, complete=complete,
            incomplete=incomplete, missing=dict(missing), inversions=dict(inversions),
            unmatched=dict(peer_marks), events=dict(counts),
        ))
    return dict(
        member_ids=members,
        slots=per_slot_audit,
        contexts=len(contexts),
        no_begin_anywhere=len(contexts - origins.keys()),
        repeated=[
            dict(slot=slot, ctx=context, event=event, observations=values)
            for (slot, context, event), values in duplicates.items()
        ],
    )


def decode(raw, *, member_ids=None):
    """Return timestamps and an audit. Slot IDs can be provided if known independently.

    Without member_ids, each slot identity comes from the local endpoint of
    its own trace messages. Peers without a known slot remain unresolved.
    A range can start or end inside a cross-node exchange.
    """
    if len(raw) != 3 or not all(isinstance(item, bytes) for item in raw):
        raise ValueError("expected three byte slices in slot order")
    if member_ids is not None and (len(member_ids) != 3 or any(
        type(item) is not int or not 0 < item < 2**64 for item in member_ids
    )):
        raise ValueError("expected three nonzero Raft member IDs")
    scanned = [
        _scan(data, slot, member_ids[slot] if member_ids is not None else None)
        for slot, data in enumerate(raw)
    ]
    members = [member for _, member, _ in scanned]
    member_to_slot = {member: slot for slot, member in enumerate(members) if member is not None}
    if len(member_to_slot) != sum(member is not None for member in members):
        raise ValueError("a Raft member is present in multiple traces")
    per_slot, duplicates = [{}, {}, {}], {}
    seen = []
    for slot, (records, _, counts) in enumerate(scanned):
        seen.append(counts)
        for ctx, stamp, event, message, peer, values in records:
            name = event.decode("ascii")
            if message is None:
                key, names = name, _LOCAL[event]
            else:
                kind = message.decode("ascii")
                if peer not in member_to_slot:
                    if None not in members:
                        raise ValueError(f"slot {slot}: message names a non-member")
                    counts[f"unresolved_peer.{name}.{kind}"] += 1
                    continue
                key, names = f"{name}.{kind}.{member_to_slot[peer]}", _MESSAGES[event]
            counts[key] += 1
            context = ctx.decode("ascii")
            stages = per_slot[slot].setdefault(context, {})
            _insert(stages, key, stamp, names, values, duplicates, slot, context)
    return per_slot, _coverage(per_slot, seen, members, duplicates)
