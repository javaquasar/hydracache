"""Verify the offline experiment record defined by schema.json."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys


GETS_PER_BLOCK = 12_288


class EvidenceError(ValueError):
    """The evidence is incomplete or internally inconsistent."""


def need(ok, reason):
    if not ok:
        raise EvidenceError(reason)


def validate_shape(value, schema, definitions, where="$"):
    """Read the fixed subset of JSON Schema used by this experiment."""
    if "$ref" in schema:
        return validate_shape(value, definitions[schema["$ref"].split("/")[-1]], definitions, where)
    if "enum" in schema:
        need(any(type(value) is type(x) and value == x for x in schema["enum"]), f"{where}: value")
    kind = schema.get("type")
    types = {"object": dict, "array": list, "integer": int, "string": str, "boolean": bool}
    if kind:
        need(type(value) is types[kind], f"{where}: expected {kind}")
    if kind == "object":
        props = schema["properties"]
        need(set(schema["required"]) <= value.keys() <= props.keys(), f"{where}: fields")
        for key in value:
            validate_shape(value[key], props[key], definitions, f"{where}.{key}")
    elif kind == "array":
        need(schema["minItems"] <= len(value) <= schema.get("maxItems", len(value)), f"{where}: count")
        for index, row in enumerate(value):
            validate_shape(row, schema["items"], definitions, f"{where}[{index}]")
    elif kind == "string":
        need(re.fullmatch(schema["pattern"], value), f"{where}: pattern")
    elif kind == "integer" and "minimum" in schema:
        need(value >= schema["minimum"], f"{where}: minimum")


def unique(rows, key, reason):
    by_key = {}
    for row in rows:
        k = key(row)
        need(k not in by_key, reason)
        by_key[k] = row
    return by_key


def control(rows):
    by_id = unique(rows, lambda r: r["id"], "duplicate control pair")
    captures = unique([r[arm] for r in rows for arm in ("a", "b")], lambda r: r["id"],
                      "reused control arm")
    unique(captures.values(), lambda r: r["evidence_sha256"], "reused control receipt")
    groups = {k: [r for r in rows if r["kind"] == k] for k in ("off_off", "observer")}
    profile = next(iter(captures.values()))["profile"]
    capture_ids, results = set(), []
    for kind, group in groups.items():
        orders = [v["order"] for v in group]
        need(len(group) == 4 and orders.count("ABBABAAB") == orders.count("BAABABBA") == 2,
             "expected four pairs in mirrored order per control")
        for r in sorted(group, key=lambda x: x["id"]):
            a, b = r["a"], r["b"]
            need(a["capture"] == "off" and b["capture"] == ("on" if kind == "observer" else "off"),
                 "mixed capture control")
            need(a["profile"] == b["profile"] and
                 all(a["profile"][k] == v for k, v in profile.items() if k != "plan"),
                 "profiles differ in factors other than capture")
            need(a["measured"] == b["measured"], "measurement denominator changed")
            expected = r["blocks_per_arm"] * GETS_PER_BLOCK
            eligible = all(v["completed"] == v["measured"] == expected and v["failed"] == 0
                           for v in (a, b))
            failed_p99 = sorted(k for k, v in a["p99"].items() if 20 * abs(b["p99"][k] - v) > v)
            ca, cb = (sum(x["cpu"].values()) for x in (a, b))
            rounding = r["blocks_per_arm"] * len(a["cpu"]) * 2
            cpu = ca > rounding and 5 * (cb + rounding) <= 6 * (ca - rounding)
            results.append(dict(id=r["id"], kind=kind, passed=eligible and not failed_p99 and cpu,
                                outcome_ok=eligible, expected_per_arm=expected,
                                failed_p99=failed_p99, cpu_ok=cpu,
                                cpu_a=ca, cpu_b=cb, rounding_ticks=rounding))
            if kind == "observer":
                capture_ids.add(b["id"])
    need(len(by_id) == 8, "pair inventory")
    return results, capture_ids


def union(spans):
    """Duration of the union. Several ready tasks can wait at the same time."""
    covered = 0
    right = None
    for a, b in sorted(spans):
        if right is None or a >= right:
            covered += b - a
            right = b
        elif b > right:
            covered += b - right
            right = b
    return covered


class Window:
    def __init__(self, block):
        self.clocks = unique(block["clocks"], lambda r: r["slot"], "repeated clock slot")
        need(len({c["pid"] for c in self.clocks.values()}) == 3 and
             len({c["instance"] for c in self.clocks.values()}) == 3, "repeated process instance")
        for c in self.clocks.values():
            need(c["offset_lo"] <= c["offset_hi"] and c["first_ns"] <= c["last_ns"], "clock bracket")
            need(c["dropped"] == 0, "capture dropped observations")
        self.points = {s: {} for s in self.clocks}
        self.occurrences = {}

    def point(self, value, slot, kind, identity, *, singleton=True):
        need(value["slot"] == slot, f"{kind}: clock slot changed")
        rigid = self.points[slot]
        stamp, seq = value["ns"], value["seq"]
        clock = self.clocks[slot]
        need(clock["first_ns"] <= stamp <= clock["last_ns"], f"{kind}: outside clock bracket")
        signature = (kind, identity, stamp)
        need(seq not in rigid or rigid[seq] == signature, f"{kind}: duplicated or inconsistent sequence")
        rigid[seq] = signature
        if singleton:
            key = slot, kind, identity
            need(key not in self.occurrences or self.occurrences[key] == seq, f"{kind}: repeated occurrence")
            self.occurrences[key] = seq
        return stamp

    def latency(self, left, right, path):
        if left["slot"] == right["slot"]:
            lo = hi = right["ns"] - left["ns"]
        else:
            a = self.clocks[left["slot"]]
            b = self.clocks[right["slot"]]
            if a["domain"] != b["domain"]:
                return None
            raw = right["ns"] - left["ns"]
            lo = raw + b["offset_lo"] - a["offset_hi"]
            hi = raw + b["offset_hi"] - a["offset_lo"]
        need(hi >= 0, f"{path}: impossible causal order")
        return [max(0, lo), hi]

    def finish(self):
        for slot, points in self.points.items():
            n = self.clocks[slot]["receipt_count"]
            need(len(points) == n and sorted(points) == list(range(1, n + 1)), "point inventory or gap")


def validate_contexts(block, marks):
    paths = unique(block["paths"], lambda r: r["context"], "duplicate ReadIndex context")
    need(any(r["role"] == "owner" for r in paths.values()), "missing owner context")
    unique(paths.values(), lambda r: (r["owner"], r["generation"], r["correlation"]),
           "duplicate owner invocation")
    unique(paths.values(), lambda r: r["order"], "duplicate ReadIndex order")
    acks = unique(block["acks"], lambda r: r["ack_seq"], "duplicate ACK sequence")
    leader, term = block["leader"], block["term"]
    for row in acks.values():
        need(row["leader"] == leader and row["source"] != leader and row["read_term"] == term,
             "ACK role or term mismatch")
        marks.point(row["step"], leader, "decisive ACK", row["ack_seq"])
    for row in paths.values():
        ack = acks.get(row["ack_seq"])
        need(ack is not None, "decisive ACK missing")
        trigger = paths.get(ack["context"])
        need(trigger is not None and trigger["ack_seq"] == ack["ack_seq"], "ACK trigger context mismatch")
        need(trigger["read_term"] == row["read_term"] == term and trigger["order"] >= row["order"] and
             trigger["proof_index"] == ack["proof_index"] and row["proof_index"] <= ack["proof_index"],
             "ACK is foreign to this ReadIndex prefix")
    proof = unique(block["proofs"], lambda r: r["context"], "duplicate proof resumption")
    for row in proof.values():
        path = paths.get(row["context"])
        need(path is not None and row["epoch"] == block["epoch"] and path["owner"] == row["slot"] and
             row["read_term"] == term and row["ack_seq"] == path["ack_seq"] and
             marks.clocks[row["slot"]]["first_ns"] <= row["ready_ns"] <= row["resumed_ns"] <=
             marks.clocks[row["slot"]]["last_ns"], "proof wake context or order")
    return paths, acks, proof


def message_peer(row, paths, acks, leader, term):
    src, dst = row["src"], row["dst"]
    path = paths.get(row["context"])
    need(path is not None and row["term"] == term and src != dst, "message context, route or term")
    kind = row["kind"]
    wanted_wire = 0 if kind == "MsgReadIndex" else term
    need(row["wire_term"] == wanted_wire, "message wire term")
    ack = acks.get(row.get("ack_seq"))
    if kind == "MsgReadIndex":
        need((src, dst) == (path["owner"], leader) and row["route"] == "direct", "initial forward route")
    elif kind == "MsgReadIndexResp":
        need((src, dst) == (leader, path["owner"]) and row["route"] == "queued" and ack is not None and
             ack["ack_seq"] == path["ack_seq"], "response route or decisive ACK")
    elif kind == "MsgHeartbeat":
        need(src == leader, "heartbeat route")
        origin = row.get("heartbeat_origin", "unknown")
        if origin in ("owner_begin", "inbound_forward"):
            need(row["route"] == ("queued" if origin == "inbound_forward" else "direct"),
                 "heartbeat route disagrees with issuer")
    elif kind == "MsgHeartbeatResponse":
        need(dst == leader and row["route"] == "queued", "contextual heartbeat response route")
    need("heartbeat_origin" not in row or kind == "MsgHeartbeat", "heartbeat origin on wrong message")
    if row.get("ack_seq") is not None and kind != "MsgReadIndexResp":
        need(ack is not None and kind == "MsgHeartbeatResponse" and ack["context"] == row["context"]
             and ack["source"] == src and "envelope" in row, "ACK source or trigger mismatch")
    return ack


def task_span(value, marks, slot, role):
    identity = value["task"]
    left = marks.point(value["schedule"], slot, f"{role} schedule", identity)
    right = marks.point(value["poll"], slot, f"{role} first poll", identity)
    need(left <= right, "first poll before schedule")
    return left, right


def messages_waits(row, marks, submit, end):
    slot = row["src"]
    by_task, spans = {}, []
    shared = 0
    for event in row["waits"]:
        ident = event["task"]
        # Shared driver waits can be seen in several paths. They remain descriptive.
        by_task.setdefault(ident, []).append(event)
    for task, records in by_task.items():
        last_poll = submit
        for event in sorted(records, key=lambda x: (x["wake"]["ns"], x["wake"]["seq"])):
            identity = (task, event["association"])
            p, w, r = (marks.point(event[name], slot, name, identity, singleton=False) for name in ("pending", "wake", "poll"))
            need(submit <= last_poll <= p <= w <= r and (end is None or r <= end),
                 "incompatible same-task poll and wake")
            last_poll = r
            if event["association"] == "owned":
                spans.append((w, r))
            else:
                shared += 1
    return spans, shared


def analyze_message(row, marks, ack):
    src, dst, ident = row["src"], row["dst"], row["id"]

    def point(name, slot=src):
        if name in row:
            link = row["batch_task"]["task"] if name in ("enqueue", "dequeue") else ident
            return marks.point(row[name], slot, name, link)
        return None

    ready, sent, submit, http_poll = (point(name) for name in ("ready", "send_start", "http_submit", "http_poll"))
    need(ready <= sent <= submit <= http_poll, "message startup ordering")
    before = ready
    queue = row["route"] == "queued"
    need(all((key in row) == queue for key in ("enqueue", "dequeue", "queue_depth", "batch_task")),
         "unmeasured or misplaced Ready queue")
    durations = {}
    spans = []
    if queue:
        enq, deq = point("enqueue"), point("dequeue")
        scheduled, polled = task_span(row["batch_task"], marks, src, "batch")
        need(ready <= enq <= deq <= scheduled <= polled and row["queue_depth"] <= 64,
             "Ready queue or batch order")
        durations.update(ready_before_enqueue_ns=enq-ready, queued_ns=deq-enq,
                         queue_depth=row["queue_depth"])
        spans.append((scheduled, polled))
        durations.update(batch_first_poll_ns=polled-scheduled)
        before = polled
    spawn, first = task_span(row["peer_task"], marks, src, "peer")
    need(before <= spawn <= first <= sent, "peer task or dispatch order")
    spans.append((spawn, first))
    durations["peer_first_poll_ns"] = first-spawn
    end, writer = point("http_end"), point("writer")
    if writer is not None:
        need(http_poll <= writer and (end is None or writer <= end), "HTTP writer ordering")
    if end is not None:
        need(http_poll <= end, "HTTP ended before poll")
    app_ns = None if end is None else end-submit
    envelope, step = point("envelope",dst), point("step_start",dst)
    need(row["result"] != "received" or envelope is not None, "received message without envelope")
    need(envelope is None or step is None or envelope <= step, "receiver step before envelope")
    need(step is None or envelope is not None, "receiver step without envelope")
    if ack and row["kind"] == "MsgHeartbeatResponse":
        need(envelope is not None and envelope <= ack["step"]["ns"] and
             (step is None or step <= ack["step"]["ns"]), "ACK before received envelope or step")
    if ack and row["kind"] == "MsgReadIndexResp":
        need(ack["step"]["ns"] <= ready, "response prepared before decisive ACK")
    transit = None
    after_poll = None
    after_writer = None
    if envelope is not None:
        transit = marks.latency(row["http_submit"], row["envelope"], "submit to envelope")
        after_poll = marks.latency(row["http_poll"], row["envelope"], "HTTP first poll to envelope")
        if writer is not None:
            after_writer = marks.latency(row["writer"], row["envelope"], "writer to envelope")
    sub_waits, shared_count = messages_waits(row, marks, submit, end)
    # Durations from two clocks or from nested observations cannot be added.
    # An unowned shared driver and the notification order inside a poll are unresolved.
    durations.update(scheduled_ready_ns=union(spans), local_ready_submit_ns=submit-ready,
                     local_application_http_ns=app_ns, http_submit_to_first_poll_ns=http_poll-submit,
                     http_poll_to_writer_ns=None if writer is None else writer-http_poll,
                     http_submit_to_envelope_ns=transit, http_poll_to_envelope_ns=after_poll,
                     http_writer_to_envelope_ns=after_writer,
                     envelope_to_raft_step_ns=None if step is None else step-envelope,
                     http_wake_poll_union_ns=union(sub_waits) if sub_waits else None,
                     shared_waits=shared_count, http_end_recorded=end is not None,
                     uncertainty="missing_clock_bridge" if envelope is not None and transit is None else None)
    if app_ns is not None and sub_waits:
        durations["http_residual_ns"] = app_ns - union(sub_waits)
    return dict(id=ident, kind=row["kind"], context=row["context"], src=src, dst=dst,
                result=row["result"], attempt=row["attempt"], **durations)


def proof_edges(block, paths, acks, proofs, messages, marks):
    """Validate explicitly bound edges and report unresolved optional associations."""
    unresolved = []
    leader = block["leader"]
    for ctx, path in paths.items():
        slot = path["owner"]
        ack = acks[path["ack_seq"]]

        def exact(ident, kind, src, dst):
            candidate = messages.get(ident)
            need(candidate is not None and
                 (candidate["kind"], candidate["context"], candidate["src"], candidate["dst"]) ==
                 (kind, ctx, src, dst) and "envelope" in candidate, "proof message identity disagrees")
            return candidate

        if "forward_msg_id" in path:
            need(slot != leader, "forward link for leader-owned read")
            forward = exact(path["forward_msg_id"], "MsgReadIndex", slot, leader)
            edge = forward.get("step_start", forward["envelope"])
            marks.latency(edge, ack["step"], "accepted forward step to decisive ACK")
            if "step_start" not in forward:
                unresolved.append(dict(context=ctx, edge="forward_step", reason="missing_mark"))
        elif slot != leader:
            unresolved.append(dict(context=ctx, edge="forward_step", reason="no_exact_link"))

        if ctx not in proofs:
            continue
        proof = proofs[ctx]
        if slot == leader:
            need("response_msg_id" not in proof, "HTTP proof response for leader-owned read")
            # H6 timestamps the entry into ACK processing, before draining Ready.
            need(ack["step"]["ns"] <= proof["ready_ns"], "leader proof notification before decisive ACK")
            continue
        if "response_msg_id" not in proof:
            unresolved.append(dict(context=ctx, edge="proof_receive", reason="no_exact_link"))
            continue
        response = exact(proof["response_msg_id"], "MsgReadIndexResp", leader, slot)
        need(response["ack_seq"] == ack["ack_seq"], "response does not carry the decisive ACK")
        earliest = response.get("step_start", response["envelope"])["ns"]
        need(earliest <= proof["ready_ns"], "proof notification before response envelope or step")
        if "step_start" not in response:
            unresolved.append(dict(context=ctx, edge="response_step", reason="missing_mark"))
    return sorted(unresolved, key=lambda x: (x["context"], x["edge"]))


def analyze_block(block):
    marks = Window(block)
    paths, acks, proofs = validate_contexts(block, marks)
    messages = unique(block["messages"], lambda r: r["id"], "duplicate message instance")
    need(sorted(messages) == sorted(block["expected_messages"]), "planned message inventory")
    unique((r for r in messages.values() if "retry_of" in r),
           lambda r: r["retry_of"], "retry branch has several continuations")
    used_ack_messages = set()
    result = []
    for row in sorted(messages.values(), key=lambda r: r["id"]):
        ack = message_peer(row, paths, acks, block["leader"], block["term"])
        if row["kind"] == "MsgHeartbeatResponse" and ack:
            need(ack["ack_seq"] not in used_ack_messages, "ambiguous decisive ACK message")
            used_ack_messages.add(ack["ack_seq"])
        first = messages.get(row.get("retry_of"))
        if row["attempt"] == 1:
            need(first is None and "retry_of" not in row, "unexpected retry")
        else:
            need(first is not None and first["id"] < row["id"] and
                 first["attempt"] + 1 == row["attempt"] and
                 all(first[c] == row[c] for c in ("context","kind","term","src","dst","wire_term")) and
                 first["ready"]["ns"] <= row["ready"]["ns"], "retry identity")
        result.append(analyze_message(row, marks, ack))
    marks.finish()
    unresolved = proof_edges(block, paths, acks, proofs, messages, marks)
    # Optional proof notifications are derived from borrowed H6 witnesses.
    # The synthetic validator cannot certify the proof correctness of a real run.
    return dict(id=block["id"], capture_id=block["capture_id"], message_intervals=result,
                missing_ack_http=sorted(acks.keys()-used_ack_messages),
                unresolved_edges=unresolved,
                advanced_older=sum(r["context"]!=acks[r["ack_seq"]]["context"] for r in paths.values()),
                notify_to_resume_ns={k:v["resumed_ns"]-v["ready_ns"] for k,v in sorted(proofs.items())})


def analyze(data):
    schema = json.loads(Path(__file__).with_name("schema.json").read_text(encoding="utf-8"))
    validate_shape(data, schema, schema["$defs"])
    controls, captures = control(data["controls"])
    blocks = unique(data["blocks"], lambda v: (v["capture_id"], v["id"]), "duplicated block")
    need({k[0] for k in blocks} <= captures, "block is outside observer arm")
    return dict(synthetic=data["synthetic"], qualification=False,
                observer_gate=all(v["passed"] for v in controls), controls=controls,
                blocks=[analyze_block(b) for _, b in sorted(blocks.items())])


def load(raw):
    def pairs(fields):
        obj = {}
        for k, v in fields:
            need(k not in obj, f"duplicate JSON member: {k}")
            obj[k] = v
        return obj

    return json.loads(raw, object_pairs_hook=pairs)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("input", type=Path)
    cli.add_argument("--output", type=Path, required=True)
    opt = cli.parse_args(argv)
    try:
        result = analyze(load(opt.input.read_bytes()))
        with opt.output.open("x", encoding="utf-8", newline="\n") as out:
            json.dump(result, out, sort_keys=True, indent=2)
            out.write("\n")
        return 0 if result["observer_gate"] else 1
    except (OSError, EvidenceError, json.JSONDecodeError) as err:
        print(str(err), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
