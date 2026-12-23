"""Recalculate local OD-7 H2 evidence from the SDK, member traces, and journals.

Exit 0 means the requested scope passed, 1 means evidence contradicted an
invariant, and 2 means the evidence was incomplete. For a matrix rerun use
``python -B scripts/imap/od7_verify_h2.py PATH_TO_RUN``. To supply all three
authority clusters per combination, pass ``--authority-repeat ROOT`` twice.
Each additional root must contain the untouched term-pending, term-ack,
epoch-pending, and epoch-ack case directories from four independent runs.
The separate ordinary-binary replay is documented in
docs/testing/imap/0.75/od7-local-151/README.md.
Pass ``--extension PATH`` to verify the separate stale-prefix and policy
witnesses. With no matrix path, this checks only that additional evidence.
"""

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path, PurePosixPath
import re


CASES = (
    "lanes", "lost-ack", "term-pending", "term-ack", "epoch-pending", "epoch-ack",
    "crash-before-install", "crash-before-flush", "crash-after-ack", "crash-before-reply",
    "crash-reply-other-key", "crash-uncommitted", "crash-committed", "crash-uncommitted-replaced",
    "wait-exits", "crash-backup-after-ack", "apply-delivery-lag", "busy-lane-policy",
)
MEMBERS = frozenset(range(3))
AUTHORITY_CASES = ("term-pending", "term-ack", "epoch-pending", "epoch-ack")
POINT_PLAN = {
    "lanes": {"h2_before_flush": 4, "h2_after_ack": 8, "h2_read_proof": 2, "h2_read_acquired": 10},
    "lost-ack": {"backup_ack_drop_observed": 1},
    "crash-before-install": {"h2_before_install": 1, "child_kill": 1},
    "crash-before-flush": {"h2_before_flush": 1, "child_kill": 1},
    "crash-after-ack": {"h2_after_ack": 1, "child_kill": 1},
    "crash-before-reply": {"h2_before_reply": 1, "child_kill": 1},
    "crash-reply-other-key": {"h2_before_reply": 1, "child_kill": 1},
    "crash-uncommitted": {"h2_exit_uncommitted": 1},
    "crash-uncommitted-replaced": {"h2_exit_uncommitted": 1, "replacement_quorum_before_restart": 1},
    "crash-committed": {"h2_exit_committed": 1},
    "wait-exits": {"h2_read_acquired": 2, "h2_after_ack": 1, "get_cancellation_queue": 1, "put_deadline_queue": 1},
    "crash-backup-after-ack": {"h2_after_ack": 1, "child_kill": 1},
    "apply-delivery-lag": {"h2_after_ack": 1, "commit_delivery_reached": 1},
    "busy-lane-policy": {"h2_read_acquired": 1, "audit_result": 1},
}
for authority_case in AUTHORITY_CASES:
    POINT_PLAN[authority_case] = ({"h2_after_ack": 1, "h2_read_acquired": 1, "lane_queued": 1, "authority_agreed": 1}
                                 if authority_case.endswith("-ack") else {"h2_before_flush": 1, "authority_agreed": 1})
INVOCATION_PREFIX = (
    "h2_owner_pending", "h2_owner_durable", "h2_exact_ack", "h2_proposal_admitted",
    "h2_certificate_found",
)
INVOCATION_PREFIX_STAGES = {*INVOCATION_PREFIX, "h2_owner_flush_start"}
RAFT_PREFIX = {
    "h2_append_entry", "h2_commit_entry", "h2_apply_entry", "h2_exit_uncommitted",
    "h2_exit_committed",
}
INVOCATION_CLOCK = {
    "h2_read_remaining", "h2_read_fenced", "h2_proposal_remaining", "h2_proposal_fenced", "h2_prepare_fenced",
    "h2_ack_remaining",
    "h2_read_proof_remaining",
    "h2_lane_wait_expired",
    "h2_outer_write_expired", "h2_lane_wait_cancelled", "h2_post_ack_cancelled",
    "h2_get_effective_deadline", "h2_write_effective_deadline", "h2_read_lane_remaining", "h2_proposal_lane_remaining",
    "h2_read_index_expired", "h2_get_deadline_expired",
}
GET_DEADLINE_NS = 500_000_000
PUT_DEADLINE_NS = 2_000_000_000
DEADLINE_ANCHORS = {"h2_get_effective_deadline": GET_DEADLINE_NS, "h2_write_effective_deadline": PUT_DEADLINE_NS}
EXPIRED_DEADLINE_STAGES = {"h2_lane_wait_expired", "h2_outer_write_expired", "h2_read_index_expired", "h2_get_deadline_expired"}
PUT_CLOCKS = {stage for stage in INVOCATION_CLOCK if not stage.startswith(("h2_read_", "h2_get_"))
              and stage not in {"h2_lane_wait_expired", "h2_lane_wait_cancelled"}}
HC2_STAGES = {
    "hc2_dispatch", "hc2_dispatch_done", "hc2_reply_enqueued", "hc2_reply_grpc_poll",
    "hc2_read_quorum",
    "value_write_deadline",
    "value_backup_ambiguous",
}
HEX256 = re.compile(r"[0-9a-f]{64}")
TRACE_HEX256 = re.compile(r"\[(?:[0-9a-f]{2}, ){31}[0-9a-f]{2}\]")
READ_CONTEXT = re.compile(r"[0-9a-f]{32}")
RAFT_KINDS = {"EntryNormal", "EntryConfChange", "EntryConfChangeV2"}
CASE_ACCOUNTING_FIELDS = {"case", "points", "client_outcomes", "certified_effects", "verdict"}


class Rejected(ValueError):
    """The sources contradict each other or an H2 invariant."""


class Incomplete(ValueError):
    """The sources have no evidence for a required observation."""


def require(condition, message):
    if not condition:
        raise Rejected(message)


def need(condition, message):
    if not condition:
        raise Incomplete(message)


def single(rows, message, optional=False):
    require(len(rows) <= 1, f"duplicate {message}")
    if not optional:
        need(rows, f"missing {message}")
    return rows[0] if rows else None


def integer(value, label, low=0, high=None):
    require(type(value) is int and value >= low and (high is None or value <= high), label)
    return value


def digest(value):
    if isinstance(value, list):
        require(len(value) == 32, "digest length")
        return bytes(integer(octet, "digest byte", high=255) for octet in value).hex()
    require(isinstance(value, str) and HEX256.fullmatch(value), "invalid SHA-256")
    return value


def trace_digest(value):
    require(TRACE_HEX256.fullmatch(value), "invalid member trace digest")
    return value[1:-1].replace(", ", "")


def strictly_ordered(*clocks):
    return all(left <= right for left, right in zip(clocks, clocks[1:]))


def no_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, f"duplicate JSON key {key}")
        result[key] = value
    return result


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=no_duplicate_keys)


@dataclass(frozen=True, order=True)
class Prefix:
    partition: int
    epoch: int
    version: int
    digest: str

    @classmethod
    def from_trace(cls, fields):
        partition, epoch, version, checksum = fields
        return cls(integer(int(partition), "partition", high=270),
                   integer(int(epoch), "epoch", low=1),
                   integer(int(version), "version", low=1), trace_digest(checksum))

    @classmethod
    def from_json(cls, row):
        return cls(integer(row["partition"], "partition", high=270),
                   integer(row["epoch"], "epoch", low=1),
                   integer(row["version"], "version", low=1), digest(row["digest"]))


@dataclass(frozen=True, order=True)
class Position:
    term: int
    index: int

    @classmethod
    def from_json(cls, row):
        return cls(integer(row["term"], "Raft entry term", low=1),
                   integer(row["index"], "Raft entry index", low=1))


@dataclass(frozen=True)
class Trace:
    node: int
    before_restart: bool
    line: int
    stamp: int
    stage: str
    session: int | None = None
    prefix: Prefix | None = None
    position: Position | None = None
    raft_node: int | None = None
    kind: str | None = None
    empty: bool | None = None
    remaining: int | None = None
    wire_id: str | None = None
    request: str | None = None
    target: int | None = None
    held_entry: bool | None = None
    delivered_commit: int | None = None
    protocol_generation: int | None = None
    sample_mono_ns: int | None = None
    proof_context: str | None = None


def trace_row(node, before_restart, line, fields):
    stamp, stage, context, *payload = fields
    if stage == "index_done":
        require(READ_CONTEXT.fullmatch(context) and context != "0" * 32, "invalid completed ReadIndex context")
        return Trace(node, before_restart, line, integer(int(stamp), "trace clock", low=1), stage, proof_context=context)
    if not stage.startswith("h2_") and stage not in HC2_STAGES:
        return None
    require(context == "0" * 32, f"unexpected diagnostic trace context for {stage}")
    base = (node, before_restart, line, integer(int(stamp), "trace clock", low=1), stage)
    if stage in RAFT_PREFIX or stage == "h2_raft_append":
        raft_node = None
        if stage == "h2_raft_append":
            raft_node = integer(int(payload.pop(0)), "Raft append member", low=1)
        require(len(payload) == 6, f"{stage}: prefix entry tuple")
        prefix = Prefix.from_trace(payload[:4])
        return Trace(*base, prefix=prefix, raft_node=raft_node, position=Position.from_json({
            "term": int(payload[4]), "index": int(payload[5]),
        }))
    if stage == "h2_raft_committed":
        raft_node, term, index, kind, empty = payload
        require(kind in RAFT_KINDS and empty in {"true", "false"}, "committed Raft entry type")
        return Trace(*base, position=Position.from_json({"term": int(term), "index": int(index)}),
                     raft_node=integer(int(raft_node), "Raft member ID", low=1),
                     kind=kind, empty=empty == "true")
    if stage in {"h2_backup_durable", "h2_backup_flush_start"}:
        return Trace(*base, prefix=Prefix.from_trace(payload))
    if stage == "h2_backup_receipt":
        require(len(payload) == 6, "backup durability receipt fields")
        return Trace(*base, prefix=Prefix.from_trace(payload[:4]), wire_id=payload[4], request=trace_digest(payload[5]))
    if stage == "h2_commit_delivery_held":
        leader, receiver, term, index = map(int, payload[:4])
        commit, held = None, None
        if len(payload) > 4:
            raw_commit, raw_held = payload[4:]
            commit = integer(int(raw_commit), "delivery message commit index")
            require(raw_held in {"true", "false"}, "delivery message exact entry flag")
            held = raw_held == "true"
        return Trace(*base, position=Position.from_json({"term": term, "index": index}),
                     raft_node=integer(leader, "delivery leader ID", low=1), target=integer(receiver, "receiver ID", low=1),
                     held_entry=held, delivered_commit=commit)
    if stage == "h2_commit_delivery_timeout":
        term, index = map(int, payload)
        return Trace(*base, position=Position.from_json({"term": term, "index": index}))
    if stage == "h2_stream_handshake":
        session, correlation, generation = map(int, payload)
        require(correlation == 1, "unexpected HC/2 handshake correlation")
        return Trace(*base, session=integer(session, "handshake session", low=1),
                     protocol_generation=integer(generation, "negotiated HC/2 protocol generation", low=1))
    session, correlation, *data = payload
    require(int(correlation) == 2, f"{stage}: wrong HC/2 correlation")
    prefix = Prefix.from_trace(data) if stage in INVOCATION_PREFIX_STAGES else None
    remaining = None
    sampled = None
    proof_context = None
    if stage == "h2_get_read_index_context":
        proof_context, = data
        require(READ_CONTEXT.fullmatch(proof_context) and proof_context != "0" * 32, "invalid GET ReadIndex context")
    if stage in INVOCATION_CLOCK or (stage == "h2_read_lookup" and any(data)):
        require(len(data) in {1, 2}, f"{stage}: invalid deadline sample")
        remaining = integer(int(data[0]), "remaining deadline")
        if len(data) == 2:
            sampled = integer(int(data[1]), "monotonic deadline observation")
    elif stage == "h2_extension_journal_prefix_refused":
        require(len(data) in {9, 10}, "invalid stale-prefix deadline fields")
        remaining = integer(int(data[5]), "remaining prefix-refusal deadline")
        if len(data) == 10:
            sampled = integer(int(data[-1]), "monotonic prefix-refusal observation")
    return Trace(*base, session=integer(int(session), "session", low=100), prefix=prefix,
                 remaining=remaining, sample_mono_ns=sampled, proof_context=proof_context)


def load_traces(case_dir):
    rows = []
    completed_reads = set()
    for node in sorted(MEMBERS):
        for before in (True, False):
            infix = "-before-restart" if before else ""
            path = case_dir / f"member-{node}{infix}.tsv"
            if before and not path.is_file():
                continue
            text = path.read_text(encoding="utf-8")
            need(text and text.endswith("\n"), f"empty or truncated trace {path.name}")
            begun, applied = set(), set()
            for line, row in enumerate(text.splitlines(), 1):
                try:
                    fields = row.split("\t")
                    if fields[1] in {"begin", "applied"}:
                        context = fields[2]
                        require(READ_CONTEXT.fullmatch(context) and context != "0" * 32, "invalid ReadIndex context")
                        (begun if fields[1] == "begin" else applied).add(context)
                    parsed = trace_row(node, before, line, fields)
                except (ValueError, IndexError) as error:
                    raise Rejected(f"{path.name}:{line}: {error}") from error
                if parsed is not None:
                    rows.append(parsed)
            completed_reads.update(begun & applied)
    return rows, frozenset(completed_reads)


def raft_node_id(node_name):
    # Match the grid host's stable_nonzero_hash for the physical member name.
    value = 0xcbf29ce484222325
    for octet in node_name.encode("utf-8"):
        value = ((value ^ octet) * 0x100000001b3) & ((1 << 64) - 1)
    return max(1, value)


def verify_monotonic_deadlines(rows):
    strict = any(row.sample_mono_ns is not None or row.stage in DEADLINE_ANCHORS for row in rows)
    by_session = defaultdict(list)
    for row in rows:
        if row.session is not None:
            by_session[row.session].append(row)
    if not strict:
        verify_archived_deadline_observations(by_session)
        return {"status": "legacy", "reason": "no same-process monotonic original deadline anchors"}
    proof_count = 0
    sessions = 0
    for session, invocation in by_session.items():
        samples = [row for row in invocation if row.remaining is not None or row.stage == "h2_read_lookup"]
        if not samples:
            continue
        sessions += 1
        anchor = single([row for row in samples if row.stage in DEADLINE_ANCHORS], f"original deadline anchor for session {session}")
        need(all(row.sample_mono_ns is not None and row.remaining is not None for row in samples),
             f"missing monotonic deadline sample for session {session}")
        require(0 < anchor.remaining <= DEADLINE_ANCHORS[anchor.stage], f"original {anchor.stage} exceeds its deadline cap")
        deadline = anchor.sample_mono_ns + anchor.remaining
        ordered = sorted(samples, key=lambda row: row.line)
        require(ordered[0] == anchor and len({row.stage for row in ordered}) == len(ordered)
                and len({(row.node, row.before_restart) for row in ordered}) == 1,
                f"mixed process incarnation or order in deadline samples for session {session}")
        require(strictly_ordered(*(row.sample_mono_ns for row in ordered)), f"nonmonotonic time samples for session {session}")
        for row in ordered:
            require(row.remaining == max(0, deadline - row.sample_mono_ns),
                    f"{row.stage} does not match the original monotonic deadline for session {session}")
            if row.stage in EXPIRED_DEADLINE_STAGES:
                require(row.remaining == 0, f"{row.stage} reported an expired deadline that was still live for session {session}")
        if any(row.stage == "h2_read_lookup" for row in ordered):
            require(anchor.stage == "h2_get_effective_deadline", f"GET lookup used a PUT deadline for session {session}")
            guard = single([row for row in ordered if row.stage == "h2_read_lane_remaining"], f"GET lane deadline for session {session}")
            lookup = single([row for row in ordered if row.stage == "h2_read_lookup"], f"deadline at lookup for session {session}")
            require(guard.line < lookup.line and 0 < lookup.remaining <= guard.remaining,
                    f"GET looked up a value after losing its original deadline for session {session}")
        if any(row.stage == "h2_proposal_remaining" for row in ordered):
            require(anchor.stage == "h2_write_effective_deadline", f"PUT proposal used a GET deadline for session {session}")
            if any(row.stage in {"h2_lane_wait_expired", "h2_outer_write_expired"} for row in ordered):
                require(not any(row.stage == "h2_proposal_fenced" for row in ordered),
                        "unexpected h2_proposal_fenced on the expired PUT")
            later = [row for row in invocation if row.stage in {"h2_proposal_admitted", "h2_proposal_fenced"}]
            for decision in later:
                guard = single([row for row in ordered if row.stage == "h2_proposal_lane_remaining"],
                               f"owner proposal lane deadline for session {session}")
                require(guard.line < decision.line and guard.remaining > 0,
                        f"owner proposal decision preceded lane entry or exceeded its original deadline for session {session}")
        for stage in ("h2_read_remaining", "h2_proposal_remaining"):
            before = [row for row in ordered if row.stage == stage]
            after = [row for row in ordered if row.stage in {"h2_read_lane_remaining", "h2_proposal_lane_remaining",
                                                           "h2_lane_wait_expired", "h2_lane_wait_cancelled", "h2_outer_write_expired"}]
            queued = [row for row in invocation if row.stage == "h2_lane_pending"]
            if before and after and queued:
                require(before[0].line < queued[0].line < after[0].line and before[0].sample_mono_ns < after[0].sample_mono_ns,
                        f"deadline samples do not enclose actual lane queueing for session {session}")
        proof_count += len(samples)
    need(proof_count > 0, "no monotonic deadline samples")
    return {"status": "verified", "sessions": sessions, "samples": proof_count}


def verify_archived_deadline_observations(by_session):
    for session, invocation in by_session.items():
        samples = [row for row in invocation if row.remaining is not None]
        if not samples:
            continue
        cap = PUT_DEADLINE_NS if any(row.stage in PUT_CLOCKS for row in samples) else GET_DEADLINE_NS
        require(all(0 <= row.remaining <= cap for row in samples),
                f"archived deadline observation exceeds the invocation cap for session {session}")
        positive = [row for row in samples if row.remaining > 0]
        if positive:
            initial = positive[0]
            require(all((row.node, row.before_restart) == (initial.node, initial.before_restart) for row in samples),
                    f"archived deadline observations mix process incarnations for session {session}")
            # Match the existing same-process GET trace sanity check. These
            # wall-clock observations cannot establish exact deadline identity.
            require(all(abs(row.stamp + row.remaining - initial.stamp - initial.remaining) <= 1_000_000 for row in positive),
                    f"archived deadline observations disagree within the owner for session {session}")


def verify_get_contexts(rows, strict):
    claims = defaultdict(list)
    done = defaultdict(list)
    quorum = {}
    invocations = defaultdict(list)
    for row in rows:
        if row.stage == "index_done":
            done[row.node, row.before_restart, row.proof_context].append(row)
        elif row.stage == "h2_get_read_index_context":
            claims[row.session].append(row)
        elif row.stage == "hc2_read_quorum":
            require(row.session not in quorum, f"duplicate ReadIndex proof receipt for {row.session}")
            quorum[row.session] = row
        elif row.stage == "hc2_dispatch":
            invocations[row.session].append(row)
    if not strict and not claims:
        return {}
    need(quorum.keys() <= claims.keys(), "missing exact ReadIndex context associations for GET quorum proofs")
    require(claims.keys() == quorum.keys(), "a GET context assertion lacks its own quorum proof")
    verified = {}
    for session, quorate in quorum.items():
        claim = single(claims[session], f"GET ReadIndex context for session {session}")
        completed = single(done[claim.node, claim.before_restart, claim.proof_context], f"completed ReadIndex for session {session}")
        started = single(invocations[session], f"GET dispatch for associated ReadIndex session {session}")
        require((claim.node, claim.before_restart) == (quorate.node, quorate.before_restart) == (started.node, started.before_restart)
                and started.line < completed.line < min(claim.line, quorate.line) and claim.proof_context not in verified.values(),
                "GET proof context belongs to a different process incarnation or another SDK trial")
        verified[session] = claim.proof_context
    return verified


@dataclass(frozen=True)
class Attempt:
    session: int
    operation_id: str
    partition: int
    epoch: int
    key: str
    value: str
    start: int
    reply: int
    success: bool
    error: str | None
    retry: str | None

    @property
    def identity(self):
        # The public W10e idempotency key includes its requested epoch.
        return self.epoch, self.operation_id

    @property
    def wire_id(self):
        return f"w10e:{self.epoch}:od7-h2-{self.operation_id}"


def journal_attempts(events):
    starts = {}
    results = {}
    for event in events:
        if event["event"] not in {"put_start", "put_result"}:
            continue
        session = integer(event["session"], "SDK session", low=100)
        target = starts if event["event"] == "put_start" else results
        require(session not in target, f"duplicate {event['event']} for session {session}")
        target[session] = event
    need(starts and starts.keys() == results.keys(), "missing SDK PUT trial or terminal result")
    attempts = {}
    for session, start in starts.items():
        end = results[session]
        need("correlation" in end, f"missing SDK result correlation for {session}")
        require(integer(end["correlation"], "SDK result correlation") == 2, f"wrong SDK result correlation for {session}")
        require(type(end["success"]) is bool, "SDK applied state")
        if end["success"]:
            require(end["error"] is None and end["retry"] is None, "success with SDK error")
        else:
            require(isinstance(end["error"], str) and end["error"]
                    and isinstance(end["retry"], str) and end["retry"], "unrecorded SDK error or retry")
        operation = start["operation_id"]
        require(isinstance(operation, str) and operation, "SDK operation ID")
        attempt = Attempt(session, operation, integer(start["partition"], "SDK partition", high=270),
                          integer(start["epoch"], "SDK epoch", low=1), digest(start["key"]),
                          digest(start["value"]), integer(start["unix_ns"], "start clock", low=1),
                          integer(end["unix_ns"], "reply clock", low=1), end["success"],
                          end["error"], end["retry"])
        require(attempt.start < attempt.reply, f"SDK attempt {session}: reversed call interval")
        attempts[session] = attempt
    return attempts


@dataclass(frozen=True)
class Entry:
    position: Position
    kind: str
    empty: bool
    sha256: str
    prefix: Prefix | None
    previous: str | None

    @classmethod
    def from_json(cls, row):
        require(row["kind"] in RAFT_KINDS and type(row["empty"]) is bool, "durable Raft entry type")
        raw = row["prefix"]
        if raw is not None:
            require(row["kind"] == "EntryNormal" and not row["empty"], "non-command Raft prefix")
        entry = cls(Position.from_json(row["position"]), row["kind"], row["empty"],
                    digest(row["sha256"]), None if raw is None else Prefix.from_json(raw),
                    None if raw is None else digest(raw["previous"]))
        if entry.empty:
            require(entry.sha256 == hashlib.sha256(b"").hexdigest(), "corrupt empty Raft payload hash")
        if entry.prefix is not None:
            require(entry.sha256 == prefix_command_hash(entry.prefix, entry.previous),
                    f"corrupt Raft command payload at {entry.position}")
        return entry


def prefix_command_hash(prefix, previous):
    # Match the field order in PartitionValuePrefix and the metadata envelope.
    body = {"partition": prefix.partition, "epoch": prefix.epoch, "version": prefix.version,
            "previous": list(bytes.fromhex(previous)), "digest": list(bytes.fromhex(prefix.digest))}
    debug_hex = ", ".join(f"{byte:02x}" for byte in body["digest"])
    command = f"v1|w10c-prefix-{prefix.partition}-[{debug_hex}]|w10c-prefix|"
    return hashlib.sha256((command + json.dumps(body, separators=(",", ":"))).encode("ascii")).hexdigest()


def verify_commit_voters(claims, raw, expected, description):
    actual = {(row.raft_node, row.position, row.kind, row.empty) for row in raw}
    need({node for node, *_ in actual} == expected, f"missing exact commit trace for {description}")
    declared = set()
    for row in claims:
        require(row["kind"] in RAFT_KINDS and type(row["empty"]) is bool, f"invalid voter entry type for {description}")
        declared.add((integer(row["raft_node"], "voter ID", low=1), Position.from_json(row["position"]),
                      row["kind"], row["empty"]))
    require(len(claims) == len(declared) == len(expected) and declared == actual,
            f"declared voters or exact committed entries disagree with raw traces for {description}")


@dataclass(frozen=True)
class DurableRaft:
    node: int
    term: int
    committed: int
    applied: int
    entries: dict[int, Entry]

    @classmethod
    def from_json(cls, raw):
        node = integer(raw["node"], "durable Raft node slot", high=2)
        term = integer(raw["term"], "durable hard-state term", low=1)
        committed = integer(raw["committed"], "durable commit index")
        applied = integer(raw["applied"], "durable apply index", high=committed)
        entries = {}
        for item in raw["entries"]:
            entry = Entry.from_json(item)
            index = entry.position.index
            require(index not in entries, f"duplicate journal index {index} on Raft member {node}")
            require(entry.position.term <= term, f"entry at {index} exceeds hard-state term")
            entries[index] = entry
        need(entries, f"empty durable journal on Raft member {node}")
        # Unrelated later entries are outside the fixture's journal export.
        return cls(node, term, committed, applied, entries)


@dataclass(frozen=True)
class Effect:
    prefix: Prefix
    position: Position
    origin: Attempt
    owner: int
    backup: int
    owner_apply: Trace
    member_apply: dict[int, Trace]


class Case:
    def __init__(self, path):
        self.name = path.name
        data = read_json(path / "process-verdict.json")
        require(data["seed"] == 75007 and data["qualification"] is False, "diagnostic run identity")
        missing = CASE_ACCOUNTING_FIELDS - data.keys()
        need(not missing, f"missing required case accounting fields: {', '.join(sorted(missing))}")
        self.producer_error = data.get("error")
        self.point_accounting = data["points"]
        need(self.point_accounting is not None, "missing planned and reached point inventory")
        self.raw = data
        self.events = defaultdict(list)
        self.sdk_starts = {}
        for event in data["events"]:
            self.events[event["event"]].append(event)
            if event["event"] == "put_start":
                self.sdk_starts[event["session"]] = event
        self.attempts = journal_attempts(data["events"])
        self.cluster = self.event("cluster")
        self.pids = self.cluster["pids"]
        require(len(self.pids) == len(set(self.pids)) == 3, "need three distinct process IDs")
        require(all(type(pid) is int and pid > 0 for pid in self.pids), "invalid process ID")
        members = self.cluster.get("members")
        need(members, "missing physical member roster")
        self.names = {row["slot"]: row["node_id"] for row in members}
        require(len(members) == 3 and self.names.keys() == MEMBERS and len(set(self.names.values())) == 3
                and all(row["pid"] == self.pids[row["slot"]] and isinstance(row["node_id"], str)
                        and row["node_id"] for row in members), "member slot/name/PID map")
        voter_views = self.event("voters")["detail"]
        require(len(voter_views) == 3 and all(view == voter_views[0] for view in voter_views),
                "three consistent voter views")
        self.voters = set(voter_views[0])
        require(len(voter_views[0]) == len(self.voters) == 3
                and all(type(node) is int and node > 0 for node in self.voters), "three distinct voters")
        self.rows, self.read_contexts = load_traces(path)
        need(self.read_contexts, "missing completed ReadIndex contexts in the member traces")
        self.observed_stages = {row.stage for row in self.rows}
        self.sessions = defaultdict(lambda: defaultdict(list))
        self.prefixes = defaultdict(lambda: defaultdict(list))
        self.raft_commit = defaultdict(list)
        self.member_ids = defaultdict(set)
        for row in self.rows:
            if row.session is not None:
                self.sessions[row.session][row.stage].append(row)
            if row.prefix is not None:
                self.prefixes[row.prefix][row.stage].append(row)
            if row.stage == "h2_raft_committed":
                self.raft_commit[(row.node, row.before_restart, row.position)].append(row)
                self.member_ids[row.node].add(row.raft_node)
        need(set(self.member_ids) == MEMBERS, "missing command-level Raft commit trace on a voter")
        require(all(len(ids) == 1 for ids in self.member_ids.values())
                and set.union(*self.member_ids.values()) == self.voters, "trace/voter identity mismatch")
        require(all(self.member_ids[slot] == {raft_node_id(name)} for slot, name in self.names.items())
                and self.cluster["authority"]["node_id"] in self.names.values(), "physical member name does not match the trace/voter roster")
        need("h2_gate_timeout" not in self.observed_stages, "diagnostic barrier expired before observation")
        self.raft_members = self.event("raft_members")
        mapping = self.raft_members["detail"]
        require(len(mapping) == 3 and {row["slot"] for row in mapping} == MEMBERS, "three distinct Raft member slots")
        for member in mapping:
            slot = member["slot"]
            require(self.member_ids[slot] == {member["raft_node"]} and self.names[slot] == member["node_id"]
                    and member["generation"] >= 1, "Raft member/slot/incarnation mismatch")
        self.connections = self.index_events("sdk_connection", "session")
        self.verify_attempt_traces()
        self.deadlines = verify_monotonic_deadlines(self.rows)
        self.get_contexts = verify_get_contexts(self.rows, self.deadlines["status"] == "verified")

    def event(self, name, optional=False):
        return single(self.events[name], name, optional=optional)

    def stage(self, session, name, optional=False):
        return single(self.sessions[session][name], f"{name} on session {session}", optional=optional)

    def index_events(self, name, *keys):
        result = {}
        for event in self.events[name]:
            data = event.get("detail", event)
            key = tuple(data[key] for key in keys) if len(keys) != 1 else data[keys[0]]
            require(key not in result, f"duplicate {name} for {key}")
            result[key] = event
        return result

    def leader_at(self, term):
        observations = [self.cluster["authority"]]
        observations.extend(row["detail"]["after"] for row in self.events["authority_fenced"])
        observations.extend(row["detail"]["authority"] for row in self.events["child_reopened"])
        observations.extend(row["detail"]["authority"] for row in self.events["replacement_quorum_before_restart"])
        leaders = {view["node_id"] for view in observations if view["term"] == term}
        need(leaders, f"no agreed leader observation for Raft term {term}")
        require(len(leaders) == 1, f"multiple leaders for Raft term {term}")
        leader, = leaders
        return single([slot for slot, name in self.names.items() if name == leader], "leader member slot")

    def verify_attempt_traces(self):
        # Delete and CAS also visit the write entry point. The busy-lane
        # scenario accounts for those invocations in its own SDK ledger.
        put_stages = INVOCATION_PREFIX_STAGES | (PUT_CLOCKS - {"h2_write_effective_deadline"})
        for session, stages in self.sessions.items():
            if set(stages) & put_stages:
                need(session in self.attempts, f"owner write trace without SDK PUT session {session}")
        ordinal = Counter()
        for attempt in sorted(self.attempts.values(), key=lambda value: value.start):
            dispatch = self.stage(attempt.session, "hc2_dispatch")
            require(attempt.start <= dispatch.stamp <= attempt.reply, f"dispatch outside SDK attempt {attempt.session}")
            evidence = self.sdk_starts[attempt.session]
            ordinal[attempt.identity] += 1
            fields = {"correlation", "wire_id", "owner", "backup"}
            need(fields <= evidence.keys(), f"missing SDK wire identity fields for {attempt.session}")
            require(integer(evidence["correlation"], "PUT correlation") == 2 and evidence["wire_id"] == attempt.wire_id
                    and integer(evidence["owner"], "PUT owner slot", high=2) == dispatch.node
                    and integer(evidence["backup"], "PUT backup slot", high=2) != dispatch.node,
                    f"SDK wire identity or member routing mismatch for {attempt.session}")
            need("attempt" in evidence, f"missing SDK trial ordinal for {attempt.session}")
            require(integer(evidence["attempt"], "PUT trial ordinal", low=1) == ordinal[attempt.identity],
                    f"SDK trial ordinal mismatch for {attempt.session}")
            self.verify_connection(attempt.session, dispatch.node, attempt.start)
            for stage in INVOCATION_PREFIX_STAGES:
                row = self.stage(attempt.session, stage, optional=True)
                if row is not None:
                    require((row.node, row.before_restart) == (dispatch.node, dispatch.before_restart)
                            and dispatch.stamp <= row.stamp <= attempt.reply,
                            f"mixed execution or process incarnation in {stage} for {attempt.session}")
                    require((row.prefix.partition, row.prefix.epoch) == (attempt.partition, attempt.epoch),
                            f"partition/epoch mismatch for {attempt.session}")
            if attempt.success:
                enqueued = self.stage(attempt.session, "hc2_reply_enqueued")
                emitted = self.stage(attempt.session, "hc2_reply_grpc_poll")
                require(enqueued.node == emitted.node == dispatch.node
                        and strictly_ordered(dispatch.stamp, enqueued.stamp, emitted.stamp, attempt.reply),
                        f"HC/2 reply outside SDK attempt {attempt.session}")
        for attempt in self.attempts.values():
            admission = self.stage(attempt.session, "h2_proposal_admitted", optional=True)
            if admission is not None:
                ack = self.stage(attempt.session, "h2_exact_ack")
                require(ack.prefix == admission.prefix and ack.line < admission.line,
                        f"owner proposal admission preceded exact ACK for {attempt.session}")

    def verify_exact_ack(self, attempt, prefix):
        pending, durable, ack = (self.stage(attempt.session, name) for name in INVOCATION_PREFIX[:3])
        require(pending.prefix == durable.prefix == ack.prefix == prefix,
                f"mixed prefix in PUT durability chain {attempt.session}")
        require(strictly_ordered(pending.stamp, durable.stamp, ack.stamp),
                f"durability/ACK clocks at session {attempt.session}")
        flush = self.stage(attempt.session, "h2_owner_flush_start")
        require(flush.prefix == prefix and flush.node == durable.node and pending.line < flush.line < durable.line,
                f"owner physical flush interval does not match pending mutation for {attempt.session}")
        receipts = self.prefixes[prefix]["h2_backup_durable"]
        matching = [row for row in receipts if row.node != pending.node and row.stamp <= ack.stamp]
        need(matching, f"no distinct durable backup for exact ACK on session {attempt.session}")
        require(len({row.node for row in matching}) == 1, f"ambiguous backup for session {attempt.session}")
        backup = matching[0].node
        starts = self.prefixes[prefix]["h2_backup_flush_start"]
        for receipt in matching:
            need(any(start.node == receipt.node and start.before_restart == receipt.before_restart
                     and start.line < receipt.line for start in starts),
                 f"backup physical flush start is missing for {attempt.session}")
        if self.raft_members is not None:
            require(self.sdk_starts[attempt.session]["backup"] == backup, "owner called an unexpected backup")
            receipts = [row for row in self.prefixes[prefix]["h2_backup_receipt"] if row.stamp <= ack.stamp]
            need(receipts, f"missing durable backup identity receipt before exact ACK on {attempt.session}")
            require(all(row.node == backup and row.wire_id == attempt.wire_id for row in receipts)
                    and len({row.request for row in receipts}) == 1, f"backup receipt belongs to a different PUT {attempt.session}")
        # An exact redelivery may reuse the already-durable, identical image.
        for receipt in matching:
            if receipt.stamp < durable.stamp:
                earlier = [old for old in self.attempts.values() if old.reply <= attempt.start
                           and (old.identity, old.key, old.value) == (attempt.identity, attempt.key, attempt.value)]
                need(any((old_durable := self.stage(old.session, "h2_owner_durable", optional=True))
                         and old_durable.prefix == prefix
                         and old_durable.stamp <= receipt.stamp <= old.reply for old in earlier),
                     f"backup receipt belongs to a different attempt for {attempt.session}")
        return backup

    def verify_effects(self):
        effects = {}
        for prefix, rows in self.prefixes.items():
            if not (rows["h2_commit_entry"] or rows["h2_apply_entry"]):
                continue
            applied = rows["h2_apply_entry"]
            committed = rows["h2_commit_entry"]
            need({row.node for row in applied} == MEMBERS, f"missing voter application for {prefix}")
            require(len(applied) == 3, f"duplicate application for {prefix}")
            positions = {row.position for row in applied + committed}
            require(len(positions) == 1, f"changed Raft term/index for {prefix}")
            position, = positions
            require(position.index not in {effect.position.index for effect in effects.values()},
                    f"two prefix commands applied at index {position.index}")
            for row in applied:
                commit = single([c for c in committed if c.node == row.node
                                 and c.before_restart == row.before_restart], f"prefix commit {prefix} on voter {row.node}")
                raw = single(self.raft_commit[(row.node, row.before_restart, position)],
                             f"underlying Raft commit {position} on voter {row.node}")
                require(raw.kind == "EntryNormal" and raw.empty is False and raw.line < commit.line < row.line,
                        f"application lacks matching committed command at {position} on voter {row.node}")
            installed = rows["h2_owner_pending"]
            need(installed, f"missing originating SDK invocation for {prefix}")
            candidates = [self.attempts[row.session] for row in installed]
            require(len({(a.identity, a.key, a.value) for a in candidates}) == 1,
                    f"mixed attempts claim the same mutation prefix {prefix}")
            first_commit = min(row.stamp for row in committed)
            admission = single(rows["h2_proposal_admitted"], f"owner proposal admission {prefix}", optional=True)
            exits = [row for row in rows["h2_exit_uncommitted"] if row.position == position]
            if admission is not None:
                origin = self.attempts[admission.session]
            else:
                cut = single(exits, f"accepted proposal or exact durable append {prefix}")
                proposals = [a for a in candidates if a.start <= cut.stamp <= a.reply]
                origin = single(proposals, f"originating request at durable append {position}")
            owner = self.stage(origin.session, "hc2_dispatch").node
            owner_apply = single([row for row in applied if row.node == owner], f"owner application {prefix}")
            backup = self.verify_exact_ack(origin, prefix)
            exact = self.stage(origin.session, "h2_exact_ack")
            require(exact.stamp <= first_commit,
                    f"prefix committed before exact ACK for {origin.session}")
            if self.raft_members is not None:
                appends = [row for row in rows["h2_raft_append"] if row.position == position]
                leader = self.leader_at(position.term)
                need(any(row.node == leader and row.stamp <= first_commit for row in appends),
                     f"no command-level durable append on the leader for {prefix}/{position}")
                require(all(row.raft_node in self.member_ids[row.node] and exact.stamp <= row.stamp for row in appends),
                        f"durable append attribution or order for {prefix}/{position}")
                require({row.position for row in rows["h2_raft_append"]} <= {position} | {
                    row.position for row in rows["h2_exit_uncommitted"]}, f"unexplained additional Raft command for {prefix}")
            effect = Effect(prefix, position, origin, owner, backup, owner_apply, {row.node: row for row in applied})
            for previous in effects.values():
                require(previous.origin.identity != origin.identity,
                        f"duplicate certified effect for mutation {origin.identity}")
                require((previous.prefix.partition, previous.prefix.version) != (prefix.partition, prefix.version),
                        f"two certified digests at partition/version {prefix.partition}/{prefix.version}")
            effects[prefix] = effect

        need(effects, "no reconstructed certified effects")
        by_identity = {effect.origin.identity: effect for effect in effects.values()}
        for attempt in self.attempts.values():
            if not attempt.success:
                continue
            effect = by_identity.get(attempt.identity)
            need(effect is not None, f"confirmed SDK ID {attempt.identity} is missing from certified history")
            require((attempt.partition, attempt.key, attempt.value) ==
                    (effect.prefix.partition, effect.origin.key, effect.origin.value),
                    f"confirmed SDK trial does not match effect for {attempt.identity}")
            emitted = self.stage(attempt.session, "hc2_reply_grpc_poll")
            enqueued = self.stage(attempt.session, "hc2_reply_enqueued")
            if effect.origin.session == attempt.session:
                found = self.stage(attempt.session, "h2_certificate_found")
                admission = self.stage(attempt.session, "h2_proposal_admitted")
                stages = (admission, effect.owner_apply, found, enqueued, emitted)
                require(found.prefix == effect.prefix
                        and {(row.node, row.before_restart) for row in stages} == {(effect.owner, found.before_restart)}
                        and max(admission.line, effect.owner_apply.line) < found.line < enqueued.line < emitted.line,
                        f"owner did not discover the admitted and applied certificate before queuing the SDK response {attempt.session}")
            else:
                apply = effect.member_apply[enqueued.node]
                require(apply.stamp <= enqueued.stamp and (apply.before_restart != enqueued.before_restart or apply.line < enqueued.line)
                        and self.stage(attempt.session, "h2_owner_pending", optional=True) is None
                        and self.stage(attempt.session, "h2_proposal_admitted", optional=True) is None,
                        f"exact replay created another write in trial {attempt.session}")
        return effects

    def verify_checkpoint(self, event, effects):
        data = event["detail"]
        copies = data["copies"]
        digests = copies["digests"]
        placement = copies["placement"]
        need(len(digests) == len(placement) == 2, "checkpoint requires two independent journal copies")
        require([row["primary"] for row in digests] == [True, False]
                and [row["primary"] for row in placement] == [True, False]
                and [row["backup"] for row in placement] == [False, True], "checkpoint replica roles")
        names = [row["member"]["node"] for row in digests]
        slots = [integer(row["member_slot"], "checkpoint slot", high=2) for row in placement]
        require(len(set(names)) == len(set(slots)) == 2, "checkpoint reused a member")
        for copy, member in zip(digests, placement):
            require(copy["schema_version"] == 1 and copy["topology_epoch"] == member["epoch"]
                    and member["certified_version"] == data["version"], "checkpoint placement/version mismatch")
            integer(copy["member"]["generation"], "checkpoint member incarnation", low=1)
        prefix = Prefix.from_json(digests[0]["prefix"])
        prior_digests = [digest(row["prefix"]["previous"]) for row in digests]
        require(prefix == Prefix.from_json(digests[1]["prefix"]) and prior_digests[0] == prior_digests[1]
                and digest(digests[0]["image_sha256"]) == digest(digests[1]["image_sha256"]),
                "checkpoint owner and backup journal copies disagree")
        require(prefix.version == data["version"], "checkpoint claimed the wrong prefix version")
        history = sorted((effect for effect in effects.values() if effect.prefix.partition == prefix.partition
                          and effect.owner_apply.stamp <= event["unix_ns"]), key=lambda effect: effect.prefix.version)
        need(history, "checkpoint lacks a command history")
        require(history[-1].prefix == prefix and data["key"] in {effect.origin.key for effect in history},
                "checkpoint disagrees with certified history")
        require([effect.prefix.version for effect in history] == list(range(1, prefix.version + 1)),
                "checkpoint prefix is missing a certified version")
        require(prior_digests[0] == (history[-2].prefix.digest if len(history) > 1 else "0" * 64),
                "checkpoint predecessor disagrees with certified history")
        require(all(row["rows"] == len({effect.origin.key for effect in history})
                    and row["retained_outcomes"] == len(history) for row in digests),
                "checkpoint journal row/outcome accounting mismatch")
        if self.names:
            require(names == [self.names[slot] for slot in slots], "checkpoint mismatches member names and slots")
        return prefix

    def verify_observed_gets(self, effects):
        events = self.events["observed_get"]
        need(events, "no SDK GET outcome in recovered history")
        observed_sessions = set()
        for event in events:
            observation = event["detail"]
            session = observation["session"]
            require(session not in self.attempts and session not in observed_sessions, "duplicate GET SDK session")
            observed_sessions.add(session)
            dispatch, lookup, response = (self.stage(session, name) for name in
                                          ("hc2_dispatch", "h2_read_lookup", "hc2_reply_grpc_poll"))
            require(dispatch.node == lookup.node == response.node
                    and strictly_ordered(dispatch.stamp, lookup.stamp, response.stamp, event["unix_ns"]),
                    f"GET trace does not match SDK outcome for {session}")
            verify_read_value(session, digest(observation["key"]), digest(observation["value"]),
                              lookup.stamp, lookup.node, effects)
        return len(observed_sessions)

    def verify_connection(self, session, node, start):
        need(session in self.connections, f"missing independent SDK connection receipt for {session}")
        event = self.connections[session]
        require(event["detail"]["node"] == node and event["unix_ns"] <= start, "SDK connection/node mismatch")
        handshake = self.stage(session, "h2_stream_handshake")
        dispatch = self.stage(session, "hc2_dispatch")
        require(handshake.node == node == dispatch.node and handshake.before_restart == dispatch.before_restart
                and handshake.line < dispatch.line, "SDK connection has no matching listening-member handshake")

    def verify_reads(self, effects):
        starts = self.index_events("get_start", "session")
        results = self.index_events("get_result", "session")
        need(starts and starts.keys() == results.keys(), "missing complete SDK GET ledger")
        require(not self.attempts.keys() & starts.keys(), "PUT and GET share an SDK trial")
        trace_reads = {session for session, rows in self.sessions.items() if rows["hc2_read_quorum"]}
        need(trace_reads <= starts.keys(), "GET trace without its SDK trial")
        for session, start in starts.items():
            result = results[session]
            node = start["node"]
            self.verify_connection(session, node, start["unix_ns"])
            require(node in MEMBERS and result["node"] == node and result["key"] == digest(start["key"])
                    and start["correlation"] == result["correlation"] == 2
                    and type(result["success"]) is bool, f"GET trial identity {session}")
            dispatch = self.stage(session, "hc2_dispatch")
            cancelled = self.stage(session, "h2_dispatch_cancelled", optional=True)
            reply = self.stage(session, "hc2_reply_grpc_poll", optional=cancelled is not None)
            require(dispatch.node == node and strictly_ordered(start["unix_ns"], dispatch.stamp, result["unix_ns"]),
                    f"GET trace/SDK interval mismatch {session}")
            if cancelled is not None:
                require(cancelled.node == node and reply is None and not result["success"]
                        and dispatch.stamp < cancelled.stamp, f"GET {session} did not terminate on its own cancelled stream")
            else:
                require(reply.node == node and strictly_ordered(dispatch.stamp, reply.stamp, result["unix_ns"]),
                        f"GET wire response mismatch {session}")
            lookup = self.stage(session, "h2_read_lookup", optional=not result["success"])
            remaining = self.stage(session, "h2_read_remaining", optional=True)
            proof_budget = self.stage(session, "h2_read_proof_remaining", optional=True)
            if remaining is not None or self.stage(session, "hc2_read_quorum", optional=True) is not None:
                need(proof_budget is not None, f"GET {session} lacks its deadline before proof-barrier waiting")
            if proof_budget is not None and remaining is not None:
                require(strictly_ordered(proof_budget.stamp, remaining.stamp) and 0 <= remaining.remaining
                        <= proof_budget.remaining <= 500_000_000 and abs(remaining.remaining - max(
                            0, proof_budget.remaining - (remaining.stamp - proof_budget.stamp))) <= 1_000_000,
                        f"GET {session} reset its original deadline across a proof barrier")
            if result["success"]:
                quorum = self.stage(session, "hc2_read_quorum")
                need(remaining is not None, f"GET lacks observed deadline for {session}")
                require(result["error"] is None and result["retry"] is None and node == lookup.node == quorum.node
                        and strictly_ordered(dispatch.stamp, quorum.stamp, remaining.stamp, lookup.stamp, reply.stamp)
                        and 0 < remaining.remaining <= 500_000_000
                        and lookup.stamp - remaining.stamp <= remaining.remaining + 1_000_000,
                        f"GET {session} succeeded outside its proof/deadline interval")
                value = None if result["value"] is None else digest(result["value"])
                verify_read_value(session, start["key"], value, lookup.stamp, node, effects)
            else:
                require(lookup is None and result["value"] is None and result["error"] and result["retry"],
                        f"unsuccessful GET {session} performed a lookup or returned a value")
        for event in self.events["observed_get"]:
            observation = event["detail"]
            recorded = results.get(observation["session"])
            need(recorded is not None, "supplementary GET observation has no SDK result")
            require(recorded["key"] == observation["key"] and recorded["value"] == observation["value"]
                    and recorded["success"] and recorded["unix_ns"] <= event["unix_ns"],
                    "supplementary GET observation changed SDK key, value, or status")
        return starts, results

    def verify_value_journals(self, effects, reads):
        rows = self.index_events("value_reopened_journals", "partition")
        histories = defaultdict(list)
        for effect in effects.values():
            histories[effect.prefix.partition].append(effect)
        need(histories.keys() <= rows.keys(), f"reopened value journals missing partitions {sorted(histories.keys() - rows.keys())}")
        require(rows.keys() <= histories.keys(), f"reopened value journals name uncertified partitions {sorted(rows.keys() - histories.keys())}")
        starts, results = reads
        for partition, history in histories.items():
            history.sort(key=lambda effect: effect.prefix.version)
            event = rows[partition]
            detail = event["detail"]
            slots = detail["slots"]
            copies = detail["copies"]
            last = history[-1]
            require(len(slots) == 2 and list(slots) == [last.owner, last.backup],
                    f"closed journal copy slots disagree with the certified owner and backup for partition {partition}")
            need(len(copies) == 2, f"need both closed value journals for partition {partition}")
            checksums = set()
            key_history = {effect.origin.key: effect for effect in history}
            for copy in copies:
                checksums.add(digest(copy["image_sha256"]))
                require(Prefix.from_json(copy["prefix"]) == last.prefix and copy["rows"] == len(key_history),
                        f"reopened value image and final prefix disagree in partition {partition}")
                expected_prev = "0" * 64
                actual = {}
                for row in copy["effects"]:
                    prefix = Prefix.from_json(row["prefix"])
                    require(prefix.version not in actual, f"duplicate certified application in partition {partition}")
                    actual[prefix.version] = row
                needed_versions = set(range(1, last.prefix.version + 1))
                need(needed_versions <= actual.keys(), f"reopened value journal is missing a confirmed ID in partition {partition}")
                require(actual.keys() == needed_versions, f"unexpected effects in reopened value journal for partition {partition}")
                for expected in history:
                    version = expected.prefix.version
                    row = actual[version]
                    require(Prefix.from_json(row["prefix"]) == expected.prefix and digest(row["prefix"]["previous"]) == expected_prev,
                            f"reopened journal prefix/predecessor corruption in partition {partition} version {version}")
                    require((row["wire_id"], digest(row["key"]), digest(row["value"]))
                            == (expected.origin.wire_id, expected.origin.key, expected.origin.value),
                            f"reopened value journal selected the wrong SDK ID or data in partition {partition}/{version}")
                    receipt = [r for r in self.prefixes[expected.prefix]["h2_backup_receipt"]
                               if r.wire_id == row["wire_id"] and r.node == expected.backup]
                    need(receipt, f"no matching durable backup receipt for journal row {row['wire_id']}")
                    require({r.request for r in receipt} == {digest(row["request_sha256"])},
                            f"durable backup fingerprint disagrees with journal row {row['wire_id']}")
                    expected_prev = expected.prefix.digest
                require(digest(copy["prefix"]["previous"]) == digest(actual[last.prefix.version]["prefix"]["previous"]),
                        "final image predecessor does not match the stored mutation history")
            require(len(checksums) == 1, f"reopened value image hashes disagree in partition {partition}")
            latest_write_reply = max(trial.reply for trial in self.attempts.values() if trial.partition == partition)
            for key, expected in key_history.items():
                read = [results[session] for session, start in starts.items() if start["key"] == key
                        and latest_write_reply <= start["unix_ns"] < event["unix_ns"]]
                need(read, f"no independent GET for reopened journal key {key} after its latest PUT")
                require(any(row["success"] and row["value"] == expected.origin.value for row in read),
                        f"SDK did not corroborate reopened journal value for {key}")
        return len(rows)

    def verify_reopened(self):
        reopened = self.event("child_reopened")
        node = integer(reopened["detail"]["node"], "restarted node", high=2)
        require(reopened["detail"]["pid"] not in self.pids, "restart did not change process ID")
        need(any(row.node == node and row.before_restart for row in self.rows), "missing pre-restart member trace")
        require(not any(row.node != node and row.before_restart for row in self.rows),
                "unexpected pre-restart trace from a different member")
        return reopened

    def verify_raft_recovery(self, effects, checkpoints):
        cut_event = self.event("raft_crash_durable_cut")
        cut_data = cut_event["detail"]
        cut = DurableRaft.from_json(cut_data["raft"])
        attempt = self.attempts[cut_data["session"]]
        prior = checkpoints["before_crash"]
        original = single([entry for entry in cut.entries.values() if entry.prefix is not None
                           and entry.prefix.partition == attempt.partition
                           and entry.prefix.epoch == attempt.epoch
                           and entry.prefix.version == prior.version + 1], "original appended command in crash journal")
        committed_at_cut = self.name == "crash-committed"
        stage = "h2_exit_committed" if committed_at_cut else "h2_exit_uncommitted"
        require(original.previous == prior.digest and original.position.term == self.cluster["authority"]["term"],
                "original command predecessor/term changed at crash cut")
        stop = single(self.prefixes[original.prefix][stage], "raw exact Raft crash cut")
        require((stop.position, stop.node, stop.before_restart) == (original.position, cut.node, True)
                and strictly_ordered(attempt.start, stop.stamp, attempt.reply)
                and cut_data["stage"] == stage, "crash boundary attributed to the wrong trial")
        if self.raft_members is not None:
            require((cut.node != self.leader_at(original.position.term)) is committed_at_cut,
                    "Raft crash was injected on the wrong role")
        require(not attempt.success and attempt.error in {"Unavailable", "DeadlineExceeded"}
                and self.stage(attempt.session, "hc2_reply_grpc_poll", optional=True) is None,
                "stopped request had a definite or successful SDK response")
        self.verify_exact_ack(attempt, original.prefix)
        if self.raft_members is not None:
            append = single([row for row in self.prefixes[original.prefix]["h2_raft_append"]
                             if row.node == cut.node and row.before_restart], "durable append of the stopped command")
            require(append.position == original.position and append.stamp < stop.stamp
                    and append.raft_node in self.member_ids[cut.node], "original durable append differs from the crash journal")
        index = original.position.index
        require(cut.applied < index and (cut.committed >= index) == committed_at_cut,
                "append and commit do not match durable crash boundaries")
        require(not any(row.node == cut.node and row.before_restart
                        for row in self.prefixes[original.prefix]["h2_apply_entry"]),
                "owner application preceded the requested Raft crash cut")
        cut_commits = self.raft_commit[(cut.node, True, original.position)]
        require(bool(cut_commits) == committed_at_cut, "commit trace disagrees with the durable crash cut")
        reopened = self.verify_reopened()
        require(reopened["detail"]["node"] == cut.node and cut_event["unix_ns"] < reopened["unix_ns"],
                "crash journal/restart mismatch")
        fate = self.event("raft_fate_before_retry")
        require(fate["detail"]["session"] == attempt.session and fate["detail"]["stage"] == stage
                and Entry.from_json(fate["detail"]["entry"]) == original
                and reopened["unix_ns"] <= fate["unix_ns"], "fate evidence references a different command")
        rows = [row for row in self.rows if row.stage == "h2_raft_committed" and row.position.index == index
                and row.stamp <= fate["unix_ns"]]
        need({row.node for row in rows} == MEMBERS, "missing voter commit at original index before retry")
        need(any(row.node == cut.node and not row.before_restart for row in rows),
             "missing reopened voter's commit before retry")
        need("voters" in fate["detail"], "missing explicit post-rejoin Raft fate voter observations")
        verify_commit_voters(fate["detail"]["voters"], rows, self.voters, "before-retry Raft fate")
        resolved = {(row.position, row.kind, row.empty) for row in rows}
        require(len(resolved) == 1, "voters report different original-index commands before retry")
        (position, kind, empty), = resolved
        retained = position == original.position
        require(fate["detail"]["fate"] == ("retained" if retained else "replaced")
                and (retained or not committed_at_cut), "fate differs from exact committed entry")
        if retained:
            need(original.prefix in effects and effects[original.prefix].position == original.position,
                 "retained original command lacks application")
            require(all(row.stamp < fate["unix_ns"] for row in self.prefixes[original.prefix]["h2_apply_entry"]),
                    "original command wasn't applied before the retry")
        else:
            original_commits = self.prefixes[original.prefix]["h2_commit_entry"]
            require(position.term > original.position.term and not any(row.position == original.position
                    or row.stamp <= fate["unix_ns"] for row in original_commits),
                    "replaced original command was committed or had the wrong replacement term")
        if self.name == "crash-uncommitted-replaced":
            replacement = self.event("replacement_quorum_before_restart")
            dead, = self.member_ids[cut.node]
            require(not retained and kind == "EntryNormal" and empty and cut_event["unix_ns"]
                    < replacement["unix_ns"] < reopened["unix_ns"], "missing replacement quorum before rejoin")
            early_commits = [row for row in rows if row.raft_node != dead and row.stamp < replacement["unix_ns"]]
            require(not any(row.raft_node == dead and row.stamp < replacement["unix_ns"] for row in rows),
                    "stopped voter claimed the replacement before rejoin")
            verify_commit_voters(replacement["detail"]["entries"], early_commits, self.voters - {dead},
                                 "replacement quorum before rejoin")
            authority = replacement["detail"]["authority"]
            require(authority["term"] == position.term and authority["epoch"] == original.prefix.epoch
                    and authority["node_id"] in {name for slot, name in self.names.items() if slot != cut.node},
                    "replacement authority did not belong to the surviving term, members, and epoch")
        self.verify_raft_restart_result(effects, checkpoints, original, attempt, fate, retained, position, kind, empty)
        return "retained" if retained else "replaced"

    def verify_raft_restart_result(self, effects, checkpoints, original, attempt, fate, retained, position, kind, empty):
        final = self.event("raft_crash_reconciled")["detail"]
        require(final["session"] == attempt.session and final["retained"] is retained
                and Entry.from_json(final["entry"]) == original, "reconciliation points to a different attempt")
        resolved = Entry.from_json(final["resolved_entry"])
        require((resolved.position, resolved.kind, resolved.empty) == (position, kind, empty),
                "final journal disagrees with the commit before retry")
        require(checkpoints["before_retry"] == (original.prefix if retained else checkpoints["before_crash"]),
                "recovered prefix before retry disagrees with exact command fate")
        first = self.attempts[final["exact_retry"]]
        second = self.attempts[final["second_exact_retry"]]
        require(first.success and second.success and (first.identity, first.key, first.value)
                == (second.identity, second.key, second.value) and (first.key, first.value) == (attempt.key, attempt.value)
                and strictly_ordered(fate["unix_ns"], first.start, first.reply, second.start),
                "missing exact and then repeated SDK delivery")
        if retained:
            require(first.identity == attempt.identity and resolved == original,
                    "retained command or exact old-identity retry changed")
        else:
            require(resolved.sha256 != original.sha256 and resolved.prefix != original.prefix,
                    "replacement still contains the original command")
        reopened_epoch = self.event("child_reopened")["detail"]["authority"]["epoch"]
        stale = not retained and reopened_epoch > attempt.epoch
        require(final.get("epoch_changed") is (reopened_epoch != attempt.epoch)
                and final.get("retry_operation_id") == first.operation_id
                and (first.identity != attempt.identity) is stale, "original command fate was conflated with epoch fencing")
        replays = followups(self, attempt)
        if stale:
            need(len(replays) == 3, "missing old-epoch probes before and after the current-epoch write")
            wrong, before, after = replays
            require(wrong.value != attempt.value and before.value == after.value == attempt.value
                    and strictly_ordered(fate["unix_ns"], wrong.start, wrong.reply, before.start, before.reply,
                                         first.start, second.reply, after.start), "wrong stale replay order or bytes")
            for trial in replays:
                unknown_outcome(self, trial)
            require(not same_identity_effects(effects, attempt), "replaced old-epoch mutation later gained an effect")
        else:
            need(len(replays) == 3, "missing changed bytes and two exact old-identity deliveries")
            wrong, clean, repeat = replays
            require(wrong.value != attempt.value and wrong.error == "Conflict" and wrong.retry == "Never"
                    and (clean, repeat) == (first, second) and fate["unix_ns"] < wrong.start < first.start,
                    "wrong replay did not conflict before both exact deliveries")
        approved = checkpoints["after_two_exact_retries"]
        effect = effects[approved]
        require(effect.origin.session == (attempt.session if retained else first.session)
                and Prefix.from_json(final["final_prefix"]) == approved,
                "SDK retry does not explain the final certified effect")
        journals = [DurableRaft.from_json(row) for row in self.event("raft_reopened_journals")["detail"]]
        require(len(journals) == 3 and {row.node for row in journals} == MEMBERS, "three reopened Sled Raft journals")
        final_entries = []
        for journal in journals:
            require(journal.entries.get(original.position.index) == resolved
                    and journal.applied >= max(original.position.index, effect.position.index),
                    "reopened Raft journal changed original-index fate or lacks the applied prefix")
            entry = journal.entries.get(effect.position.index)
            need(entry is not None, "final effect absent from reopened Raft journal")
            require(entry.position == effect.position and entry.prefix == approved
                    and entry.previous == checkpoints["before_crash"].digest, "wrong final prefix in reopened Raft journal")
            final_entries.append(entry)
            actual = sorted(row.prefix for row in journal.entries.values() if row.prefix is not None)
            require(actual == sorted((checkpoints["before_crash"], approved)), "unexpected retained certified command")
        require(len(set(final_entries)) == 1, "reopened Raft journals disagree on final payload")


def verify_read_value(session, key, value, lookup_time, node, effects):
    prior = [effect for effect in effects.values()
             if effect.origin.key == key and effect.member_apply[node].stamp <= lookup_time]
    latest = max(prior, key=lambda effect: effect.prefix.version, default=None)
    require(value == (latest.origin.value if latest is not None else None),
            f"GET {session} returned a value unexplained by its certified key history")


def control_instant(case, event_type, session, stage):
    events = case.index_events(event_type, "session", "stage")
    event = events.get((session, stage))
    need(event is not None, f"missing {event_type} for {session}/{stage}")
    trace = case.stage(session, stage)
    require(event["detail"]["node"] == trace.node and event["detail"]["correlation"] == 2,
            f"control acknowledgment belongs to another request {session}/{stage}")
    return event["unix_ns"]


def held_window(case, session, stage):
    reached = control_instant(case, "barrier_reached", session, stage)
    release = control_instant(case, "barrier_release", session, stage)
    start = max(reached, case.stage(session, stage).stamp)
    require(start < release, f"barrier released before it was reached {session}/{stage}")
    return start, release


def queue_time(case, session):
    trace = case.stage(session, "h2_lane_pending")
    event = case.index_events("lane_queued", "session").get(session)
    need(event is not None, f"missing control observation of actual queueing for {session}")
    require(event["detail"]["node"] == trace.node and event["detail"]["correlation"] == 2
            and trace.stamp <= event["unix_ns"], f"queue receipt does not match request {session}")
    return event["unix_ns"]


def verify_lanes(case, effects, reads):
    starts, results = reads
    need(case.names, "missing slot/name map for leader and follower owner roles")
    leader = case.cluster["authority"]["node_id"]
    marks = {name: case.events[name] for name in ("P1", "P2", "P3", "get_deadline", "fifo_16")}
    require(len({case.names[starts[session]["node"]] for session in starts}) == 2,
            "leader/follower roles did not exercise independent owners")

    def role(session, expected):
        require(type(expected) is bool and (case.names[case.stage(session, "hc2_dispatch").node] == leader) is expected,
                f"owner role for session {session} conflicts with the agreed leader")

    def separate(reader, writer):
        require(reader != writer and starts[reader]["node"] == case.stage(writer, "hc2_dispatch").node,
                "contenders did not use independent SDK sessions on the same owner")
        require(starts[reader]["partition"] == case.attempts[writer].partition, "contenders did not share a lane")

    def progress(start, stop, original):
        need(any(start < read["unix_ns"] <= results[session]["unix_ns"] < stop
                 and read["node"] == original["node"] and read["partition"] != original["partition"]
                 and results[session]["success"] and results[session]["value"] is not None
                 for session, read in starts.items()), "no independent-partition GET progressed during held lane")

    def subsequent_write_read(event, writer):
        attempt = case.attempts[writer]
        need(any(attempt.reply < read["unix_ns"] and results[session]["unix_ns"] <= event["unix_ns"]
                 and read["key"] == attempt.key and results[session]["success"]
                 and results[session]["value"] == attempt.value for session, read in starts.items()),
             f"no post-certification GET for PUT {writer}")

    seen = defaultdict(set)
    claimed_contention = set()
    for event in marks["P1"]:
        data = event["detail"]
        writer, reader = data["put"], data["get"]
        variant = data["leader_owner"], data["proof_before_pending"]
        require(type(variant[1]) is bool, "P1 proof timing variant")
        seen["P1"].add(variant)
        role(writer, variant[0])
        separate(reader, writer)
        require(starts[reader]["key"] == case.attempts[writer].key, "P1 contender read the wrong key")
        flush_start, flush_release = held_window(case, writer, "h2_before_flush")
        _, ack_release = held_window(case, writer, "h2_after_ack")
        pending = case.stage(writer, "h2_owner_pending")
        proof = case.stage(reader, "hc2_read_quorum")
        lookup = case.stage(reader, "h2_read_lookup")
        require(pending.stamp <= flush_start < queue_time(case, reader) < flush_release <= lookup.stamp
                < ack_release and (proof.stamp < pending.stamp) is variant[1], "P1 flush/proof/lookup order")
        if variant[1]:
            _, early_release = held_window(case, reader, "h2_read_proof")
            require(flush_start <= early_release < flush_release, "P1 early proof was released outside the pending interval")
        else:
            require(flush_start <= proof.stamp < flush_release, "P1 late proof was not obtained during pending")
        require(results[reader]["success"] and results[reader]["value"] != case.attempts[writer].value,
                "P1 exposed the pending value before certification")
        progress(flush_start, flush_release, starts[reader])
        subsequent_write_read(event, writer)
        claimed_contention.update((writer, reader))

    for event in marks["P2"]:
        data = event["detail"]
        writer, reader = data["put"], data["get"]
        seen["P2"].add(data["leader_owner"])
        role(writer, data["leader_owner"])
        separate(reader, writer)
        ack_start, ack_release = held_window(case, writer, "h2_after_ack")
        read_start, read_release = held_window(case, reader, "h2_read_acquired")
        lookup = case.stage(reader, "h2_read_lookup")
        proposal = case.stage(writer, "h2_proposal_admitted")
        require(ack_start <= read_start < ack_release < queue_time(case, writer) < read_release
                <= lookup.stamp < proposal.stamp, "P2 GET did not hold the final PUT in queue")
        require(results[reader]["success"] and results[reader]["value"] != case.attempts[writer].value,
                "P2 observed an uncertified value")
        subsequent_write_read(event, writer)
        claimed_contention.update((writer, reader))

    for event in marks["P3"]:
        data = event["detail"]
        first, second = data["first"], data["second"]
        variant = data["leader_owner"], data["same_key"]
        require(type(variant[1]) is bool, "P3 key grouping variant")
        seen["P3"].add(variant)
        role(first, variant[0])
        hold, release = held_window(case, first, "h2_read_acquired")
        require(first != second and starts[first]["node"] == starts[second]["node"]
                and starts[first]["partition"] == starts[second]["partition"]
                and (starts[first]["key"] == starts[second]["key"]) is variant[1], "P3 session/partition/key assignment")
        require(hold < queue_time(case, second) < release and all(results[s]["success"] and
                case.stage(s, "h2_read_lookup").stamp >= release for s in (first, second)), "P3 lane exclusion")
        progress(hold, release, starts[first])
        claimed_contention.update((first, second))

    for event in marks["get_deadline"]:
        data = event["detail"]
        first, waiting = data["first"], data["waiting"]
        seen["get_deadline"].add(data["leader_owner"])
        role(first, data["leader_owner"])
        hold, release = held_window(case, first, "h2_read_acquired")
        require(first != waiting and starts[first]["partition"] == starts[waiting]["partition"]
                and hold < queue_time(case, waiting) < results[waiting]["unix_ns"] < release
                and release <= results[first]["unix_ns"], "GET deadline did not expire in the held lane")
        for session in (first, waiting):
            remaining = case.stage(session, "h2_read_remaining")
            require(results[session]["error"] == "DeadlineExceeded"
                    and results[session]["unix_ns"] + 1_000_000 >= remaining.stamp + remaining.remaining,
                    "held GET did not preserve the original deadline")
        claimed_contention.update((first, waiting))

    for event in marks["fifo_16"]:
        data = event["detail"]
        writer = data["writer"]
        seen["fifo_16"].add(data["leader_owner"])
        role(writer, data["leader_owner"])
        queued = queue_time(case, writer)
        proposed = case.stage(writer, "h2_proposal_admitted")
        for session in range(data["first_reader"], data["first_reader"] + 16):
            separate(session, writer)
            require(queued < starts[session]["unix_ns"] and queue_time(case, session) < proposed.stamp
                    <= case.stage(session, "h2_read_lookup").stamp and results[session]["success"],
                    "a later reader overtook or did not queue behind the writer")
            claimed_contention.add(session)
        claimed_contention.add(writer)

    variants = {(a, b) for a in (False, True) for b in (False, True)}
    for name in marks:
        expected = variants if name in {"P1", "P3"} else {False, True}
        need(seen[name] == expected, f"missing {name} variant or owner role")
        require(len(marks[name]) == len(expected), f"duplicate {name} scenario")
    require(len(claimed_contention) == 58 and len(effects) == 14, "lane trials or certified effects are incomplete")


def followups(case, attempt):
    return sorted((trial for trial in case.attempts.values() if trial.session != attempt.session
                   and trial.identity == attempt.identity and trial.key == attempt.key), key=lambda trial: trial.start)


def unknown_outcome(case, trial):
    require((trial.success, trial.error, trial.retry) == (False, "Unavailable", "Never"),
            f"old identity {trial.session} should have returned unknown with no automatic retry")
    case.stage(trial.session, "h2_stale_mutation_unknown")
    require(case.stage(trial.session, "h2_proposal_admitted", optional=True) is None,
            "unknown old ID admitted a proposal")


def same_identity_effects(effects, attempt):
    return [effect for effect in effects.values() if effect.origin.identity == attempt.identity]


def require_get_in_window(reads, key, value, lower, upper, description):
    starts, results = reads
    observed = [results[session] for session, start in starts.items()
                if start["key"] == key and lower <= start["unix_ns"] < results[session]["unix_ns"] <= upper]
    need(observed, f"missing independent GET {description}")
    require(any(row["success"] and row["value"] == value for row in observed),
            f"no SDK value agrees with the certified history {description}")


def verify_before_retry_get(case, effects, reads, name):
    if name == "lost-ack":
        original = case.attempts[case.event("lost_ack")["detail"]["session"]]
        begin = original.reply
        end = followups(case, original)[0].start
    elif name in AUTHORITY_CASES:
        fenced = case.event("authority_fenced")
        original = case.attempts[fenced["detail"]["session"]]
        begin = fenced["unix_ns"]
        end = min(attempt.start for attempt in case.attempts.values() if attempt.start > original.reply)
    elif name in {"crash-uncommitted", "crash-committed", "crash-uncommitted-replaced"}:
        fate = case.event("raft_fate_before_retry")
        original = case.attempts[fate["detail"]["session"]]
        begin = fate["unix_ns"]
        end = min(attempt.start for attempt in case.attempts.values() if attempt.start > begin)
    elif name == "crash-backup-after-ack":
        mark = case.event("backup_crash_reconciled")["detail"]
        original = case.attempts[mark["session"]]
        begin = case.event("child_reopened")["unix_ns"]
        end = case.attempts[mark["old_epoch_retry"]].start
    elif name.startswith("crash-"):
        original = case.attempts[case.event("crash_reconciled")["detail"]["session"]]
        begin = case.event("child_reopened")["unix_ns"]
        end = min(attempt.start for attempt in case.attempts.values() if attempt.start > begin)
    else:
        return
    certified = [effect for effect in effects.values() if effect.origin.key == original.key
                 and effect.owner_apply.stamp <= begin]
    latest = max(certified, key=lambda effect: effect.prefix.version, default=None)
    require_get_in_window(reads, original.key, latest.origin.value if latest is not None else None,
                          begin, end, "before retry of the original PUT")


def verify_lost_ack(case, effects, checkpoints):
    mark = case.event("lost_ack")["detail"]
    original = case.attempts[mark["session"]]
    require((original.success, original.error, original.retry) == (False, "Unavailable", "Never"),
            "lost backup ACK presented as success or safe to retry automatically")
    durable = case.stage(original.session, "h2_owner_durable")
    backups = [row for row in case.prefixes[durable.prefix]["h2_backup_durable"]
               if row.node != durable.node and durable.stamp <= row.stamp <= original.reply]
    backup = single(backups, "distinct original-attempt backup durability before lost ACK")
    if case.point_accounting is not None:
        observed = case.event("backup_ack_drop_observed")["detail"]
        ambiguous = case.stage(original.session, "value_backup_ambiguous")
        require(observed["session"] == original.session and observed["owner"] == durable.node == ambiguous.node
                and observed["backup"] == backup.node and durable.line < ambiguous.line,
                "recorded backup ACK drop belongs to a different attempt or replica")
    for stage in ("h2_exact_ack", "h2_proposal_admitted", "h2_certificate_found"):
        require(case.stage(original.session, stage, optional=True) is None, "original trial survived the dropped ACK")
    retries = followups(case, original)
    need(len(retries) == 2, "lost ACK requires exact retry and exact replay")
    require(all(retry.success and retry.value == original.value for retry in retries)
            and retries[-1].session == mark["exact_replay"] and strictly_ordered(original.reply, retries[0].start,
                                                                               retries[0].reply, retries[1].start),
            "delivery after lost ACK did not replay the exact ID and bytes")
    approval = single(same_identity_effects(effects, original), "one effect after a lost ACK")
    require(approval.origin == retries[0] and approval.prefix == durable.prefix
            and checkpoints["lost_ack"] == approval.prefix, "lost ACK and retry effects were conflated")


def verify_authority(case, effects, checkpoints):
    marker = case.event("authority_fenced")
    data = marker["detail"]
    before, after = data["before"], data["after"]
    original = case.attempts[data["session"]]
    stage = "h2_after_ack" if case.name.endswith("-ack") else "h2_before_flush"
    require(data["stage"] == stage and before == case.cluster["authority"] and original.epoch == before["epoch"],
            "authority cut does not match SDK trial or initial membership")
    cut = case.stage(original.session, stage)
    action = case.event("authority_action")
    require(strictly_ordered(cut.stamp, action["unix_ns"], original.reply, marker["unix_ns"]),
            "authority changed outside the held attempt")
    require((original.success, original.error, original.retry) == (False, "Unavailable", "Never")
            and case.stage(original.session, "h2_proposal_admitted", optional=True) is None,
            "old authority admitted or acknowledged a mutation")
    require(checkpoints[stage].version == 2, "fenced attempt changed the number of certified versions")
    agreement = case.event("authority_agreed", optional=case.raft_members is None)
    if agreement is not None:
        observed = agreement["detail"]
        require(observed["session"] == original.session and observed["before"] == before
                and observed["after"] == after and observed["views"] == [after] * 3
                and action["unix_ns"] < agreement["unix_ns"] < original.reply,
                "three members did not agree on the new authority before the old trial settled")
    if stage == "h2_after_ack":
        pending = case.stage(original.session, "h2_owner_pending")
        case.verify_exact_ack(original, pending.prefix)
        fenced = case.stage(original.session, "h2_proposal_fenced")
        require(fenced.remaining > 0 and fenced.stamp <= original.reply, "fence confused with expired deadline")
        if case.raft_members is not None:
            reader_mark = case.event("read_fenced")["detail"]
            reader = reader_mark["session"]
            require(reader_mark["before"] == before and reader_mark["after"] == after and reader != original.session,
                    "held GET fenced under a different authority switch")
            read_start, read_release = held_window(case, reader, "h2_read_acquired")
            _, ack_release = held_window(case, original.session, stage)
            read_fence = case.stage(reader, "h2_read_fenced")
            read_outcome = case.index_events("get_result", "session")[reader]
            require(read_fence.node == cut.node == fenced.node and read_outcome["error"] == "Unavailable"
                    and not read_outcome["success"] and read_fence.remaining > 0
                    and case.stage(reader, "h2_read_lookup", optional=True) is None
                    and strictly_ordered(read_start, ack_release, queue_time(case, original.session),
                                         action["unix_ns"], agreement["unix_ns"], read_release,
                                         read_fence.stamp, read_outcome["unix_ns"])
                    and read_release <= fenced.stamp,
                    "queued PUT and its GET holder were not fenced with time remaining")
    elif case.raft_members is not None:
        fenced = case.stage(original.session, "h2_prepare_fenced")
        _, release = held_window(case, original.session, stage)
        require(fenced.remaining > 0 and fenced.node == cut.node
                and strictly_ordered(action["unix_ns"], agreement["unix_ns"], release, fenced.stamp, original.reply),
                "pre-flush trial was not fenced under its original live deadline")
    replays = followups(case, original)
    if case.name.startswith("term-"):
        require(after["epoch"] == before["epoch"] and after["term"] > before["term"]
                and after["node_id"] != before["node_id"] and action["detail"]["action"]["action"] == "transfer",
                "term and epoch were not isolated during leader change")
        need(len(replays) == 3, "term change trial lacks changed-bytes and two exact deliveries")
        wrong, first, repeat = replays
        require(wrong.error == "Conflict" and wrong.retry == "Never" and wrong.value != original.value
                and all(trial.success and trial.value == original.value for trial in (first, repeat)),
                "term change trial did not distinguish changed bytes and exact replay")
        effect = single(same_identity_effects(effects, original), "one new-term effect")
        require(effect.origin == first and effect.position.term == after["term"], "stale term backed the certified effect")
    else:
        require(after["epoch"] == before["epoch"] + 1 and after["term"] == before["term"]
                and after["node_id"] == before["node_id"] and action["detail"]["action"]["action"] == "promote"
                and action["detail"]["action"]["partition"] == original.partition,
                "epoch and term were not isolated during promotion")
        need(len(replays) == 2, "epoch change needs both old-identity probes")
        for replay in replays:
            unknown_outcome(case, replay)
        require(not same_identity_effects(effects, original), "obsolete epoch acquired a certified effect")
        replacement = effects[checkpoints[stage]]
        require(replacement.origin.epoch == after["epoch"] and replacement.origin.key == original.key
                and replacement.origin.identity != original.identity
                and replays[0].reply < replacement.origin.start < replacement.origin.reply < replays[1].start
                and replacement.position.term == after["term"], "new epoch write did not preserve the old ID's unknown outcome")
        verify_promoted_replay(case, effects, original, action, marker, replacement, replays[0])


def verify_promoted_replay(case, effects, original, action, fenced, replacement, first_unknown):
    seed = single([effect for effect in effects.values() if effect.prefix.partition == original.partition
                   and effect.prefix.version == 1 and effect.origin.key == original.key], "certified pre-promotion ID")
    promotion = case.event("promotion")
    proof = promotion["detail"]
    new_owner, new_backup = seed.backup, seed.owner
    roster = {row["slot"]: {"node": row["node_id"], "generation": row["generation"]}
              for row in case.raft_members["detail"]}
    require(proof["old_owner"] == roster[seed.owner] and proof["new_owner"] == roster[new_owner]
            and proof["backups"] == [roster[new_backup]] and action["detail"]["node"] == new_owner
            and action["detail"]["action"]["backup"] == case.names[new_backup]
            and proof["old_epoch"] == seed.prefix.epoch and proof["new_epoch"] == replacement.prefix.epoch
            and proof["partition"] == original.partition and Prefix.from_json(proof["required"]) == seed.prefix
            and digest(proof["required"]["previous"]) == "0" * 64
            and (new_owner, new_backup) == (replacement.owner, replacement.backup)
            and seed.origin.success and strictly_ordered(seed.origin.reply, original.start, action["unix_ns"],
                                                          promotion["unix_ns"], fenced["unix_ns"]),
            "owner promotion does not preserve the certified seed prefix and replica roles")
    replay = single(followups(case, seed.origin), "successful SDK replay of the certified ID on the promoted replica")
    start = case.sdk_starts[replay.session]
    require(replay.success and replay.value == seed.origin.value and replay.partition == seed.prefix.partition
            and start["owner"] == new_owner and start["backup"] == new_backup
            and all(case.stage(replay.session, name, optional=True) is None for name in INVOCATION_PREFIX_STAGES)
            and strictly_ordered(fenced["unix_ns"], replay.start, replay.reply, first_unknown.start, replacement.origin.start),
            "certified ID did not replay successfully on the promoted replica before a new write")


def verify_process_kill(case, effects, checkpoints):
    fault_steps = {"crash-before-install": "h2_before_install", "crash-before-flush": "h2_before_flush",
                   "crash-after-ack": "h2_after_ack", "crash-before-reply": "h2_before_reply",
                   "crash-reply-other-key": "h2_before_reply"}
    stage = fault_steps[case.name]
    marker = case.event("crash_reconciled")["detail"]
    original = case.attempts[marker["session"]]
    stop = case.stage(original.session, stage)
    kill = case.event("child_kill")
    reopened = case.verify_reopened()
    require(stop.before_restart and marker["stage"] == stage and stop.node == kill["detail"]["node"]
            == reopened["detail"]["node"] and kill["detail"]["pid"] == case.pids[stop.node]
            and strictly_ordered(stop.stamp, kill["unix_ns"], original.reply, reopened["unix_ns"]),
            "process failure cut is outside the named trial or process incarnation")
    require(not original.success and original.error == "Unavailable"
            and case.stage(original.session, "hc2_reply_grpc_poll", optional=True) is None,
            "stopped PUT was acknowledged to the client")
    applied_at_cut = stage == "h2_before_reply"
    prior = checkpoints[stage]
    final = checkpoints["after_recovery"]
    effect = effects[final]
    replay = case.attempts[marker["replay"]]
    require(prior.partition == final.partition == original.partition and effect.origin.key == original.key
            and effect.origin.value == original.value and marker["applied"] is applied_at_cut
            and replay.success and replay.key == original.key and replay.value == original.value
            and replay.start > reopened["unix_ns"], "crash retry or certified checkpoint mismatch")
    if applied_at_cut:
        require(prior == final and effect.origin == original and replay.identity == original.identity
                and effect.owner_apply.stamp <= stop.stamp, "acknowledgement loss lost or re-applied the original mutation")
    else:
        require(final.version == prior.version + 1 and effect.origin == replay
                and case.stage(original.session, "h2_proposal_admitted", optional=True) is None,
                "unproposed original trial was counted as applied before retry")
        if stage == "h2_after_ack":
            case.verify_exact_ack(original, case.stage(original.session, "h2_owner_pending").prefix)
        if stage == "h2_before_flush":
            case.stage(original.session, "h2_owner_pending")
            require(case.stage(original.session, "h2_owner_durable", optional=True) is None,
                    "successful flush was observed before the before-flush boundary")
        if stage == "h2_before_install":
            require(case.stage(original.session, "h2_owner_pending", optional=True) is None,
                    "pending was observed before the before-install boundary")
        if replay.identity != original.identity:
            old = single(followups(case, original), "old-identity check after new epoch")
            unknown_outcome(case, old)
    separate = case.name == "crash-reply-other-key"
    require(marker["separate_partition"] is separate and final.version == (1 if separate else 2),
            "unique-key and overwrite crash histories were mixed")


def verify_wait_exits(case, effects, checkpoints, reads):
    starts, results = reads
    mark = case.event("get_cancelled_in_lane")["detail"]
    holder, cancelled, watcher = (mark[key] for key in ("holder", "cancelled", "watcher"))
    hold, release = held_window(case, holder, "h2_read_acquired")
    cancel = case.stage(cancelled, "h2_dispatch_cancelled")
    verify_transport_cancel(case, cancelled, "h2_read_remaining", "h2_lane_wait_cancelled", mark["remaining_ns"])
    require(len({holder, cancelled, watcher}) == 3
            and len({(starts[s]["node"], starts[s]["partition"], starts[s]["key"]) for s in (holder, cancelled, watcher)}) == 1
            and strictly_ordered(hold, queue_time(case, cancelled), cancel.stamp, starts[watcher]["unix_ns"],
                                 queue_time(case, watcher), release, case.stage(watcher, "h2_read_lookup").stamp)
            and results[holder]["success"] and not results[cancelled]["success"] and results[watcher]["success"],
            "GET cancellation released a foreign lane or mixed independent trials")

    mark = case.event("put_deadline_in_lane")["detail"]
    expired, confirmed, replay = (case.attempts[mark[key]] for key in ("expired", "confirmed", "replay"))
    holder = mark["holder"]
    hold = control_instant(case, "barrier_reached", holder, "h2_read_acquired")
    release = control_instant(case, "barrier_release", holder, "h2_read_acquired")
    ack_release = control_instant(case, "barrier_release", expired.session, "h2_after_ack")
    pending = case.stage(expired.session, "h2_owner_pending")
    case.verify_exact_ack(expired, pending.prefix)
    timeout = verify_put_deadline(case, expired, pending, holder, mark.get("timer"))
    queued = case.index_events("lane_queued", "session").get(expired.session)
    need(queued is not None, "no controller observation of the installed PUT in the final proposal queue")
    require(queued["detail"]["node"] == pending.node and queued["detail"]["correlation"] == 2
            and strictly_ordered(hold, ack_release, queued["unix_ns"], expired.reply, release)
            and (expired.success, expired.error, expired.retry) == (False, "Unavailable", "Never")
            and results[holder]["error"] == "DeadlineExceeded", "expired installed PUT lost its original deadline or became a safe retry")
    require(confirmed.success and replay.success and confirmed.identity == replay.identity == expired.identity
            and confirmed.value == replay.value == expired.value
            and strictly_ordered(release, confirmed.start, confirmed.reply, replay.start)
            and effects[checkpoints["after_wait_deadline"]].origin == confirmed,
            "exact retry after installed-PUT timeout did not produce one certified effect")
    prior = single([effect for effect in effects.values() if effect.origin.key == expired.key
                    and effect.prefix.version + 1 == checkpoints["after_wait_deadline"].version],
                   "certified value before retrying the expired PUT")
    require_get_in_window(reads, expired.key, prior.origin.value, release, confirmed.start, "after the expired pending PUT")
    return {"put_session": expired.session, "timer": timeout.stage, "expiry_remaining_ns": timeout.remaining,
            "ack_remaining_ns": case.stage(expired.session, "h2_ack_remaining").remaining,
            "proposal_remaining_ns": case.stage(expired.session, "h2_proposal_remaining").remaining,
            "cancelled_get_session": cancelled, "cancellation_remaining_ns": case.event("get_cancelled_in_lane")["detail"]["remaining_ns"]}


def verify_put_deadline(case, attempt, pending, holder, claimed_timer):
    session = attempt.session
    inner = case.stage(session, "h2_lane_wait_expired", optional=True)
    outer = case.stage(session, "h2_outer_write_expired", optional=True)
    legacy = case.stage(session, "value_write_deadline", optional=True)
    require(not (inner and (outer or legacy)), "both inner and outer PUT deadlines were recorded for one trial")
    timeout = inner or outer
    need(timeout is not None, "missing inner or outer deadline event for queued PUT")
    require(timeout.remaining == 0, "PUT timer returned a nonzero remaining deadline")
    if claimed_timer is not None:
        require(timeout.stage == claimed_timer, "controller and raw trace disagree on the PUT timer")
    if legacy is not None and outer is not None:
        require((outer.node, outer.before_restart) == (legacy.node, legacy.before_restart)
                and legacy.line < outer.line, "legacy timeout notification belongs to a different outer timer")
    for rejected in ("h2_gate_timeout", "h2_dispatch_cancelled", "h2_proposal_fenced", "h2_proposal_admitted",
                     "h2_certificate_found", "h2_post_ack_cancelled"):
        require(case.stage(session, rejected, optional=True) is None,
                f"unexpected {rejected} on the expired PUT")
    dropped = case.stage(session, "h2_lane_wait_cancelled", optional=True)
    if dropped is not None:
        require(inner is None and dropped.remaining == 0 and dropped.node == timeout.node
                and dropped.before_restart == timeout.before_restart and dropped.line < timeout.line,
                "the expired PUT was cancelled while the original deadline was live")
    ack = case.stage(session, "h2_ack_remaining")
    acquired = case.stage(holder, "h2_read_acquired")
    proposal = case.stage(session, "h2_proposal_remaining")
    queued = case.stage(session, "h2_lane_pending")
    dispatch_done = case.stage(session, "hc2_dispatch_done")
    enqueued = case.stage(session, "hc2_reply_enqueued")
    reply = case.stage(session, "hc2_reply_grpc_poll")
    holding_reply = case.stage(holder, "hc2_reply_grpc_poll")
    rows = (pending, ack, acquired, proposal, queued, timeout, dispatch_done, enqueued, reply, holding_reply)
    member = pending.node, pending.before_restart
    require(all((row.node, row.before_restart) == member for row in rows),
            "queued PUT deadline, holder, and reply must belong to one member incarnation")
    require(all(left.line < right.line for left, right in zip(rows, rows[1:])),
            "queued PUT deadline was outside the owner trace order")
    require(0 < proposal.remaining <= ack.remaining <= 2_000_000_000,
            "queued PUT reset or exhausted its original deadline before entering the queue")
    return timeout


def verify_backup_crash(case, effects, checkpoints):
    marker = case.event("backup_crash_reconciled")["detail"]
    original = case.attempts[marker["session"]]
    pending = case.stage(original.session, "h2_owner_pending")
    backup = case.verify_exact_ack(original, pending.prefix)
    reached = control_instant(case, "barrier_reached", original.session, "h2_after_ack")
    kill = case.event("child_kill")
    reopened = case.verify_reopened()
    cancelled = case.stage(original.session, "h2_dispatch_cancelled")
    verify_transport_cancel(case, original.session, "h2_ack_remaining", "h2_post_ack_cancelled", marker["remaining_ns"])
    require(backup != pending.node and marker["backup"] == backup == kill["detail"]["node"] == reopened["detail"]["node"]
            and marker["owner"] == pending.node == cancelled.node and kill["detail"]["pid"] == case.pids[backup]
            and strictly_ordered(reached, kill["unix_ns"], cancelled.stamp, reopened["unix_ns"]),
            "the exact-ACK scenario did not stop the distinct backup before owner stream cancellation")
    require(not original.success and case.stage(original.session, "hc2_reply_grpc_poll", optional=True) is None
            and case.stage(original.session, "h2_proposal_admitted", optional=True) is None,
            "uncertified backup-crash attempt was acknowledged or admitted")
    require(checkpoints["before_backup_crash"] == checkpoints["backup_recovered_before_retry"],
            "backup recovered a different certified prefix before new delivery")
    old = case.attempts[marker["old_epoch_retry"]]
    replay = case.attempts[marker["replay"]]
    effect = effects[checkpoints["backup_recovered_after_retry"]]
    unknown_outcome(case, old)
    require(old.identity == original.identity and old.value == original.value and old.key == original.key
            and not same_identity_effects(effects, original) and effect.origin.epoch > original.epoch
            and effect.origin.identity == replay.identity and old.reply < effect.origin.start < replay.start
            and replay.success, "backup recovery mixed old unknown and new certified identities")


def verify_transport_cancel(case, session, clock, drop_stage, claimed_remaining):
    event = case.index_events("transport_disconnect", "session").get(session)
    need(event is not None, f"no transport cut receipt for cancelled stream {session}")
    cut = event["detail"]
    remaining = case.stage(session, clock)
    cancelled = case.stage(session, "h2_dispatch_cancelled")
    dropped = case.stage(session, drop_stage)
    done = case.stage(session, "hc2_dispatch_done")
    require(dropped.node == cancelled.node and dropped.before_restart == cancelled.before_restart
            and (done.node, done.before_restart) == (cancelled.node, cancelled.before_restart)
            and remaining.line < min(dropped.line, cancelled.line)
            and max(dropped.line, cancelled.line) < done.line and dropped.remaining <= remaining.remaining,
            "cancelled stream and monotonic deadline observation belong to different trials")
    require(cut["seed"] == 75007 and cut["symmetric"] is True and cut["from"] == f"fixture-client-{session}"
            and cut["to"] == case.names[cancelled.node] and remaining.node == cancelled.node
            and remaining.before_restart == cancelled.before_restart and remaining.line < cancelled.line
            and claimed_remaining == dropped.remaining > 0,
            "transport cancellation is not tied to an independent stream with a live original deadline")


def verify_apply_lag(case, effects, checkpoints, reads):
    starts, results = reads
    event = case.event("get_refused_on_lagging_owner")
    marker = event["detail"]
    reader = marker["reader"]
    writer = case.attempts[marker["writer"]]
    prefix = Prefix.from_trace(marker["prefix"].split("\t"))
    effect = effects[prefix]
    quorum = set(marker["quorum"])
    owner = marker["owner"]
    leader_name = case.cluster["authority"]["node_id"]
    leader_slots = [slot for slot in quorum if case.names.get(slot) == leader_name]
    require(quorum == MEMBERS - {owner} and len(marker["quorum"]) == 2 and len(leader_slots) == 1
            and owner == effect.owner == starts[reader]["node"] and effect.origin == writer
            and starts[reader]["key"] == writer.key and effect.position == Position.from_json(marker)
            and prefix == checkpoints["after_apply_delivery_resumed"], "lagging owner or exact prefix identity mismatch")
    gates = [row for row in case.rows if row.stage == "h2_commit_delivery_held" and row.position == effect.position]
    need(gates and any(row.held_entry is True for row in gates), "missing actual delivery gate for the committed prefix")
    leader_slot, = leader_slots
    require(all(row.node == owner and row.raft_node in case.member_ids[leader_slot]
                and row.target in case.member_ids[owner]
                and (row.held_entry or (row.delivered_commit is not None and row.delivered_commit >= effect.position.index))
                for row in gates)
            and min(row.stamp for row in gates) < starts[reader]["unix_ns"]
            and effect.owner_apply.stamp > event["unix_ns"] >= results[reader]["unix_ns"]
            and all(effect.member_apply[slot].stamp < starts[reader]["unix_ns"] for slot in quorum),
            "GET did not run between quorum commit and held owner apply")
    owner_append = single([row for row in case.prefixes[prefix]["h2_raft_append"]
                           if row.node == owner and row.position == effect.position], "lagging owner's delayed append")
    require(results[reader]["unix_ns"] < owner_append.stamp <= effect.owner_apply.stamp,
            "owner's original entry was never held during the refused GET")
    require(not results[reader]["success"] and results[reader]["error"] == marker["error"]
            and marker["error"] in {"Unavailable", "DeadlineExceeded"}
            and case.stage(reader, "h2_read_lookup", optional=True) is None
            and not any(row.stage == "h2_commit_delivery_timeout" for row in case.rows),
            "lagging owner performed a lookup or returned a value")


def verify_busy_policy(case, effects, checkpoints, reads):
    starts, results = reads
    marker = case.event("busy_lane_policy")["detail"]
    holder = marker["holder"]
    hold, release = held_window(case, holder, "h2_read_acquired")
    original = case.attempts[marker["put"]]
    require(original.error == "Unavailable" and not original.success and original.key == starts[holder]["key"]
            and original.partition == starts[holder]["partition"] and hold < original.start <= original.reply < release,
            "pre-install policy PUT did not refuse while the lane was held")
    policy_starts = case.index_events("policy_start", "session")
    policy_results = case.index_events("policy_result", "session")
    boundary_sessions = {marker["delete"], marker["cas"]}
    need(policy_starts.keys() == policy_results.keys() == boundary_sessions, "missing delete/conditional SDK policy ledger")
    for method in ("delete", "cas"):
        session = marker[method]
        begin, end = policy_starts[session], policy_results[session]
        require(all(begin[field] == end[field] for field in ("session", "correlation", "node", "key", "partition", "method"))
                and begin["method"] == method and begin["partition"] == original.partition and begin["key"] == original.key
                and begin["node"] == starts[holder]["node"] and begin["correlation"] == 2
                and hold < begin["unix_ns"] <= end["unix_ns"] < release
                and end["success"] is False and end["error"] == "Unavailable" and end["retry"],
                "busy-lane policy outcome did not match its SDK invocation")
        case.verify_connection(session, begin["node"], begin["unix_ns"])
    for session in boundary_sessions | {original.session}:
        dispatched, returned = (case.stage(session, name) for name in ("hc2_dispatch", "hc2_dispatch_done"))
        require(hold < dispatched.stamp < returned.stamp < release
                and all(case.stage(session, name, optional=True) is None for name in
                        ("h2_lane_pending", "h2_owner_pending", "h2_proposal_admitted")),
                "an excluded operation entered the lane or acquired a certified effect")
    audit_start = case.event("audit_start")
    audit_result = case.event("audit_result")
    request, response = audit_start["detail"], audit_result["detail"]
    require(all(request[k] == response[k] for k in ("node", "partition", "epoch", "version"))
            and request["partition"] == original.partition and request["epoch"] == original.epoch
            and request["node"] == starts[holder]["node"] and request["version"] == 1
            and hold < audit_start["unix_ns"] <= audit_result["unix_ns"] <= release
            and response["status"] == marker["audit_status"] == 503
            and results[holder]["success"] and len(effects) == checkpoints["after_policy_refusals"].version == 1,
            "management audit did not refuse while the unchanged certified image was held")


def verify_case(case):
    effects = case.verify_effects()
    checkpoint_keys = ("point", "key") if case.name == "lanes" else ("point",)
    checkpoints = {point: case.verify_checkpoint(event, effects) for point, event in
                   case.index_events("recovery_checkpoint", *checkpoint_keys).items()}
    observed_gets = case.verify_observed_gets(effects)
    reads = case.verify_reads(effects) if case.events["get_start"] or case.events["get_result"] else None
    quorum_fate = None
    wait_observation = None
    if case.name == "lanes":
        need(reads is not None, "no SDK ledger for the P1–P3 contenders and deadline/fairness trials")
        verify_lanes(case, effects, reads)
    elif case.name == "lost-ack":
        verify_lost_ack(case, effects, checkpoints)
    elif case.name.startswith(("term-", "epoch-")):
        verify_authority(case, effects, checkpoints)
    elif case.name in {"crash-uncommitted", "crash-committed", "crash-uncommitted-replaced"}:
        quorum_fate = case.verify_raft_recovery(effects, checkpoints)
    elif case.name == "wait-exits":
        need(reads is not None, "no SDK ledger for cancellation and deadline cases")
        wait_observation = verify_wait_exits(case, effects, checkpoints, reads)
    elif case.name == "crash-backup-after-ack":
        verify_backup_crash(case, effects, checkpoints)
    elif case.name == "apply-delivery-lag":
        need(reads is not None, "no SDK ledger for committed-to-owner delivery lag")
        verify_apply_lag(case, effects, checkpoints, reads)
    elif case.name == "busy-lane-policy":
        need(reads is not None, "no SDK ledger for busy-lane policy")
        verify_busy_policy(case, effects, checkpoints, reads)
    else:
        verify_process_kill(case, effects, checkpoints)

    need(case.raft_members is not None, "no slot-to-Raft-member identity map")
    need(reads is not None, "missing complete SDK GET ledger")
    verify_before_retry_get(case, effects, reads, case.name)
    journals = case.verify_value_journals(effects, reads)
    attested_sessions = set(case.attempts) | set(reads[0]) | set(case.index_events("policy_start", "session"))
    actual_sessions = {row.session for row in case.rows if row.stage == "hc2_dispatch"}
    need(attested_sessions == actual_sessions, f"SDK ledger does not cover dispatch trials {sorted(actual_sessions - attested_sessions)}")
    need(case.producer_error is None, "producer reported an unsuccessful scenario")
    points = verify_case_accounting(case)

    effects_by_id = {effect.origin.identity: effect for effect in effects.values()}
    return {
        "status": "verified",
        "sdk_gets": len(reads[0]) if reads else observed_gets,
        "sdk_get_coverage": "all" if reads else "recorded_observations_only",
        "checkpoints": sorted(checkpoints),
        "reopened_value_partitions": journals,
        "raft_crash_fate_before_retry": quorum_fate,
        "wait_exits": wait_observation,
        "points": points,
        "deadline_evidence": case.deadlines,
        "protocol_generations": sorted({row.protocol_generation for row in case.rows
                                        if row.protocol_generation is not None and row.session in attested_sessions}),
        "effects": [
            {"operation_id": effect.origin.operation_id, "trial": effect.origin.session,
             "partition": effect.prefix.partition, "epoch": effect.prefix.epoch,
             "version": effect.prefix.version, "digest": effect.prefix.digest,
             "term": effect.position.term, "index": effect.position.index,
             "owner_slot": effect.owner, "backup_slot": effect.backup}
            for effect in sorted(effects.values(), key=lambda value: value.position.index)
        ],
        "attempts": [
            {"operation_id": trial.operation_id, "trial": trial.session, "epoch": trial.epoch,
             "sdk_success": trial.success, "sdk_error": trial.error, "sdk_retry_advice": trial.retry,
             "certified_on_this_trial": trial.identity in effects_by_id
             and effects_by_id[trial.identity].origin.session == trial.session,
             "stale_outcome_unknown": case.stage(trial.session, "h2_stale_mutation_unknown", optional=True) is not None}
            for trial in case.attempts.values()
        ],
    }


def verify_case_accounting(case):
    require(case.raw["case"] == case.name and case.raw["verdict"] == "passed", "scenario accounting identity or status mismatch")
    rows = {point["name"]: point for point in case.point_accounting}
    expected = POINT_PLAN[case.name]
    require(len(rows) == len(case.point_accounting) and rows.keys() == expected.keys(), "scenario has different planned boundaries")
    for name, count in expected.items():
        sources = list(case.events[name])
        sources.extend(event for group in ("barrier_reached", "raft_boundary_reached") for event in case.events[group]
                       if event["detail"]["stage"] == name)
        sessions = [event["detail"]["session"] for event in sources if "session" in event["detail"]]
        row = rows[name]
        require(row["planned"] == count and row["reached"] == len(sources) and row["sessions"] == sessions
                and len(set(sessions)) == len(sessions), f"point accounting does not match the recorded sessions for {name}")
        need(len(sources) == count, f"planned point {name} was never reached for every trial")
        for event in sources:
            data = event["detail"]
            if event["event"] == "barrier_reached":
                trace = case.stage(data["session"], name)
                require(trace.node == data["node"] and data["correlation"] == 2,
                        f"barrier point {name} belongs to another member or trial")
            elif event["event"] == "raft_boundary_reached":
                prefix = Prefix.from_json(data["prefix"])
                trace = single(case.prefixes[prefix][name], f"exact Raft boundary {name}")
                require(trace.before_restart and trace.position == Position.from_json(data["position"])
                        and case.stage(data["session"], "h2_owner_pending").prefix == prefix,
                        f"Raft boundary registration changed the original attempt at {name}")
            elif name in {"lane_queued", "get_cancellation_queue", "put_deadline_queue"}:
                queue_time(case, data["session"])
            elif name == "commit_delivery_reached":
                need(any(trace.stage == "h2_commit_delivery_held" and trace.node == data["owner"]
                         and trace.position == Position.from_json(data) and trace.held_entry for trace in case.rows),
                     "controller recorded delivery hold without the exact entry being held")
    candidates = case.index_events("put_result", "session")
    actual_attempts = [{"attempt": trial, "result": candidates.get(session)}
                       for session, trial in case.sdk_starts.items()]
    require(case.raw["client_outcomes"] == actual_attempts, "client outcome summary diverges from original SDK attempts")
    actual_effects = [{"partition": event["detail"]["partition"], "effects": event["detail"]["copies"][0]["effects"]}
                      for event in case.events["value_reopened_journals"]]
    require(case.raw["certified_effects"] == actual_effects
            and case.raw["certified_effects"] == [event["detail"] for event in case.events["value_history_confirmed"]],
            "certified effect summary disagrees with the verified journal copies")
    return list(rows.values())


def verify_manifest(root):
    manifest = root / "SHA256SUMS"
    if not manifest.is_file():
        return None
    checked = set()
    for line in manifest.read_text(encoding="utf-8").splitlines():
        match = re.fullmatch(r"([0-9a-f]{64}) [ *](.+)", line)
        require(match is not None, "malformed SHA256SUMS line")
        expected, relative = match.groups()
        path = root / relative
        require(path.resolve().is_relative_to(root.resolve()) and not path.is_symlink()
                and path != manifest and path.is_file(), f"invalid or absent manifest member {relative}")
        canonical = path.resolve().relative_to(root.resolve()).as_posix()
        require(canonical not in checked, f"duplicate checksum record {relative}")
        require(hashlib.sha256(path.read_bytes()).hexdigest() == expected, f"checksum mismatch for {relative}")
        checked.add(canonical)
    inputs = {path.relative_to(root).as_posix() for path in root.glob("*/member-*.tsv")}
    inputs.update(path.relative_to(root).as_posix() for path in root.glob("*/process-verdict.json"))
    if (root / "process-verdict.json").is_file():
        inputs.add("process-verdict.json")
    need(inputs and inputs <= checked, f"SHA256SUMS is missing input files: {sorted(inputs - checked)}")
    return len(checked)


def verify_inventory(root):
    present = {path.name for path in root.iterdir() if path.is_dir()}
    missing = set(CASES) - present
    need(not missing, f"required case directories missing: {', '.join(sorted(missing))}")
    manifest = read_json(root / "process-verdict.json")
    require(manifest["seed"] == 75007 and manifest["qualification"] is False, "matrix provenance")
    for key in ("planned", "completed"):
        require(len(set(manifest[key])) == len(manifest[key]), f"duplicate matrix case in {key}")
    require(set(manifest["planned"]) == set(CASES), "matrix plan differs from the required scenario inventory")
    need(manifest.get("selected") is None and not manifest.get("failed")
         and set(manifest["completed"]) == set(CASES), "producer reported selected, incomplete, or failed matrix")
    need("case_accounting" in manifest, "missing matrix accounting for the declared case points")
    results = {row["case"]: row for row in manifest["case_accounting"]}
    require(len(results) == len(manifest["case_accounting"]) and results.keys() == set(CASES),
            "matrix accounting does not list each scenario exactly once")
    for name, row in results.items():
        scenario = read_json(root / name / "process-verdict.json")
        need(CASE_ACCOUNTING_FIELDS <= scenario.keys(), f"missing required case accounting for {name}")
        require(row == {key: scenario[key] for key in ("case", "points", "verdict")},
                f"matrix accounting contradicts the raw case receipt for {name}")


def section_five_gaps(cases, results, authorities, extension, build):
    gaps = []
    if extension["status"] != "verified":
        gaps.extend(("stale GET required-prefix proof with zero lookup",
                     "process policy boundaries for GetTtl, repair, and replica install"))
    elif build["status"] != "verified":
        gaps.append("matrix, both authority cohorts, and extension bound to the same recorded diagnostic binaries")
    required_cases = {
        "wait-exits": "cancellation and PUT deadline after installation with wire retry advice",
        "busy-lane-policy": "policy boundaries for pre-install PUT, delete, conditionals and audit",
        "crash-backup-after-ack": "separate backup restart after two durable writes and exact ACK",
        "apply-delivery-lag": "GET during a committed prefix lag at the owner (before owner apply)",
    }
    for name, description in required_cases.items():
        if results.get(name, {}).get("status") != "verified":
            gaps.append(description)
    if authorities["status"] != "verified":
        gaps.append("three independent clusters per term/epoch fence and boundary combination")
    if (any(case.deadlines["status"] != "verified" for case in cases.values())
            or any(sample.get("deadline_evidence", {}).get("status") != "verified"
                   for observations in authorities["cases"].values() for sample in observations)
            or extension.get("result", {}).get("deadline_evidence", {}).get("status") != "verified"):
        gaps.append("strict same-process monotonic original deadline evidence in the matrix, both cohorts, and extension")
    if any(not cases[name].events["read_fenced"] for name in ("term-ack", "epoch-ack") if name in cases):
        gaps.append("actual final-PUT queue entry under both isolated after-ACK authority changes")
    if any(not case.events["get_start"] for case in cases.values()):
        gaps.append("complete SDK GET and barrier ledgers for all attempts")
    if any(not {"h2_owner_flush_start", "h2_backup_flush_start", "h2_read_proof_remaining"} <= case.observed_stages
           for case in cases.values()):
        gaps.append("physical flush start and original GET deadline observations from every scenario")
    if any(not case.events["value_reopened_journals"] for case in cases.values()):
        gaps.append("reconciliation of certified IDs and values in reopened owner and backup value journals")
    return gaps


def check_outcome(function):
    try:
        return {"status": "verified", "result": function()}
    except (Incomplete, FileNotFoundError) as error:
        return {"status": "not_proven", "reason": str(error)}
    except (ValueError, KeyError, TypeError, IndexError, OSError) as error:
        return {"status": "rejected", "reason": str(error)}


@dataclass(frozen=True)
class LaunchEvidence:
    roster: frozenset[str]
    started: int
    finished: int
    receipt: str
    read_contexts: frozenset[str]
    sdk_intervals: frozenset[tuple]
    raw_effects: frozenset[tuple]

    @classmethod
    def from_case(cls, case):
        roster = frozenset(case.names.values())
        receipt = hashlib.sha256(json.dumps(case.raw, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        intervals = frozenset((case.names[case.stage(attempt.session, "hc2_dispatch").node], attempt.wire_id,
                               attempt.key, attempt.value, attempt.start, attempt.reply)
                              for attempt in case.attempts.values())
        effects = frozenset((case.names[row.node], row.stage, row.stamp, row.prefix, row.position)
                            for row in case.rows if row.stage in {"h2_owner_pending", "h2_apply_entry"})
        need(intervals and effects and case.read_contexts, "incomplete launch evidence for an independent cluster")
        return cls(roster, min(item[-2] for item in intervals), max(item[-1] for item in intervals),
                   receipt, case.read_contexts, intervals, effects)

    def reuse(self, other):
        if not self.read_contexts.isdisjoint(other.read_contexts):
            return "reuses completed ReadIndex contexts"
        if self.receipt == other.receipt:
            return "reuses the process-verdict receipt"
        if not self.sdk_intervals.isdisjoint(other.sdk_intervals):
            return "duplicates SDK trial intervals"
        if not self.raw_effects.isdisjoint(other.raw_effects):
            return "reuses primary mutation or application traces"
        if self.roster == other.roster and max(self.started, other.started) <= min(self.finished, other.finished):
            return "reuses the full physical roster during an overlapping launch interval"
        return None


def register_launch(observations, label, case):
    observed = LaunchEvidence.from_case(case)
    for previous_label, previous in observations:
        repeated = observed.reuse(previous)
        require(repeated is None, f"{label} {repeated} from {previous_label}")
    observations.append((label, observed))


def verify_authority_samples(root, results, repetitions, launch_evidence):
    samples = {name: [] for name in AUTHORITY_CASES}
    for name in AUTHORITY_CASES:
        if name in results:
            samples[name].append({"root": str(root), "status": results[name]["status"],
                                  "deadline_evidence": results[name].get("deadline_evidence", {})})
    checksum_results = []
    cohorts = []
    observations = list(launch_evidence)

    def recalculate(folder, scenario):
        case = Case(folder / scenario)
        verified = verify_case(case)
        register_launch(observations, f"authority repetition {folder}/{scenario}", case)
        return verified["deadline_evidence"]

    for folder in repetitions:
        checksum_results.append({"root": str(folder), **checksum_outcome(folder)})
        cohort_status = {}
        for scenario in AUTHORITY_CASES:
            result = check_outcome(lambda: recalculate(folder, scenario))
            cohort_status[scenario] = result["status"]
            if result["status"] == "verified":
                result["deadline_evidence"] = result.pop("result")
            samples[scenario].append({"root": str(folder), **result})
        cohorts.append({"root": str(folder), "cases": cohort_status})
    if any(row["status"] == "rejected" for row in checksum_results) or any(
        sample["status"] == "rejected" for observations in samples.values() for sample in observations
    ):
        status = "rejected"
    elif (len(cohorts) >= 2 and all(results.get(name, {}).get("status") == "verified" for name in AUTHORITY_CASES)
          and all(set(cohort["cases"].values()) == {"verified"} for cohort in cohorts)
          and all(row["status"] in {"verified", "absent"} for row in checksum_results)):
        status = "verified"
    else:
        status = "not_proven"
    return {"status": status, "cases": samples, "cohorts": cohorts, "checksums": checksum_results}


@dataclass(frozen=True)
class ExtensionCut:
    prefix: Prefix
    previous: str
    image: str
    epoch: int
    owner: int
    backup: int

    @classmethod
    def from_checkpoint(cls, data, members):
        placement, copies = data["placement"], data["digests"]
        need(len(placement) == len(copies) == 2, "extension checkpoint needs two journal copies")
        owner, backup = (entry["member_slot"] for entry in placement)
        require(owner != backup and owner in MEMBERS and backup in MEMBERS, "extension checkpoint reused a member")
        left, right = copies
        prefix = Prefix.from_json(left["prefix"])
        previous = digest(left["prefix"]["previous"])
        image = digest(left["image_sha256"])
        epoch = integer(placement[0]["epoch"], "extension checkpoint epoch", low=1)
        for i, (copy, role) in enumerate(zip(copies, placement)):
            require(Prefix.from_json(copy["prefix"]) == prefix and digest(copy["prefix"]["previous"]) == previous
                    and digest(copy["image_sha256"]) == image and copy["member"]["node"] == members[role["member_slot"]]
                    and copy["primary"] is (i == 0) and role["primary"] is (i == 0) and role["backup"] is (i == 1)
                    and role["epoch"] == copy["topology_epoch"] == epoch >= prefix.epoch and copy["rows"] == 1
                    and copy["retained_outcomes"] == role["certified_version"] == prefix.version,
                    "extension checkpoint owner and backup disagree on prefix, roles, or image")
        return cls(prefix, previous, image, epoch, owner, backup)

    @property
    def logical_image(self):
        return self.prefix, self.previous, self.image


class ExtensionEvidence:
    def __init__(self, path):
        self.verdict = read_json(path / "extension-verdict.json")
        require(self.verdict["schema_version"] == 1 and self.verdict["seed"] == 75007, "extension schema or seed mismatch")
        self.events = defaultdict(list)
        for ordinal, row in enumerate(read_json(path / "extension-events.json")):
            self.events[row["event"]].append((ordinal, row))
        self.cluster = self.single_event("cluster")[1]
        roster = self.cluster["members"]
        self.names = {slot: row["node_id"] for slot, row in enumerate(roster)}
        require(len(roster) == 3 and self.names.keys() == MEMBERS and len(set(self.names.values())) == 3
                and len(set(self.cluster["pids"])) == len(self.cluster["pids"]) == 3 and self.cluster["seed"] == 75007,
                "extension must identify three independent processes")
        voters = sorted(row["raft_node"] for row in roster)
        require(all(raft_node_id(row["node_id"]) == row["raft_node"] for row in roster)
                and self.cluster["voters"] == [voters] * 3 and self.cluster["authority"]["node_id"] in self.names.values(),
                "extension physical names, voters, and authority disagree")
        self.trace = defaultdict(list)
        for node in sorted(MEMBERS):
            path_for_node = path / f"member-{node}-read-trace.tsv"
            text = path_for_node.read_text(encoding="utf-8")
            need(text and text.endswith("\n"), f"empty or incomplete extension trace for member {node}")
            for line, raw in enumerate(text.splitlines(), 1):
                trace = trace_row(node, False, line, raw.split("\t"))
                if trace is not None:
                    if trace.stage == "h2_raft_committed":
                        require(trace.raft_node == raft_node_id(self.names[node]), "extension trace attributed to wrong voter")
                    self.trace[trace.session, trace.stage].append((trace, raw))
        rows = [trace for group in self.trace.values() for trace, _ in group]
        self.deadlines = verify_monotonic_deadlines(rows)
        self.get_contexts = verify_get_contexts(rows, self.deadlines["status"] == "verified")
        self.connections = self.index("sdk_connection", lambda row: row["session"])
        self.control = self.index("command", lambda row: row["request"]["id"])
        self.results = self.index("result", lambda row: row["id"])
        need(self.control and self.control.keys() == self.results.keys(), "missing extension control command or response")
        self.checkpoints = self.index("two_copies", lambda row: row["phase"])

    def single_event(self, name):
        return single(self.events[name], f"extension {name}")

    def index(self, name, key):
        indexed = {}
        for ordinal, row in self.events[name]:
            value = key(row)
            require(value not in indexed, f"duplicate extension {name} identity {value}")
            indexed[value] = ordinal, row
        return indexed

    def cut(self, phase):
        need(phase in self.checkpoints, f"missing extension checkpoint {phase}")
        return ExtensionCut.from_checkpoint(self.checkpoints[phase][1]["cut"], self.names)

    def action_results(self, kind):
        result = []
        for identity, (start, command) in self.control.items():
            request = command["request"]
            if request["action"]["kind"] != kind:
                continue
            end, reply = self.results[identity]
            target = command["target"]
            require(target in MEMBERS and request["node"] == self.names[target] and reply["target"] == target
                    and start < end and reply["value"].keys() == {"Ok"}, f"unmatched extension {kind} command and response")
            require(request["cut"]["partition"] == self.cluster["partition"], f"extension {kind} command changed partition")
            result.append((identity, start, end, target, request, reply["value"]["Ok"]))
        return result

    def sdk_stage(self, session, stage):
        return single(self.trace[session, stage], f"extension {stage} for SDK session {session}")[0]

    def sdk_dispatch(self, session, owner):
        handshake, dispatch, reply = (self.sdk_stage(session, name) for name in
                                     ("h2_stream_handshake", "hc2_dispatch", "hc2_reply_grpc_poll"))
        require(handshake.node == dispatch.node == reply.node == owner and handshake.line < dispatch.line < reply.line,
                "extension SDK handshake, dispatch, and wire reply belong to different trials")
        if self.deadlines["status"] == "verified":
            need(session in self.connections, f"extension SDK session {session} lacks its listening-member receipt")
            connection = self.connections[session][1]
            require(connection["node"] == owner and connection["handshake_ns"] == handshake.stamp,
                    "extension raw context or SDK connection does not match the recorded listening member")
        return dispatch, reply

    def sdk_get_interval(self, start, result, owner):
        session = start["session"]
        need(session in self.get_contexts, f"missing exact ReadIndex proof context for extension GET {session}")
        require(result["session"] == session and start["node"] == result["node"] == owner
                and start["correlation"] == result["correlation"] == 2
                and self.get_contexts[session] == result["read_index_context"],
                "extension raw context or SDK connection does not match the GET attempt")
        begin, end = (integer(row["unix_ns"], "extension SDK event clock", low=1) for row in (start, result))
        require(begin < end, "extension controller GET interval is reversed")
        return begin, end

    def stale_prefix(self):
        old = self.cut("metadata_source_v1")
        new = self.cut("control_before_stale_read_v2")
        final = self.cut("control_after_stale_read_v2")
        authority = self.cluster["authority"]
        require(old.prefix.partition == new.prefix.partition == self.cluster["partition"]
                and (old.prefix.version, new.prefix.version) == (1, 2) and new.previous == old.prefix.digest
                and old.prefix.epoch == new.prefix.epoch == old.epoch == new.epoch == authority["epoch"]
                and (old.owner, old.backup) == (new.owner, new.backup) and new == final,
                "extension stale metadata and healthy controls do not describe one partition and authority")
        start, trial = self.single_event("stale_get_start")
        end, outcome = self.single_event("stale_read_metadata")
        session = trial["session"]
        require(Prefix.from_json(trial["old"]) == old.prefix and Prefix.from_json(trial["required"]) == new.prefix
                and trial["correlation"] == outcome["correlation"] == 2 and outcome["session"] == session
                and outcome["sdk_code"] == "Unavailable" and outcome["lookup_delta"] == 0 and outcome["retry"] == "Never",
                "stale-prefix GET response does not match the recorded request")
        saved = single(self.action_results("save_read_metadata"), "owner's original prefix sample")
        _, _, saved_at, owner, sample, received = saved
        require(owner == old.owner and saved_at < start < end and sample["action"]["session"] == received["session"] == session
                and sample["action"]["correlation"] == received["correlation"] == 2
                and Prefix.from_json(sample["action"]["prefix"]) == Prefix.from_json(received["prefix"]) == old.prefix
                and sample["cut"]["term"] == received["term"] == authority["term"]
                and sample["cut"]["epoch"] == received["epoch"] == authority["epoch"],
                "saved stale metadata came from a different owner, session, or authority")
        dispatch, reply = self.sdk_dispatch(session, owner)
        quorum, proof, remaining_after_proof = (self.sdk_stage(session, name) for name in
                                                 ("hc2_read_quorum", "h2_read_proof_remaining", "h2_read_remaining"))
        prefix_refusal, raw = single(self.trace[session, "h2_extension_journal_prefix_refused"], "raw stale-prefix refusal")
        part, term, epoch, stale, required, remaining, lookups, stale_hash, required_hash = raw.split("\t")[5:14]
        require(tuple(map(int, (part, term, epoch, stale, required)))
                == (new.prefix.partition, authority["term"], authority["epoch"], 1, 2)
                and trace_digest(stale_hash) == old.prefix.digest and trace_digest(required_hash) == new.prefix.digest
                and 0 < int(remaining) == outcome["remaining_ns"] <= 500_000_000 and raw in outcome["matching_trace"]
                and quorum.node == proof.node == remaining_after_proof.node == prefix_refusal.node == owner
                and dispatch.line < quorum.line < proof.line < remaining_after_proof.line < prefix_refusal.line < reply.line,
                "raw prefix refusal has wrong certificate, owner, deadline, or authority")
        if self.deadlines["status"] == "verified":
            lane = self.sdk_stage(session, "h2_read_lane_remaining")
            require(lane.node == owner and remaining_after_proof.line < lane.line < prefix_refusal.line
                    and 0 < prefix_refusal.remaining <= lane.remaining <= remaining_after_proof.remaining <= proof.remaining,
                    "stale-prefix GET did not reach the prefix check under the original quorum deadline")
            result_index, result = self.single_event("stale_get_result")
            self.sdk_get_interval(trial, result, owner)
            require(start < result_index < end and result["sdk_code"] == outcome["sdk_code"]
                    and result["retry"] == outcome["retry"], "stale GET summary differs from its original SDK result")
        require(all(not self.trace[session, name] for name in ("h2_read_lookup", "h2_read_fenced")),
                "stale-prefix GET performed a lookup or failed for another fence")
        states = self.action_results("state")
        lower = self.checkpoints["control_before_stale_read_v2"][0]
        upper = self.checkpoints["control_after_stale_read_v2"][0]
        before = single([state for state in states if lower < state[1] < state[2] < start and state[3] == owner],
                        "owner state before stale-prefix GET")[-1]
        after = single([state for state in states if start < state[1] < state[2] < upper and state[3] == owner],
                       "owner state after stale-prefix GET")[-1]
        require(before == after and before["covers"] is True and before["retained"] == 2
                and before["lookups"] == int(lookups) and Prefix.from_json(before["required"]) == new.prefix
                and (before["term"], before["epoch"]) == (authority["term"], authority["epoch"]),
                "stale-prefix GET did not preserve the live owner journal and lookup count")
        return old, new, session

    def ttl(self, prefix):
        operations = self.action_results("get_ttl")
        need(len(operations) >= 3, "missing healthy, held, and released GetTtl controls")
        require(len(operations) == 3, "unexpected additional GetTtl controls")
        key_hashes = set()
        previous_lookups = None
        actual = []
        for expected_busy, (_, _, _, target, request, response) in zip((False, True, False), operations, strict=True):
            action = request["action"]
            key_hashes.add(hashlib.sha256(bytes.fromhex(action["key_hex"])).hexdigest())
            require(action["busy"] is expected_busy and response["held"] is expected_busy
                    and response["acquired"] is (not expected_busy) and target == prefix.owner
                    and response["operation"] == "get_ttl" and response["term"] == self.cluster["authority"]["term"]
                    and response["epoch"] == prefix.epoch and response["partition"] == prefix.prefix.partition
                    and all(response[field] == request["cut"][field] for field in ("term", "epoch", "partition"))
                    and 0 < response["remaining_ns"] <= 500_000_000, "GetTtl policy or live proof scope differs from the control")
            before, after = (integer(response[field], f"GetTtl {field}") for field in ("before_lookups", "after_lookups"))
            require(after - before == int(not expected_busy) and (previous_lookups is None or before == previous_lookups),
                    "GetTtl lookup counts are inconsistent with the held-lane refusal and healthy controls")
            outcome = response["outcome"]
            if expected_busy:
                require(outcome.keys() == {"Err"} and outcome["Err"]["code"] == "backend_unavailable",
                        "held GetTtl did not return BackendUnavailable")
            else:
                require(outcome == {"Ok": {"ttl": {"state": "persistent"}}}, "healthy GetTtl did not return persistent TTL")
            previous_lookups = after
            actual.append(response)
        require(len(key_hashes) == 1 and self.single_event("get_ttl")[1]["lane_refusal_and_controls"] == actual,
                "GetTtl summary diverges from original commands for one key")
        return key_hashes.pop()

    def install_value(self, install, before, target):
        plan = install["manifest"]["plan"]
        require(install["operation"] == "install" and install["term"] == self.cluster["authority"]["term"]
                and install["epoch"] == plan["old_epoch"] == before.epoch and plan["new_epoch"] == before.epoch + 1
                and plan["partition"] == before.prefix.partition and Prefix.from_json(plan["required"]) == before.prefix
                and digest(plan["required"]["previous"]) == before.previous and digest(plan["snapshot_digest"]) == before.image
                and plan["owner"]["node"] == self.names[before.owner] and plan["replaced"]["node"] == self.names[before.backup]
                and plan["prior_backups"] == [plan["replaced"]] and plan["target"]["node"] == self.names[target]
                and integer(install["manifest"]["image_len"], "Install image length", low=1) > 0
                and integer(install["remaining_ns"], "Install remaining deadline", low=1) > 0,
                "Install manifest does not match the live owner, replacement target, and required image")
        return plan

    def repair_and_install(self, v2):
        initial = self.cut("before_positive_repair")
        first = self.cut("positive_repair")
        v3 = self.cut("before_busy_repair")
        owner_refused = self.cut("after_busy_owner_repair")
        install_refused = self.cut("after_busy_recipient_install")
        final = self.cut("after_retry_install")
        require(initial == v2 and initial.logical_image == first.logical_image and first.epoch == v2.epoch + 1
                and first.owner == v2.owner == v3.owner == final.owner and first.backup not in {v2.owner, v2.backup}
                and first.backup == v3.backup and v3.epoch == first.epoch and v3.prefix.epoch == v3.epoch
                and v3.prefix.version == 3 and v3.prefix.partition == initial.prefix.partition and v3.previous == v2.prefix.digest
                and v3 == owner_refused == install_refused and final.epoch == v3.epoch + 1
                and final.logical_image == v3.logical_image and final.backup == v2.backup,
                "busy repair or busy Install changed a prefix, an image, or replica placement")
        repairs = self.action_results("repair")
        watched = self.action_results("watch_install")
        need(len(repairs) >= 4 and len(watched) >= 3, "missing owner repair attempts or recipient observations")
        require(len(repairs) == 4 and len(watched) == 3, "unexpected extra owner repair attempts or recipient observations")
        recipient = single(self.action_results("hold_recipient"), "held recipient lane")
        installs = self.index("install", lambda row: row["id"])
        reached_index, reached = self.single_event("reached")
        old_watch, no_install, retry_watch = watched
        need(set(installs) >= {old_watch[0], recipient[0], retry_watch[0]}, "missing busy or successful recipient Install response")
        require(set(installs) == {old_watch[0], recipient[0], retry_watch[0]},
                "recipient received an unexpected Install during a refused owner repair")
        for watching, member, cut in ((old_watch, first.backup, v2), (no_install, final.backup, v3),
                                      (retry_watch, final.backup, v3)):
            require(watching[3] == member and watching[4]["action"]["owner"] == watching[5]["owner"] == self.names[cut.owner]
                    and watching[4]["cut"]["epoch"] == cut.epoch and watching[5]["operation"] == "watch_install",
                    "Install observation was armed on the wrong recipient or authority")
        for i, ((_, _, _, target, request, response), cut, destination) in enumerate(zip(
                repairs, (v2, v3, v3, v3), (first.backup, final.backup, final.backup, final.backup), strict=True)):
            action = request["action"]
            require(target == cut.owner and response["held"] is (i == 1) and action["busy"] is (i == 1)
                    and response["operation"] == "repair_partition_backup" and 0 < response["remaining_ns"]
                    and Prefix.from_json(response["required"]) == cut.prefix and response["epoch"] == cut.epoch
                    and response["term"] == self.cluster["authority"]["term"]
                    and all(response[field] == request["cut"][field] for field in ("term", "epoch", "partition"))
                    and response["replaced"]["node"] == action["replaced"] == self.names[cut.backup]
                    and response["target"]["node"] == action["target"] == self.names[destination],
                    "repair command and response do not refer to the same owner, target, prefix, and live deadline")

        busy_owner = repairs[1][-1]
        busy_index, busy_row = installs[recipient[0]]
        busy_install = busy_row["value"]
        busy_plan = self.install_value(busy_install, v3, final.backup)
        require(busy_owner["outcome"].keys() == {"error"}
                and busy_owner["outcome"]["error"].endswith("W10f replica repair: owner storage lane busy")
                and isinstance(repairs[2][-1]["outcome"].get("error"), str)
                and busy_install["outcome"].keys() == {"error"}
                and busy_install["outcome"]["error"].endswith("W10f replica repair: recipient lane busy")
                and reached["id"] == busy_row["id"] == recipient[0] and reached["target"] == busy_row["target"]
                == recipient[3] == final.backup and reached["value"]["operation"] == "hold_recipient"
                and reached["value"]["owner"] == self.names[v3.owner]
                and reached["value"]["partition"] == v3.prefix.partition and reached["value"]["epoch"] == v3.epoch
                and reached["value"]["term"] == self.cluster["authority"]["term"]
                and recipient[5]["operation"] == "release_recipient"
                and strictly_ordered(no_install[2], repairs[1][1], repairs[1][2], recipient[1], reached_index,
                                     repairs[2][1], repairs[2][2], busy_index, recipient[2], retry_watch[1]),
                "owner or recipient refusal was not observed on its held lane before a separate retry")

        def accepted(attempt, watch, cut, expected):
            repair = attempt[-1]["outcome"]["repair"]
            index, observed = installs[watch[0]]
            install = observed["value"]
            plan = self.install_value(install, cut, expected.backup)
            receipt = install["outcome"]["receipt"]
            require(observed["target"] == expected.backup and watch[2] < attempt[1] < attempt[2] < index
                    and receipt["manifest"] == install["manifest"] and repair["plan"] == plan
                    and repair["deltas"] == 0 and repair["chunks"] == receipt["next"] > 0 and receipt["installed"] is True
                    and Prefix.from_json(receipt["applied"]) == expected.prefix,
                    "successful repair and Install receipt do not certify the required prefix")
            return {"repair": repair, "install": install}

        baseline = accepted(repairs[0], old_watch, v2, first)
        repeated = accepted(repairs[3], retry_watch, v3, final)
        require(repeated["install"]["manifest"] == busy_install["manifest"] and repeated["repair"]["plan"] == busy_plan
                and repeated["repair"]["resumed_from"] == repeated["repair"]["chunks"],
                "retried Install did not preserve the exact previously refused manifest")
        states = [state[-1] for state in self.action_results("state") if state[3] == final.backup]
        need(len(states) == 2, "missing recipient journal before and after the refused Install")
        require(states[0] == states[1] and states[0]["covers"] is False
                and Prefix.from_json(states[0]["required"]) == v3.prefix and states[0]["epoch"] == v3.epoch,
                "refused Install changed the recipient journal or its required certificate")
        require(self.single_event("owner_repair")[1] == {"event": "owner_repair", "before": baseline,
                                                         "busy": busy_owner, "no_install": no_install[0], "after": repeated}
                and self.single_event("replica_install")[1] == {"event": "replica_install", "before": baseline,
                                                                "busy": busy_install, "held_by": recipient[0], "after": repeated},
                "extension repair summary contradicts original owner and recipient events")
        return v3, final

    def reopened_journals(self, old, v2, v3, final, key):
        at_close, journal = self.single_event("reopened_journals")
        first, second = journal["owner_effects"], journal["replica_decisions"]
        require((journal["owner"], journal["backup"]) == (final.owner, final.backup)
                and Prefix.from_json(journal["prefix"]) == final.prefix
                and all(Prefix.from_json(copy["prefix"]) == final.prefix and digest(copy["image_sha256"]) == final.image
                        and copy["rows"] == 1 for copy in (first, second)),
                "reopened owner and repaired replica disagree on their final image or roles")
        starts = self.index("put_start", lambda row: row["session"])
        responses = self.index("put_ok", lambda row: row["session"])
        effects, decisions = first["effects"], second["decisions"]
        need(len(starts) == 3 and starts.keys() == responses.keys() and len(effects) == len(decisions) == 3,
             "missing SDK write or certified decision after reopening the journals")
        authority = self.cluster["authority"]
        sessions = set(starts)
        result = []
        for i, ((session, (begin, trial)), effect, decision, cut) in enumerate(zip(
                starts.items(), effects, decisions, (old, v2, v3), strict=True), 1):
            end, response = responses[session]
            expected_id = f"w10e:{cut.epoch}:od7-h2-extension-{i}"
            require(trial["correlation"] == response["correlation"] == 2 and begin < end < at_close
                    and trial["wire_id"] == decision["wire_id"] == effect["wire_id"] == expected_id
                    and digest(effect["key"]) == key and digest(effect["value"]) == digest(trial["value_sha256"])
                    and Prefix.from_json(effect["prefix"]) == Prefix.from_json(decision["prefix"]) == cut.prefix
                    and digest(effect["prefix"]["previous"]) == digest(decision["prefix"]["previous"]) == cut.previous
                    and digest(effect["request_sha256"]) == digest(decision["request_sha256"]),
                    "certified extension write or repaired replica decision disagrees with SDK trial and prefix")
            dispatch, reply = self.sdk_dispatch(session, cut.owner)
            pending, durable, ack, admitted, found = (self.sdk_stage(session, name) for name in INVOCATION_PREFIX)
            require(all(row.prefix == cut.prefix and row.node == cut.owner for row in (pending, durable, ack, admitted, found))
                    and strictly_ordered(dispatch.line, pending.line, durable.line, ack.line, admitted.line, found.line, reply.line),
                    "extension PUT receipt is not backed by the exact durable owner/certificate sequence")
            receipt = single([row for row, _ in self.trace[None, "h2_backup_receipt"]
                              if row.prefix == cut.prefix and row.node == cut.backup], f"extension backup receipt {i}")
            require(receipt.wire_id == expected_id and receipt.request == digest(decision["request_sha256"]),
                    "reopened decision does not match the durable backup receipt")
            apply = [row for row, _ in self.trace[None, "h2_apply_entry"] if row.prefix == cut.prefix]
            committed = [row for row, _ in self.trace[None, "h2_commit_entry"] if row.prefix == cut.prefix]
            need({row.node for row in apply} == {row.node for row in committed} == MEMBERS,
                 "extension certified write missing per-voter Raft evidence")
            positions = {row.position for row in apply + committed}
            require(len(positions) == 1 and len(apply) == len(committed) == 3,
                    "extension write was applied twice or at different Raft positions")
            position, = positions
            require(position.term == authority["term"], "extension certified write belongs to a different authority term")
            for applied in apply:
                prefix_commit = single([row for row in committed if row.node == applied.node], "extension prefix commit")
                log_commit = single([row for row, _ in self.trace[None, "h2_raft_committed"]
                                     if row.node == applied.node and row.position == position], "extension log commit")
                require(log_commit.line < prefix_commit.line < applied.line and log_commit.empty is False,
                        "extension application has no matching prior term/index commit")
                if applied.node == cut.owner:
                    require(admitted.line < applied.line < found.line, "owner discovered an unapplied certificate")
            result.append({"wire_id": expected_id, "version": cut.prefix.version, "term": position.term, "index": position.index})
        get_values = []
        stale_begin_index, stale_trial = self.single_event("stale_get_start")
        stale_end_index, _ = self.single_event("stale_read_metadata")
        stale_dispatch, stale_reply = self.sdk_dispatch(stale_trial["session"], final.owner)
        get_controls = []
        for ordinal, actual in self.events["get_ok"]:
            session = actual["session"]
            require(session not in sessions and actual["correlation"] == 2 and ordinal < at_close,
                    "extension GET reused a different SDK trial")
            sessions.add(session)
            dispatch, reply = self.sdk_dispatch(session, final.owner)
            lookup = self.sdk_stage(session, "h2_read_lookup")
            require(dispatch.node == lookup.node == reply.node and dispatch.line < lookup.line < reply.line,
                    "extension healthy GET lacks a store lookup under its own proof")
            get_values.append(digest(actual["value_sha256"]))
            get_controls.append((ordinal, dispatch, reply))
        observed_values = [value[1]["value_sha256"] for value in starts.values()]
        need(len(get_values) >= 5, "missing healthy extension GET controls before or after a refusal")
        require(get_values == [observed_values[i] for i in (0, 1, 1, 2, 2)],
                "extension GET did not return the value explained by the certified history")
        healthy_before, healthy_after = get_controls[1:3]
        require(healthy_before[0] < stale_begin_index < healthy_after[0] < stale_end_index
                and healthy_before[2].line < stale_dispatch.line < stale_reply.line < healthy_after[1].line,
                "the two healthy v2 GETs are not on their recorded sides of the stale-prefix refusal")
        if self.deadlines["status"] == "verified":
            get_starts = self.index("get_start", lambda row: row["session"])
            get_intervals = []
            for ordinal, actual in self.events["get_ok"]:
                session = actual["session"]
                need(session in get_starts, f"extension GET {session} lacks its SDK start receipt")
                start_index, start = get_starts[session]
                require(start_index < ordinal, "extension GET result was observed before its request")
                get_intervals.append(self.sdk_get_interval(start, actual, final.owner))
            stale_begin, stale_end = self.sdk_get_interval(stale_trial, self.single_event("stale_get_result")[1], final.owner)
            require(get_intervals[1][1] < stale_begin < stale_end < get_intervals[2][0],
                    "extension SDK intervals for the equal v2 GET controls overlap the stale-prefix refusal")
        return result


def verify_extension(root):
    extension = ExtensionEvidence(root)
    old, v2, session = extension.stale_prefix()
    key = extension.ttl(v2)
    v3, final = extension.repair_and_install(v2)
    effects = extension.reopened_journals(old, v2, v3, final, key)
    stages = ("stale_read_metadata", "get_ttl", "owner_repair", "replica_install", "reopened_journals")
    need(all(extension.verdict.get(field) is True for field in ("passed", *stages)),
         "extension producer did not record every independently verified case")
    return {"verified": list(stages), "partition": old.prefix.partition, "refused_get_session": session,
            "final_partition_version": final.prefix.version, "owner_slot": final.owner, "backup_slot": final.backup,
            "reopened_effects": effects, "deadline_evidence": extension.deadlines}


def sha256_listing(path):
    entries = {}
    for row in path.read_text(encoding="utf-8").splitlines():
        parts = re.fullmatch(r"([0-9a-f]{64}) [ *](.+)", row)
        require(parts is not None, f"malformed checksum list {path.name}")
        checksum, name = parts.groups()
        require(name not in entries, f"duplicate checksum entry {name}")
        entries[name] = checksum
    need(entries, f"empty checksum list {path.name}")
    return entries


def verify_stage_logs(origin, paths, harness, expected_test, cases):
    for path, expected_cases in zip(paths, cases, strict=True):
        log = (origin / path).read_text(encoding="utf-8")
        actual_harness = re.findall(r"^\s*Running tests/hc2_daemon_process\.rs \(([^\r\n()]+)\)", log, re.M)
        require(actual_harness == [harness] and len(re.findall(rf"^test {expected_test} \.\.\.", log, re.M)) == 1
                and len(re.findall(r"^test result: ok\. 1 passed; 0 failed; 0 ignored;", log, re.M)) == 1
                and tuple(re.findall(r"\bH2 case ([a-z0-9-]+)", log)) == expected_cases,
                f"stage log {path} does not show the exact measured harness and successful test scope")


def verify_stage_receipts(receipt_root, matrix, repeats, extension):
    receipt_root = receipt_root.resolve()
    origin = receipt_root.parent.resolve()
    need(extension is not None and len(repeats) == 2, "binary-linked integration needs the matrix, both cohorts, and the extension")
    stage_roots = {"release": matrix.resolve(), "extension": extension.resolve()}
    received_repeats = {path.resolve() for path in repeats}
    require(received_repeats == {origin / "authority-b", origin / "authority-c"},
            "authority inputs are outside this binary receipt bundle")
    stage_roots.update({name: origin / name for name in ("authority-b", "authority-c")})
    for stage, actual in stage_roots.items():
        require(actual.resolve() == origin / stage, f"supplied {stage} is outside this binary receipt bundle")

    listing = sha256_listing(origin / "release-binary-sha256.txt")
    server = "target/release/hydracache-server"
    harnesses = [name for name in listing if re.fullmatch(r"target/release/deps/hc2_daemon_process-[0-9a-f]+", name)]
    harness = single(harnesses, "binary SHA-256 entry for the exact release test harness")
    require(listing.keys() == {server, harness}, "unexpected release binary identity listing")
    source_path = origin / "source-sha256.txt"
    source_sha = hashlib.sha256(source_path.read_bytes()).hexdigest()
    sources = sha256_listing(source_path)
    verified_source = (origin / "source-verification.log").read_text(encoding="utf-8").splitlines()
    verified_names = [match[1] for line in verified_source
                      if (match := re.fullmatch(r"(.+): verified(?: \(line endings only differ\))?", line))]
    require(len(verified_names) == len(sources) and set(verified_names) == sources.keys(),
            "source manifest and checked source files disagree")
    command_file = (receipt_root / "runner-command.txt").relative_to(origin).as_posix()
    command = (origin / command_file).read_text(encoding="utf-8")
    require(all(token in command for token in ("--offline --locked", "--release", "--features od7-read-trace",
                                                "--ignored --exact", "cargo_process od7_lane_process_matrix",
                                                "cargo_process od7_lane_process_extension"))
            and command.count('sha256sum --check "$e/release-binary-sha256.txt"') >= 2,
            "captured command does not check the release binaries across all diagnostic stages")

    common = {"release-binary-sha256.txt", "source-and-environment.txt", "source-sha256.txt",
              "source-verification.log", command_file}
    consumed = {}
    for stage, stage_dir in stage_roots.items():
        files = set(common)
        receipt = read_json(receipt_root / f"{stage}.json")
        require(receipt["schema_version"] == 1 and receipt["stage"] == stage and receipt["server_path"] == server
                and receipt["harness_path"] == harness and receipt["server_sha256"] == listing[server]
                and receipt["harness_sha256"] == listing[harness] and receipt["source_manifest_sha256"] == source_sha,
                f"{stage} receipt names different release binaries or source manifest")
        if stage == "extension":
            files.update({"extension/extension-events.json", "extension/extension-verdict.json", "extension.log"})
            files.update(f"extension/member-{node}-read-trace.tsv" for node in MEMBERS)
            verify_stage_logs(origin, ["extension.log"], harness, "od7_lane_process_extension", [()])
        else:
            stages = CASES if stage == "release" else AUTHORITY_CASES
            files.update(f"{stage}/{name}/process-verdict.json" for name in stages)
            files.update(f"{stage}/{name}/member-{node}.tsv" for name in stages for node in MEMBERS)
            files.update(path.relative_to(origin).as_posix() for path in stage_dir.glob("*/member-*-before-restart.tsv"))
            if stage == "release":
                files.update({"release/process-verdict.json", "release.log"})
                plan = tuple(read_json(stage_dir / "process-verdict.json")["planned"])
                verify_stage_logs(origin, ["release.log"], harness, "od7_lane_process_matrix", [plan])
            else:
                paths = [f"{stage}-logs/{name}.log" for name in AUTHORITY_CASES]
                status_path = f"{stage}-logs/status.tsv"
                outcome = (origin / status_path).read_text(encoding="utf-8").splitlines()
                require(outcome == [f"{name}\t0" for name in AUTHORITY_CASES], f"failed or missing stage launch in {status_path}")
                files.update({status_path, *paths})
                verify_stage_logs(origin, paths, harness, "od7_lane_process_matrix", [(case,) for case in AUTHORITY_CASES])
        claims = receipt["files"]
        need(files <= claims.keys(), f"{stage} binary receipt omitted inputs {sorted(files - claims.keys())}")
        for name, checksum in claims.items():
            relative = PurePosixPath(name)
            require(not relative.is_absolute() and relative.as_posix() == name and ".." not in relative.parts
                    and "\\" not in name and ":" not in name, f"unsafe relative path in {stage} binary receipt")
            path = origin / name
            require(path.resolve().is_relative_to(origin), f"{stage} binary receipt escaped the evidence bundle")
            require(hashlib.sha256(path.read_bytes()).hexdigest() == digest(checksum),
                    f"{stage} evidence differs from its binary receipt at {name}")
        consumed[stage] = len(claims)
    return {"server_sha256": listing[server], "harness_sha256": listing[harness], "source_manifest_sha256": source_sha,
            "harness_path": harness, "files_checked_per_stage": consumed}


def checksum_outcome(root):
    result = check_outcome(lambda: verify_manifest(root))
    if result["status"] == "verified" and result["result"] is None:
        return {"status": "absent"}
    return result


def verify_tree(root, selected=None, repetitions=(), extension_root=None, stage_receipts=None):
    names = (selected,) if selected else CASES
    manifest = checksum_outcome(root)
    inventory = {"status": "not_proven", "reason": "focused scenario only"} if selected else check_outcome(
        lambda: verify_inventory(root))
    cases = {}
    instantiated = {}
    launch_evidence = []

    def verify_named(name):
        case = Case(root / name)
        instantiated[name] = case
        result = verify_case(case)
        register_launch(launch_evidence, name, case)
        return result

    for name in names:
        outcome = check_outcome(lambda: verify_named(name))
        cases[name] = outcome.get("result", outcome)
        if name in instantiated and instantiated[name].producer_error:
            cases[name]["producer_error"] = instantiated[name].producer_error
    statuses = {value["status"] for value in cases.values()} | {manifest["status"]}
    if not selected:
        statuses.add(inventory["status"])
    local = "rejected" if "rejected" in statuses else "not_proven" if "not_proven" in statuses else "verified"
    authorities = verify_authority_samples(root, cases, repetitions, launch_evidence)
    extension = ({"status": "not_proven", "reason": "no separate extension evidence supplied"} if extension_root is None else
                 check_outcome(lambda: verify_extension(extension_root)))
    build = ({"status": "not_proven", "reason": "no joint binary stage receipts supplied"} if stage_receipts is None else
             check_outcome(lambda: verify_stage_receipts(stage_receipts, root, repetitions, extension_root)))
    gaps = section_five_gaps(instantiated, cases, authorities, extension, build)
    section_status = "not_proven" if local == "verified" and (gaps or selected) else local
    if "rejected" in {authorities["status"], extension["status"], build["status"]}:
        section_status = "rejected"
    return {"seed": 75007, "qualification": False, "scope": "scenario" if selected else "matrix",
            "local_evidence": local, "inventory": inventory, "checksums": manifest, "cases": cases,
            "authority_repetitions": authorities,
            "extension": extension,
            "binary_stage_receipts": build,
            "section_5": {"status": section_status, "unverified": gaps,
                          "separate_ordinary_binary_reconciliation": "docs/testing/imap/0.75/od7-local-151/README.md"}}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, nargs="?", help="directory containing local H2 case directories")
    parser.add_argument("--case", choices=CASES, help="inspect one scenario with whole-matrix coverage marked unproven")
    parser.add_argument("--local-only", action="store_true", help="exit according to the requested local evidence scope")
    parser.add_argument("--authority-repeat", type=Path, action="append", default=[],
                        help="root holding a fresh cohort of the four authority cases; repeat for each cohort")
    parser.add_argument("--extension", type=Path, help="separate extension evidence for stale-prefix and policy controls")
    parser.add_argument("--stage-receipts", type=Path, help="joint source, binary and file receipts for the integrated run")
    options = parser.parse_args(argv)
    if options.root is None:
        if options.extension is None or options.case or options.authority_repeat or options.stage_receipts:
            parser.error("a matrix path or a standalone --extension path is required")
        extension = check_outcome(lambda: verify_extension(options.extension))
        print(json.dumps({"scope": "extension", "qualification": False, "extension": extension}, indent=2, sort_keys=True))
        return {"verified": 0, "rejected": 1, "not_proven": 2}[extension["status"]]
    report = verify_tree(options.root, options.case, options.authority_repeat, options.extension, options.stage_receipts)
    print(json.dumps(report, indent=2, sort_keys=True))
    status = report["local_evidence"] if options.local_only else report["section_5"]["status"]
    if options.local_only and options.authority_repeat:
        authority = report["authority_repetitions"]["status"]
        if status != "rejected" and authority != "verified":
            status = authority
    if options.local_only and options.extension and status != "rejected" and report["extension"]["status"] != "verified":
        status = report["extension"]["status"]
    if options.local_only and options.stage_receipts and status != "rejected" and report["binary_stage_receipts"]["status"] != "verified":
        status = report["binary_stage_receipts"]["status"]
    return {"verified": 0, "rejected": 1, "not_proven": 2}[status]


if __name__ == "__main__":
    raise SystemExit(main())
