"""Reproduce the §218 prefix on recorded inputs and managed in-memory copies."""

import argparse
from copy import deepcopy
from pathlib import Path

import controller218 as replay
from controller218 import Controller, g, pin, SECOND
from controller218 import guards217, independent215, primary214
from clock212 import make_ladder, wire


ROOT = Path(__file__).resolve().parents[4] / "target/od7-pipeline-075"
EMPTY_ROOT = ROOT / "section-215/attempt-01"
EMPTY_PIN = "a07d1c6600b7bb03157626a2d2d39cb0d6e9e41d6dec02835c0c473b182a94aa"
OFFSET = 100 * SECOND
CAPACITY = dict(read_ladders_ns=80 * SECOND, overhead_ns=100 * SECOND,
                volume_free=dict(results=13 * 1024**3, private=128 * 1024**2),
                retained_bytes=0, bytes_per_attempt=1000, extra_bytes=1)


def sealed(row):
    return row, pin(g._encode(row))


def encoded(row):
    raw = g._encode(row)
    return raw, pin(raw)


def clock_sample(at, offset=OFFSET):
    return dict(mono_before_ns=at - 10, mono_after_ns=at + 10, unix_ns=at + offset)


def command_pin(command):
    return pin(primary214.canonical(command))


class Fixture:
    def __init__(self, inputs=None):
        self.inputs = inputs
        self.empty_check = replay.verify_empty_control(EMPTY_ROOT, EMPTY_PIN)
        _, files = independent215.sealed(EMPTY_ROOT, EMPTY_PIN)
        self.recorded = independent215.decode(files["P/prefix.json"])
        self.recorded_transcript = files["sdk/connect-194.jsonl"]
        self.model = deepcopy(self.recorded)
        # This clock, extended registration and populated-map sequence are managed inputs.
        self.model["registration"].update(not_before_unix_ms=100_000, expires_unix_ms=2_200_000)
        self.registration = pin(guards217.s2.canonical(self.model["registration"]))
        for marker in self.model["s2"].values():
            if "registration_sha256" in marker:
                marker["registration_sha256"] = self.registration
        empty = self.model["snapshots"][0]
        empty.update(start_ns=SECOND, end_ns=SECOND + 1)
        self.sdk = self.model["connection_open"]
        self.sdk.update(registration_sha256=self.registration, snapshot_mono_ns=2 * SECOND)
        rows = [independent215.decode(line) for line in self.recorded_transcript.splitlines()]
        for i, row in enumerate(rows):
            start = SECOND + 2 + i * 10
            row.update(registration_sha256=self.registration, start_mono_ns=start, finish_mono_ns=start + 1)
            if row["accepted"]:
                self.sdk["connections"][row["slot"]]["accepted_mono_ns"] = row["finish_mono_ns"]
        self.transcript = b"".join(g._encode(row) + b"\n" for row in rows)
        self.sdk["connections_sha256"] = pin(self.transcript)
        self.model["connection_clock"] = clock_sample(2 * SECOND + 100)
        self.versions = [1000 + partition for partition in range(271)]
        self.capacity = deepcopy(CAPACITY)
        self.sequence = max(member[0]["observation_sequence"] for member in empty["pages"])

    def retain(self, name, value):
        if self.inputs is not None:
            path = self.inputs / name
            path.parent.mkdir(exist_ok=True, parents=True)
            with path.open("xb") as stream:
                stream.write(g._encode(value))

    def begin(self, gate, *, recorded=False, authorized=True):
        prefix = self.recorded if recorded else self.model
        sdk = prefix["connection_open"]
        observed = prefix["connection_clock"]["mono_after_ns"] if recorded else 3 * SECOND
        gate.begin(*sealed(prefix), registration_pin=sdk["registration_sha256"],
                   sdk_pin=sealed(sdk)[1], sdk_transcript=self.recorded_transcript if recorded else self.transcript,
                   observed_mono_ns=observed, capacity=self.capacity,
                   authorized=authorized, origin="recorded" if recorded else "virtual",
                   r9_opening_pin=command_pin(self.command(0)))

    def put_receipts(self, owner):
        return {
            size: sealed(dict(attempted=271, planned=271, confirmed=list(range(271)),
                              plan_sha256=owner["plans"][str(size)]["plan_sha256"],
                              failure=None, release_eligible=False))
            for size in replay.SIZES
        }

    def map_at(self, start):
        snapshot = deepcopy(self.model["snapshots"][0])
        snapshot.update(start_ns=start, end_ns=start + 1)
        self.sequence += 1
        for pages in snapshot["pages"]:
            for page in pages:
                page["observation_sequence"] = self.sequence
                page["age_ms"] = 0
                for row in page["partitions"]:
                    row.update(state="healthy", certified_version=self.versions[row["id"]])
        return sealed(snapshot)

    def preload(self, gate, owner_raw, owner_pin, *, receipts=None, populated=None):
        if receipts is None:
            receipts = self.put_receipts(g._verify_raw(owner_raw, owner_pin))
        if populated is None:
            populated = self.map_at(4 * SECOND)
        for size, (receipt, _) in receipts.items():
            self.retain(f"preload-{size}.json", receipt)
        self.retain("versions.json", self.versions)
        gate.preload(owner_raw, owner_pin, receipts=receipts, versions=self.versions,
                     versions_pin=sealed(self.versions)[1], populated=populated)

    def ladders(self, gate):
        for size, start in ((128, 8 * SECOND), (4096, 40 * SECOND)):
            rows = make_ladder(f"read-{size}", start, None)[:2]
            rows[0][3] = 20_000
            rows[1][3] = 10_000
            self.retain(f"ladder-{size}.json", rows)
            gate.ladder(size, *sealed(rows), before=self.map_at(start - 100),
                        after=self.map_at(rows[-1][2] + 100))

    def command(self, sequence):
        grid = primary214.grid
        return dict(start_ns=(74 + 2 * sequence) * SECOND, loaded=False, run=sequence + 1,
                    stage=grid.STAGES[sequence], registration_sha256=self.registration)

    def r9_inputs(self, sequence, *, latency_ns=200_000):
        cmd = self.command(sequence)
        grid = primary214.grid
        start = cmd["start_ns"]
        publication = start - 100
        results = {}
        for member in self.model["roster"]["members"]:
            slot = member["slot"]
            samples = []
            for ordinal in range(grid.COUNTS[sequence]):
                sender, receiver = grid.EDGES[ordinal % 6]
                if sender != slot:
                    continue
                planned = grid.FIRST + grid.STEP * ordinal if sequence == 2 else 0
                sent = planned if sequence == 2 else len(samples) * latency_ns
                samples.append(dict(id=ordinal, planned_ns=planned, sent_ns=sent,
                                    received_ns=sent + latency_ns, issue=None,
                                    request=list(bytes.fromhex(wire(cmd["run"], ordinal, False, False))),
                                    response=list(bytes.fromhex(wire(cmd["run"], ordinal, False, True))),
                                    **{"from": sender, "to": receiver}))
            end = start + (grid.WINDOW if sequence == 2 else 1_000_000_000)
            results[str(slot)] = dict(pid=member["pid"], registration_sha256=self.registration,
                                      slot=slot, sequence=sequence, start_ns=start, finish_ns=end,
                                      bridge_before_ns=start - 10, bridge_after_ns=start,
                                      series=dict(run=cmd["run"], stage=cmd["stage"], loaded=False,
                                                  samples=samples, stopped=None))
        return cmd, publication, results

    def r9(self, gate, sequence, *, omit=None, latency_ns=200_000):
        cmd, publication, results = self.r9_inputs(sequence, latency_ns=latency_ns)
        end = max(row["finish_ns"] for row in results.values())
        if omit is not None:
            del results[str(omit)]
        directory = f"r9-{sequence}"
        self.retain(f"{directory}/command.json", cmd)
        self.retain(f"{directory}/published.json", publication)
        for slot, result in results.items():
            self.retain(f"{directory}/result-{slot}.json", result)
        gate.r9(cmd, publication, results, sealed([cmd, publication, results])[1],
                before=self.map_at(publication - 100), after=self.map_at(end + 100))

    def observations(self, owner, case):
        native = owner["phases"][case]
        start, _, _, end = (native["windows"][name] for name in g.WINDOWS)
        ladder = native["ladder_origin_ns"]
        key = native["key"]
        cycle = owner["plans"][key.split("-")[0]]["cycle"]
        connections = self.sdk["connections"]
        return dict(origin="virtual", key=key, ladder_origin_ns=ladder, warmup_start_ns=start,
                    rate=native["rate"], connections=connections,
                    clock=dict(before=clock_sample(ladder - 1000), after=clock_sample(end + 1000)),
                    connections_before=dict(members=connections, observed_mono_ns=start - 100),
                    connections_after=dict(members=connections, observed_mono_ns=end + 100),
                    valid_from_unix_ms=self.model["registration"]["not_before_unix_ms"],
                    expires_unix_ms=self.model["registration"]["expires_unix_ms"],
                    routes=[cycle[i % 271]["slot"] for i in range(len(native["attempts"]))],
                    registration_sha256=self.registration, executable_sha256=self.sdk["sdk_executable_sha256"],
                    machine_id_sha256=self.sdk["machine_id_sha256"], boot_id_sha256=self.sdk["boot_id_sha256"])

    def window(self, gate, owner, case, position, *, observations=None):
        obs = self.observations(owner, case) if observations is None else observations
        gate.window(position, case, *encoded(obs),
                    before=self.map_at(obs["connections_before"]["observed_mono_ns"] - 100),
                    after=self.map_at(obs["connections_after"]["observed_mono_ns"] + 100))

    def prepare(self, owner_raw, owner_pin):
        gate = Controller()
        self.begin(gate)
        self.preload(gate, owner_raw, owner_pin)
        self.ladders(gate)
        for sequence in range(3):
            self.r9(gate, sequence)
        return gate


def run(owner_raw, owner_pin, *, inputs=None):
    fixture = Fixture(inputs)
    recorded = Controller()
    try:
        fixture.begin(recorded, recorded=True)
    except ValueError as exc:
        if str(exc) != "insufficient_registration":
            raise
    else:
        raise ValueError("recorded_admission_unexpected")
    gate = fixture.prepare(owner_raw, owner_pin)
    owner = g._verify_raw(owner_raw, owner_pin)
    for i, case in enumerate(("c1_a", "c1_b")):
        fixture.window(gate, owner, case, guards217.ORDER[i])
    r8 = gate.audit_native_case("r8", *encoded(fixture.observations(owner, "r8")), key="4096-util_50")
    try:
        gate.close(graceful=False, drained=True, data_present=True, exit_codes=[0, 0, 0])
    except ValueError as exc:
        if str(exc) != "q4_departure_unproved":
            raise
    else:
        raise ValueError("managed_departure_unexpected")
    return dict(empty_control=fixture.empty_check, recorded=recorded.report, managed=gate.report, r8=r8)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner", type=Path, required=True)
    parser.add_argument("--owner-sha256", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--inputs", type=Path)
    args = parser.parse_args()
    if args.inputs is not None:
        args.inputs.mkdir()
    report = run(args.owner.read_bytes(), args.owner_sha256, inputs=args.inputs)
    raw = g._encode(report)
    with args.output.open("xb") as stream:
        stream.write(raw)
    print(pin(raw))


if __name__ == "__main__":
    main()
