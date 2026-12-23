"""Deterministic §177 model. No dispatch, network, or stand admission."""

import argparse
from copy import deepcopy
import csv
from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path


ROOT = Path(__file__).resolve().parents[5]
SECTION = ROOT / "target/od7-pipeline-075"
S2_SOURCE = SECTION / "section-175c/source-s2-175c"
S2_PINS = (
    ("od7-s2.json", "fe0befc8174c06d9199a3754305b1c10a0597bf83d59cd90a48a0497c0e55e58"),
    ("od7-stand-s2.json", "1912d9c1df1ea113c07a33e39be359582ef1db47777a1e9f90a216c47a9eb520"),
    ("parent-lock.json", "5da65bd14e488de1cf65823206f5fcd54798dd61affa56260ad48239c47a6b9e"),
    ("source-lock.json", "995672f23510d46db03f3e4adf7ef294453ae1ae7ae2da3135ca13f8c41d92b3"),
    ("source.tar.gz", "728854a2fdb5ff438640acaa224902afb89e4f8935e5fbb1cb306ad1c09ce525"),
)
MAP = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"
ROLES = ("leader", "f0", "leader", "f1")  # Model data only.


def need(condition, reason):
    if not condition:
        raise ValueError(reason)


@dataclass(frozen=True)
class Row:
    attempt_id: str
    ordinal: int
    phase: str
    replicate: int
    policy: str
    payload_bytes: int
    order: str
    warmup_operations: int
    operations_per_block: int


def roster():
    rows = []
    for phase, replicate, order, warmup, measured, pairs in (
        ("cal", 1, "ABBA", 271, 1024, ((128, "BE"), (4096, "EB"))),
        ("full", 1, "ABBABAAB", 1024, 12288, ((128, "BE"), (4096, "EB"))),
        ("full", 2, "BAABABBA", 1024, 12288, ((4096, "BE"), (128, "EB"))),
    ):
        for size, policies in pairs:
            for policy in policies:
                name = f"{phase}-c4-{policy.lower()}-{size}-{replicate}"
                rows.append(Row(name, len(rows), phase, replicate, policy, size, order, warmup, measured))
    return tuple(rows)


def verify_s2(path=S2_SOURCE):
    for name, expected in S2_PINS:
        with (path / name).open("rb") as file:
            need(hashlib.file_digest(file, "sha256").hexdigest() == expected, f"S2 pin differs: {name}")
    return dict(S2_PINS)


def expected_inputs(row):
    return dict(
        model_only=True, stand_issue_allowed=False, row=asdict(row), s2=dict(S2_PINS),
        kind="owner_get", generator="c4", load_source="closed_replenishment",
        inflight_limit=4, timer_rate=None, order_source="original", seed=75007,
        partitions=271, map_sha256=MAP, leader_slot=2, transport="hc2-grpc",
        network="private_netns", nominal_rtt_us=200, connections_per_slot=1,
        reactor_cpus=[1, 2, 3], reserved_pacer_cpu=4, background_cpus=[0, 5, 6, 7],
        sensors="off", sdk_marks=False, request_events=False, observer=False,
        quickack_value=row.policy == "E", quickack_eligible_window_update=row.policy == "E",
    )


@dataclass(frozen=True)
class Get:
    id: int
    role: str
    value_bytes: int
    value_ok: bool
    from_schedule_ns: int
    from_sdk_ns: int


@dataclass(frozen=True)
class Block:
    index: int
    arm: str
    phase: str
    gets: tuple[Get, ...]


@dataclass(frozen=True)
class Reply:
    attempt_id: str
    key: str
    request_sha256: str
    inputs: dict
    blocks: tuple[Block, ...]


def p99(values):
    need(values and all(type(value) is int and value > 0 for value in values), "invalid p99 population")
    return sorted(values)[(99 * len(values) + 99) // 100 - 1]


def ranks(row, blocks):
    need(len(blocks) == 2 * len(row.order), "incomplete block sequence")
    measured = {arm: [] for arm in "AB"}
    for index, arm in enumerate(row.order):
        for offset, phase, count in (
            (0, "warmup", row.warmup_operations),
            (1, "measurement", row.operations_per_block),
        ):
            block = blocks[2 * index + offset]
            need(type(block.index) is int and
                 (block.index, block.arm, block.phase, len(block.gets)) == (index, arm, phase, count),
                 "truncated, reordered, or substituted block")
            for get_id, sample in enumerate(block.gets):
                need(type(sample.id) is int and sample.id == get_id, "missing, reordered, or duplicate GET ID")
                need(sample.role == ROLES[get_id % len(ROLES)], "substituted model owner role")
                need(type(sample.value_bytes) is int and sample.value_bytes == row.payload_bytes and sample.value_ok is True,
                     "incorrect GET value")
                need(type(sample.from_schedule_ns) is type(sample.from_sdk_ns) is int and
                     sample.from_schedule_ns >= sample.from_sdk_ns > 0, "invalid GET clock")
            if phase == "measurement":
                measured[arm].extend(block.gets)
    result = {}
    for arm, samples in measured.items():
        result[arm] = {}
        for role in ("all", "leader", "f0", "f1"):
            group = samples if role == "all" else [s for s in samples if s.role == role]
            result[arm][role] = dict(count=len(group), schedule_ns=p99([s.from_schedule_ns for s in group]),
                                     sdk_ns=p99([s.from_sdk_ns for s in group]))
    return result


def compare_pair(b_row, b_payload, e_row, e_payload):
    need(b_row in roster() and e_row in roster() and b_row.phase == e_row.phase == "full" and
         b_row.ordinal // 2 == e_row.ordinal // 2 and (b_row.policy, e_row.policy) == ("B", "E"),
         "unmatched C4 policies, size, or pass")
    arms = {}
    for arm in "AB":
        b_ns = b_payload[arm]["all"]["schedule_ns"]
        e_ns = e_payload[arm]["all"]["schedule_ns"]
        count = b_row.order.count(arm) * b_row.operations_per_block
        need(b_payload[arm]["all"]["count"] == e_payload[arm]["all"]["count"] == count, "C4 population")
        need(type(b_ns) is type(e_ns) is int and b_ns > 0 and e_ns > 0, "invalid comparison p99")
        arms[arm] = dict(b_ns=b_ns, e_ns=e_ns, delta_ns=e_ns - b_ns, count=count,
                         bound_ns=21 * b_ns // 20, passed=20 * e_ns <= 21 * b_ns,
                         diagnostic=dict(B=b_payload[arm], E=e_payload[arm]))
    return dict(payload_bytes=b_row.payload_bytes, replicate=b_row.replicate, order=b_row.order,
                b_attempt=b_row.attempt_id, e_attempt=e_row.attempt_id, arms=arms,
                passed=all(value["passed"] for value in arms.values()))


def json_bytes(value):
    return (json.dumps(value, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def save(path, value):
    with path.open("xb") as file:
        file.write(json_bytes(value))
        file.flush()
        os.fsync(file.fileno())


class Journal:
    """New local journal with separate reservation and validated response records."""

    def __init__(self, path):
        self.path = path
        path.mkdir()
        for name in ("reserved", "confirmed", "uncertain", "technical-stop"):
            (path / name).mkdir()
        self.rows = roster()
        self.registry_sha256 = digest(json_bytes([expected_inputs(r) for r in self.rows]))
        self.position = 0
        self.pending = None
        self.keys = set()
        self.confirmed = {}
        self.regressions = {}
        self.comparisons = []
        self.technical_stop = None
        save(path / "policy.json", dict(model_only=True, stand_issue_allowed=False,
                                       registry_sha256=self.registry_sha256, qualification=False))

    def _stop(self, row, reason):
        self.technical_stop = dict(attempt_id=row.attempt_id, reason=reason)
        save(self.path / "technical-stop" / f"{row.attempt_id}.json", self.technical_stop)

    def prepare(self, row_id, inputs, key):
        need(self.pending is None and self.technical_stop is None, "unresolved attempt blocks the series")
        need(self.position < len(self.rows), "series is closed")
        row = self.rows[self.position]
        need(row.attempt_id == row_id, "unexpected, duplicate, or withheld attempt")
        need(isinstance(key, str) and key and key not in self.keys, "invalid or reused dispatch key")
        try:
            need(json_bytes(inputs) == json_bytes(expected_inputs(row)),
                 "input differs from the sealed model registration")
        except (ValueError, TypeError) as error:
            self._stop(row, str(error))
            raise
        request = dict(attempt_id=row_id, key=key, inputs=inputs, registry_sha256=self.registry_sha256)
        request_sha256 = digest(json_bytes(request))
        # Set the unresolved state before any write that could have a partial outcome.
        self.pending = (row_id, key, request_sha256)
        self.keys.add(key)
        path = self.path / "reserved" / f"{row_id}.json"
        try:
            save(path, request)
            need(digest(path.read_bytes()) == request_sha256, "reservation digest differs")
        except (OSError, ValueError) as error:
            self._stop(row, str(error))
            raise
        return request_sha256

    def record(self, row_id, key, payload):
        need(self.pending is not None and self.technical_stop is None, "no pending model response")
        row = self.rows[self.position]
        if payload is None:
            self._stop(row, "response lost; dispatch key remains reserved")
            save(self.path / "uncertain" / f"{row.attempt_id}.json",
                 dict(attempt_id=row.attempt_id, key=self.pending[1], status="uncertain"))
            return
        try:
            need(isinstance(payload, Reply) and
                 self.pending == (row_id, key, payload.request_sha256) ==
                 (payload.attempt_id, payload.key, payload.request_sha256), "response identity differs")
            reserved = self.path / "reserved" / f"{row_id}.json"
            need(digest(reserved.read_bytes()) == payload.request_sha256, "reservation digest differs")
            need(json_bytes(payload.inputs) == json_bytes(expected_inputs(row)), "response inputs differ")
            summary = ranks(row, payload.blocks)
            receipt = dict(attempt_id=row_id, key=key, request_sha256=payload.request_sha256,
                           ranks=summary, status="confirmed_model")
            save(self.path / "confirmed" / f"{row_id}.json", receipt)
        except (OSError, ValueError, AttributeError, TypeError) as error:
            self._stop(row, str(error))
            raise
        self.confirmed[row_id] = summary
        self.pending = None
        if row.phase == "full" and row.ordinal % 2:
            previous = self.rows[row.ordinal - 1]
            b_row, e_row = (previous, row) if previous.policy == "B" else (row, previous)
            comparison = compare_pair(b_row, self.confirmed[b_row.attempt_id], e_row, self.confirmed[e_row.attempt_id])
            self.comparisons.append(comparison)
            if not comparison["passed"]:
                self.regressions[row.payload_bytes] = comparison
        self.position += 1
        while self.position < len(self.rows) and self.rows[self.position].payload_bytes in self.regressions:
            self.position += 1

    def snapshot(self):
        return deepcopy(dict(model_only=True, stand_issue_allowed=False, qualification=False,
                             registry_sha256=self.registry_sha256, technical_stop=self.technical_stop,
                             comparisons=self.comparisons, attempts=[self._disposition(row) for row in self.rows]))

    def _disposition(self, row):
        attempt = row.attempt_id
        if attempt in self.confirmed:
            return dict(attempt_id=attempt, status="confirmed_model", ranks=self.confirmed[attempt])
        if self.pending is not None and self.pending[0] == attempt:
            return dict(attempt_id=attempt, status="uncertain", reason=self.technical_stop)
        if self.technical_stop and self.technical_stop["attempt_id"] == attempt:
            return dict(attempt_id=attempt, status="technical_stop", reason=self.technical_stop)
        if row.payload_bytes in self.regressions:
            return dict(attempt_id=attempt, status="unissued", reason="regression for size")
        if self.pending is not None or self.technical_stop:
            return dict(attempt_id=attempt, status="unissued", reason="series blocked")
        return dict(attempt_id=attempt, status="pending_model")


def example_reply(row, key, request_sha256, arm_a=1000, arm_b=1000):
    blocks = []
    for index, arm in enumerate(row.order):
        ns = arm_a if arm == "A" else arm_b
        for phase, count in (("warmup", row.warmup_operations), ("measurement", row.operations_per_block)):
            # Use two ranks so the demonstration exercises nearest-rank aggregation.
            gets = tuple(Get(i, ROLES[i % len(ROLES)], row.payload_bytes, True,
                             ns if i % 20 == 0 else ns - 10, ns - 20) for i in range(count))
            blocks.append(Block(index, arm, phase, gets))
    return Reply(row.attempt_id, key, request_sha256, expected_inputs(row), tuple(blocks))


def export(output):
    verify_s2()
    output.mkdir(parents=True, exist_ok=True)
    rows = roster()
    save(output / "registry.json", dict(model_only=True, stand_issue_allowed=False,
                                       rows=[expected_inputs(row) for row in rows]))
    with (output / "registry.csv").open("x", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=list(asdict(rows[0])))
        writer.writeheader()
        writer.writerows(map(asdict, rows))
    for label, increment in (("at-limit", 0), ("one-ns-over", 1), ("lost-response", 0)):
        journal = Journal(output / label)
        while journal.position < len(rows):
            row = rows[journal.position]
            key = f"model:{row.attempt_id}"
            request_sha256 = journal.prepare(row.attempt_id, expected_inputs(row), key)
            if label == "lost-response" and row.ordinal == 1:
                journal.record(row.attempt_id, key, None)
                break
            ns = 1050 if row.policy == "E" else 1000
            over = increment if row.attempt_id == "full-c4-e-128-1" else 0
            reply = example_reply(row, key, request_sha256, ns + over, ns)
            journal.record(row.attempt_id, key, reply)
        save(journal.path / "outcome.json", journal.snapshot())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="directory for offline model artifacts")
    export(parser.parse_args().output)


if __name__ == "__main__":
    main()
