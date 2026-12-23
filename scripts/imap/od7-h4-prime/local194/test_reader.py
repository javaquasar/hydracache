"""Receipt regressions on model files and immutable Â§191 and Â§156 inputs."""

from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest

import reader
import c1_prefix
import h6_archive
import h6_prefix

BASE = Path("target/od7-pipeline-075")
HISTORY = BASE / "section-193/h6/inputs"
SLOT_IDS = [0, 1, 2]


def dump(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode()
    path.write_bytes(data)
    return reader.digest(data)


def gate(out, epoch, when, enabled=False, acks=None):
    if acks is None:
        acks = [dict(written=0, dropped=0, total_file_bytes=0) for _ in SLOT_IDS]
    return dump(out / f"h4-gate-{epoch:03}.json",
                dict(schema_version=1, epoch=epoch, enabled=enabled, issue=None, receipts=acks,
                     request_started_mono_ns=when-5, ack_observed_mono_ns=when,
                     prior_total_file_bytes=[0, 0, 0]))


def archive(number):
    data = (BASE/"section-192"/"c1"/"timeline-01.json").read_bytes()
    assert reader.digest(data) == c1_prefix.TIMELINE
    timeline = reader.parse(data)
    ref = next(row for row in timeline["inputs"] if row["manifest"] == f"attempt-{number}.sha256")
    return c1_prefix.read_attempt(ref), next(row for row in timeline["attempts"] if row["attempt"] == number)


def make_off_block(root, diag, index, state, ordinal_commit):
    state = dict(state)
    shift = (index-1)*40_000_000_000
    source = state["phase.json"]
    m = dict(source["measurement"])
    m["clock"] = {key: value+shift if key != "start_lead_ns" else value
                  for key,value in m["clock"].items()}
    state["phase.json"] = phase = dict(source, measurement=m)
    state["preload.json"] = dict(state["preload.json"])
    for key in ("state-before.json", "state-after.json"):
        row = state[key]
        state[key] = dict(row, started_ns=row["started_ns"]+shift, finish_ns=row["finish_ns"]+shift)
    plan, grid = state["plan.json"], state["grid.json"]
    clock = m["clock"]
    start = clock["start_mono_ns"]
    end = start + m["dispatch"]["window_end_ns"]
    drain = start + m["ledger"]["elapsed_ns"]
    early = state["state-before.json"]["started_ns"]
    late = state["state-after.json"]["started_ns"]
    assert drain + 5 < late
    pids = [member["pid"] for member in grid["members"]]
    attempts = m["ledger"]["attempts"]
    pre, off = 2*index-1, 2*index
    gate(diag, pre, early-1)
    gate(diag, off, drain+5)
    no_marks = dict(epoch=off, unchanged=True, expected_total_file_bytes=[0, 0, 0],
                    receipts=reader.read(diag / f"h4-gate-{off:03}.json")["receipts"])
    dump(diag / f"local-h6-block-{index:03}.json",
         dict(schema_version=1, block_index=index, marked=False, pids=pids,
              preload_off_epoch=pre, enabled_epoch=None, disabled_epoch=off,
              files=[dict(slot=s, pid=pid, file=f"h6-{pid}.tsv", before_bytes=0, bytes=0,
                          rows=0, present=False, event_rows=0, sha256=None)
                     for s, pid in enumerate(pids)], errors=[], issue=None))
    dump(diag / f"window-{index:03}-measurement.json",
         dict(schema_version=1, phase="measurement", block_index=index, marked=False,
              elapsed_ns=m["ledger"]["elapsed_ns"], clock=clock, window_end_ns=m["dispatch"]["window_end_ns"],
              clock_identity=dict(clock="CLOCK_MONOTONIC", boot_id="example", time_namespace="time:[1]"),
              window_end_observed_mono_ns=end, drain_completed_observed_mono_ns=drain))
    connections = [dict(slot=s, pid=pid, controller_pid=90, sampled_mono_ns=early,
                        socket=grid["members"][s]["connection_socket"],
                        client_socket=grid["members"][s]["connection_client_socket"],
                        process_cpu_list="2-4", controller_cpu_list="5-7",
                        grid_thread=dict(tid=100+s, start_ticks=1, observed_mono_ns=early-50,
                                         affinity=str(s+2))) for s, pid in enumerate(pids)]

    def quick_snapshot(n):
        def counters(calls):
            return dict(attempts=calls, successes=calls, failures=0, unbound=0, skipped=0)
        return dict(value=counters(n), window_update=counters(0))

    counts = reader.Counter(row["owner_slot"] for row in attempts)
    quick = dict(schema_version=2, window="c1-off", passed=True, planned=len(attempts),
                 reference_sha256=grid["registration_sha256"], map_sha256=grid["map_sha256"],
                 quickack_variant="E", slots=[dict(slot=s, expected_values=counts[s],
                 variant="E", passed=True, before=quick_snapshot(0), after=quick_snapshot(counts[s]))
                 for s in SLOT_IDS])
    name = root / f"block-{index:03}" / "c1-off"
    name.mkdir(parents=True, exist_ok=True)
    hashes = {'marks.json': dump(name/'marks.json', no_marks),
              'transport.json': dump(name/'transport.json', None)}
    for key in ("phase", "plan", "preload", "before", "after", "after-readback", "state-before",
                "state-after", "quickack"):
        mat = quick if key == "quickack" else state[f"{key}.json"]
        if key in ("before", "after", "after-readback"):
            mat = dict(mat, status=[dict(row, commit=ordinal_commit, applied=ordinal_commit, at_ns=row["at_ns"]+shift)
                                    for row in mat["status"]])
        hashes[f"{key}.json"] = dump(name / f"{key}.json", mat)
    phase["plan_sha256"] = state["preload.json"]["plan_sha256"] = hashes["plan.json"]
    for key in ("phase", "preload"):
        hashes[f"{key}.json"] = dump(name / f"{key}.json", state[f"{key}.json"])
    block = dict(schema_version=1, index=index, position="aa", marked=False, arm="A",
                 run_id=grid["registration_sha256"], plan_sha256=hashes["plan.json"],
                 issued=len(attempts), server_marks=no_marks, transport=None, connections_before=connections,
                 connections_after=[dict(row, sampled_mono_ns=late) for row in connections],
                 quickack=quick, release_eligible=False, files=hashes)
    return dict(index=index, marked=False, sha256=dump(name/"h6-block.json", block),
                p99_ns=reader.measure(attempts)["all"]["p99_ns"])
class ReceiptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        archived, cls.ref = archive("01")
        cls.source = {name.split("/")[-1]: reader.parse(value)
                      for name, value in archived.items() if name.endswith(".json")}
        cls.tmp = tempfile.TemporaryDirectory(dir="target", prefix="od7-194-reader-")
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.root = Path(cls.tmp.name) / "evidence"
        cls.diag = Path(cls.tmp.name) / "diag"
        cls.diag.mkdir()
        state = cls.source
        cls.grid = grid = state["grid.json"]
        for slot, member in enumerate(grid["members"]):
            s = dict(inode=20+slot, local=f"server{slot}", remote=f"client{slot}", state="01")
            c = dict(inode=30+slot, local=s["remote"], remote=s["local"], state="01")
            member.update(connection_generation=75001+slot, connection_socket=s, connection_client_socket=c)
        registration = grid["registration_sha256"]
        phase_origin = state["state-before.json"]["started_ns"]
        digests = {f"results/ready-{s}.json": dump(cls.root/"results"/f"ready-{s}.json",
                                                  state[f"ready-{s}.json"]) for s in SLOT_IDS}
        digests["grid.json"] = dump(cls.root/"grid.json", grid)
        digests["role.json"] = dump(cls.root/"role.json", dict(leader_slot=2, release_eligible=False,
                                  r11_projection_sha256=reader.R11, diagnostic_role_sha256=reader.R11))
        raw = "\n".join(json.dumps(dict(registration_sha256=registration, slot=s, pid=m["pid"],
                           attempt=1, accepted=True, error_code=None, start_mono_ns=phase_origin-20,
                           finish_mono_ns=phase_origin-10, connection_generation=m["connection_generation"]))
                        for s, m in enumerate(grid["members"])) + "\n"
        (cls.root/"connect-194.jsonl").write_bytes(raw.encode())
        digests["connect-194.jsonl"] = reader.digest(raw.encode())
        cls.digests = digests
        cls.refs = [make_off_block(cls.root, cls.diag, i, state, 274+i*271) for i in range(1,9)]
        native, h6 = [], []
        for slot, m in enumerate(grid["members"]):
            name = f"h4-member-{slot}.tsv"
            (cls.diag / name).write_bytes(b"")
            native.append(dict(slot=slot, file=name, bytes=0, sha256=reader.digest(b""), rows=0,
                               complete_last_row=True, matches_final_ack=True,
                               last_ack=dict(epoch=16, enabled=False, receipt=dict(total_file_bytes=0))))
            h6.append(dict(slot=slot, pid=m["pid"], file=f"h6-{m['pid']}.tsv",
                           bytes=0, present=False, rows=0, sha256=None))
        dump(cls.diag/"h4-native-seal.json", dict(schema_version=1, fixture_passed=True,
                                                errors=[], files=native))
        dump(cls.diag/"local-h6-seal.json", dict(schema_version=1, fixture_passed=True, files=h6, issue=None))
        cls.series = dict(schema_version=1, position="aa", release_eligible=False, aa_series_sha256=None,
                          aa_passed=True, build_sha256=grid["build_sha256"],
                          fixture_sha256="b"*64, run_id=registration,
                          blocks=cls.refs, base_files=digests)
        cls.sha = cls.seal()

    @classmethod
    def seal(cls):
        cls.series["diag_files"] = {p.name: reader.digest(p.read_bytes()) for p in cls.diag.iterdir()}
        return dump(cls.root/"h6-series.json", cls.series)

    def evaluate(self, sha=None):
        return reader.series_run(self.root, self.diag, self.sha if sha is None else sha,
                                 self.grid["build_sha256"], "b"*64)

    def test_exact_five_percent_and_1_ns_past(self):
        for v in (950, 1050):
            self.assertTrue(reader.within_five_percent(1000, v))
        for v in (949, 1051):
            self.assertFalse(reader.within_five_percent(1000, v))

    def test_archive_aa_import_and_p99(self):
        result = self.evaluate()
        self.assertTrue(result["passed"])
        self.assertEqual(len(result["blocks"]), 8)
        self.assertEqual(len(result["pairs"]), 4)
        self.assertEqual(result["blocks"][0]["metrics"]["all"]["p99_ns"], self.ref["overall"]["total"]["p99"])
        self.assertEqual(sum(row["trace"]["paths"] for row in result["blocks"]), 0)

    def test_series_and_block_pins_reject_mutation(self):
        with self.assertRaisesRegex(ValueError, "independent series pin"):
            self.evaluate("0"*64)
        path = self.root/"block-001/c1-off/h6-block.json"
        original = path.read_bytes()
        try:
            path.write_bytes(original + b"\n")
            with self.assertRaisesRegex(ValueError, "block pin"):
                self.evaluate()
        finally:
            path.write_bytes(original)

    def test_pinned_gate_missing_ack(self):
        path = self.diag/"h4-gate-001.json"
        original = path.read_bytes()
        try:
            data = reader.parse(original)
            data["receipts"][2] = None
            dump(path, data)
            with self.assertRaisesRegex(ValueError, "lossy gate ACK"):
                self.evaluate(self.seal())
        finally:
            path.write_bytes(original)
            self.seal()

    def test_alien_connected_generation(self):
        path = self.root/"connect-194.jsonl"
        rows = [reader.parse(line) for line in path.read_bytes().splitlines()]
        old = rows[0]["connection_generation"]
        rows[0]["connection_generation"] = old+1
        original = path.read_bytes()
        try:
            path.write_bytes("\n".join(json.dumps(row) for row in rows).encode())
            with self.assertRaisesRegex(ValueError, "SDK connect sequence"):
                reader.verify_connect(self.root, self.grid, 2**64-1)
        finally:
            path.write_bytes(original)

    def test_h6_absent_on_rejected_with_h4_present(self):
        case = reader.read(self.diag/"local-h6-block-001.json")
        case.update(marked=True, enabled_epoch=3, disabled_epoch=4)
        roster = {s:m for s, m in enumerate(self.grid["members"])}
        with self.assertRaisesRegex(ValueError, "missing H6 log during ON"):
            reader.verify_h6_files({s:b"" for s in SLOT_IDS}, case, roster, None)

    def test_index_changed_within_block(self):
        files = deepcopy({name:value for name,value in self.source.items() if name in
                          ("after.json","before.json","after-readback.json","state-before.json",
                           "state-after.json","preload.json")})
        files["after.json"]["status"][0]["commit"] += 1
        files["after.json"]["status"][0]["applied"] += 1
        with self.assertRaisesRegex(ValueError, "index moved"):
            reader.verify_state(files, self.source["plan.json"], self.source["phase.json"], self.grid)

    def test_overlap_between_blocks_rejected(self):
        ref = self.refs[0]
        native = {s:b"" for s in SLOT_IDS}
        info, existing = reader.read_block(self.root, self.series, ref, self.grid, self.diag, native,
                                           native, None)
        existing["after_readback_ns"] += 41_000_000_000
        with self.assertRaisesRegex(ValueError, "block timing"):
            reader.read_block(self.root, self.series, self.refs[1], self.grid, self.diag, native,
                              native, existing)

    def test_early_close_15_read_again(self):
        files, _ = archive("15")
        plan = reader.parse(files["c1-off/plan.json"])
        m = reader.parse(files["c1-off/phase.json"])["measurement"]
        with self.assertRaisesRegex(ValueError, "last completion before close"):
            reader.validate_dispatch(m["ledger"], m["dispatch"], plan["slots"])


class ArchivedOnTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        h6_archive.verify(HISTORY)
        cls.raw = h6_prefix.load_block(HISTORY, 1)
        cls.case = cls.raw

    def inspect(self, case, roster=None, window=None, commit=None):
        m = case.block["measurement"]
        diag = case.diag
        gate = reader.read(diag / f"h4-gate-{case.epoch+1:03}.json")
        if window is None:
            window = reader.read(diag / "window-001-measurement.json")
        leader = next(s for s, row in case.roster.items() if row["pid"] == case.leader_pid)
        local = dict(case.block, transport=m["transport"])
        # §156 block 1 recorded index 278 in the independent strict replay.
        expected_commit = 278
        return reader.inspect_marked(diag, local, {"measurement":{"ledger":m["phase"]}}, case.plan,
                                     case.roster if roster is None else roster, leader, window, gate, 12288,
                                     commit=expected_commit if commit is None else commit,
                                     processes=case.processes)

    def test_on_full_archived_block_joins_old_h6(self):
        result = self.inspect(self.case)
        self.assertEqual(result["paths"], 12288)
        self.assertEqual(result["later_context_acks"], 2)

    def test_wrong_read_index_rejected(self):
        with self.assertRaisesRegex(ValueError, "role epoch or index"):
            self.inspect(self.case, commit=1)

    def test_late_h6_path_rejected(self):
        with self.assertRaisesRegex(ValueError, "passes drain"):
            self.inspect(self.case, window={"drain_completed_observed_mono_ns":0})

    def test_duplicate_sdk_and_event_beyond_prefix(self):
        case = self.case
        b = deepcopy(case.block)
        b["measurement"]["transport"]["rows"].append(b["measurement"]["transport"]["rows"][0])
        with self.assertRaisesRegex(ValueError, "duplicate fixture identity"):
            self.inspect(replace(case, block=b))
        with self.assertRaisesRegex(ValueError, "unexpected issued prefix"):
            self.inspect(h6_prefix.model_prefix(case, 5000))


if __name__ == "__main__":
    unittest.main()
