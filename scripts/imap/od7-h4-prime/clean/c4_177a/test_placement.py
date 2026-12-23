"""Verify acceptance and refusal with complete local placement evidence fixtures."""

from functools import partial
import json
import os
from pathlib import Path
from shutil import copytree
import unittest

from c4_177 import matrix
from c4_177a import placement
from c4_177a.test_journal import Artifacts


ROW = matrix.roster()[0]
BG = [0, 5, 6, 7]


def _placement_fixture():
    harness = 100
    members = [dict(slot=slot, pid=200 + slot, grid_tid=300 + slot, grid_start_ticks=30 + slot,
                    grid_attested_mono_ns=500 + slot) for slot in range(3)]
    request = dict(schema_version=1, harness_pid=harness, members=members)
    auth_sha = matrix.digest(matrix.json_bytes(request))
    starts = {harness: 11, **{member["pid"]: 20 + member["slot"] for member in members}}
    processes = [dict(pid=harness, role="generator", slot=None)]
    processes.extend(dict(pid=member["pid"], role="member", slot=member["slot"]) for member in members)

    def handshake(post):
        grids = [
            dict(pid=member["pid"], tid=member["grid_tid"], start_ticks=member["grid_start_ticks"],
                 processor=member["slot"] + 1, mask=[member["slot"] + 1]) for member in members
        ]
        now = 2800 if post else 900
        return dict(schema_version=1, ok=True, request_sha256=auth_sha, buffer_mode_by_slot=[],
                    request_read_monotonic_ns=now, monotonic_ns=now + 5, after=grids,
                    before=grids if post else [dict(sample, processor=0, mask=BG) for sample in grids])

    def notes(post):
        now = 2700 if post else 800
        return dict(schema_version=1, method="executed_async_grid_drive", harness_pid=harness, accepted=True,
                    members=[dict(
                        slot=m["slot"], pid=m["pid"], sampled_mono_ns=now + m["slot"], selected={"Ok": m},
                        witness={"Ok": dict(schema_version=1, event="grid_drive_completed",
                                            pid=m["pid"], tid=m["grid_tid"], start_ticks=m["grid_start_ticks"],
                                            comm="hydracache-grid", observed_monotonic_ns=m["grid_attested_mono_ns"])},
                        tasks={"Ok": [dict(tid=m["grid_tid"], comm={"Ok": "hydracache-grid"},
                                           start_ticks={"Ok": m["grid_start_ticks"]}, wchan={"Ok": "ep_poll"})]},
                    ) for m in members])

    def task(tid, name, ticks, affinity, now):
        return dict(tid=tid, name={"Ok": name}, counters={"Ok": {"start_ticks": ticks}},
                    affinity={"Ok": affinity}, read_begin_mono_ns=now, read_end_mono_ns=now + 1)

    def snapshot(now, with_threads):
        result = []
        for index, process in enumerate(processes):
            pid = process["pid"]
            stamp = now + 9 * index
            tasks = [task(pid, "main", starts[pid], "0,5-7", stamp + 2)]
            if index:
                member = members[index - 1]
                tasks.append(task(member["grid_tid"], "hydracache-grid", member["grid_start_ticks"], str(index), stamp + 4))
                # Grid-name duplicates can exist on background CPUs.
                tasks.append(task(400 + index, "hydracache-grid", 40, "0,5-7", stamp + 6))
            result.append(dict(
                process=process, usage={"Ok": {"start_ticks": starts[pid]}},
                affinity={"Ok": "0,5-7"} if with_threads else None,
                threads={"Ok": tasks} if with_threads else None,
                read_begin_mono_ns=stamp, read_end_mono_ns=stamp + 1,
            ))
        return result

    data = {
        "request-before.json": request, "request-after.json": request,
        "place-before.json": handshake(False), "place-after.json": handshake(True),
        "placement-threads-admission.json": notes(False), "placement-threads-post.json": notes(True),
        "s2-admission.json": {"Ok": {"roster": dict(parent=harness, members=[
            dict(slot=member["slot"], pid=member["pid"], start=starts[member["pid"]]) for member in members
        ])}},
    }
    for index in range(len(ROW.order)):
        names = f"block-{index:03d}"
        data[f"{names}/local.json"] = dict(position=ROW.attempt_id, block_index=index, order=ROW.order)
        for offset, phase in enumerate(("warmup", "measurement")):
            stamp = 1000 + (index * 2 + offset) * 200
            data[f"{names}/{phase}.json"] = dict(
                passed=True, window_end_ns=50, phase={"elapsed_ns": 100},
                clock=dict(bridge_before_ns=stamp, start_mono_ns=stamp + 1,
                           bridge_after_ns=stamp + 2, start_lead_ns=0),
                resources=dict(before=snapshot(stamp - 40, True), window_end=snapshot(stamp + 53, False),
                               after=snapshot(stamp + 102, True)),
            )
    return data


def _replace(value, keys, replacement):
    for key in keys[:-1]:
        value = value[key]
    value[keys[-1]] = replacement


class PlacementReader(Artifacts):
    def write_fixture(self, directory, data):
        for name, value in data.items():
            path = directory / "evidence" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(matrix.json_bytes(value))

    def assert_rejected(self, name, message, change):
        source = self.path / name
        data = _placement_fixture()
        change(data)
        self.write_fixture(source, data)
        with self.assertRaisesRegex(ValueError, message) as raised:
            placement.verify(ROW, source)
        matrix.save(source / "refusal.json", dict(reason=str(raised.exception)))

    def test_complete_native_handshakes_and_phase_intervals(self):
        self.write_fixture(self.path, _placement_fixture())
        result = placement.verify(ROW, self.path)
        matrix.save(self.path / "result.json", result)
        self.assertTrue(result["passed"])
        self.assertEqual(result["measurement_windows"], 4)
        self.assertEqual(len(result["windows"]), 8)
        self.assertEqual(result["background_cpus"], BG)
        self.assertEqual([actor["tid"] for actor in result["reactors"]], [300, 301, 302])
        self.assertEqual([actor["cpu"] for actor in result["reactors"]], [1, 2, 3])
        self.assertEqual(result["windows"][-1], dict(
            block=3, phase="measurement", start_mono_ns=2401, window_end_mono_ns=2451, drain_end_mono_ns=2501,
        ))

    def test_missing_or_unmatched_placement_handshake(self):
        for name, reason, change in (
            ("missing", "incomplete S2 or placement evidence", lambda data: data.pop("place-after.json")),
            ("foreign-digest", "differs from the raw request", partial(
                _replace, keys=["place-after.json", "request_sha256"], replacement="0" * 64)),
            ("wrong-admission-mask", "identity or affinity differs", partial(
                _replace, keys=["place-before.json", "before", 2, "mask"], replacement=[3])),
            ("changed-reactor", "identity or affinity differs", partial(
                _replace, keys=["place-after.json", "after", 2, "tid"], replacement=333)),
            ("weak-post-mask", "identity or affinity differs", partial(
                _replace, keys=["place-after.json", "before", 0, "mask"], replacement=BG)),
            ("s2-pid", "PID differs from S2", partial(
                _replace, keys=["s2-admission.json", "Ok", "roster", "members", 1, "pid"], replacement=254)),
        ):
            with self.subTest(case=name):
                self.assert_rejected(name, reason, change)

    def test_rejects_missing_or_foreign_native_coordinate_evidence(self):
        for label, field, value, reason in (
            ("not-accepted", ["accepted"], False, "native grid witness was not accepted"),
            ("foreign-tid", ["members", 0, "tasks", "Ok", 0, "tid"], 399, "native task identity differs"),
            ("future-native-sample", ["members", 1, "sampled_mono_ns"], 3000, "outside its handshake"),
            ("foreign-witness", ["members", 2, "witness", "Ok", "pid"], 999, "witness identity differs"),
        ):
            with self.subTest(case=label):
                self.assert_rejected(label, reason, partial(
                    _replace, keys=["placement-threads-post.json", *field], replacement=value))

    def test_per_window_affinity_and_process_identity(self):
        for name, field, value, reason in (
            ("reactor-mask", ["before", 1, "threads", "Ok", 1, "affinity", "Ok"], "0,5-7",
             "phase reactor identity or affinity differs"),
            ("background-mask", ["after", 1, "threads", "Ok", 2, "affinity", "Ok"], "1",
             "phase background CPU affinity differs"),
            ("process-mask", ["before", 0, "affinity", "Ok"], "0-7", "background CPU affinity differs"),
            ("substituted-process", ["before", 0, "process", "pid"], 101, "process differs from S2"),
            ("changed-process-start", ["window_end", 2, "usage", "Ok", "start_ticks"], 50, "incarnation changed"),
            ("changed-reactor-start", ["after", 3, "threads", "Ok", 1, "counters", "Ok", "start_ticks"], 60,
             "phase reactor identity or affinity differs"),
            ("missing-thread-list", ["after", 0, "threads"], {"Err": "no stat"}, "task list is missing or failed"),
        ):
            with self.subTest(case=name):
                self.assert_rejected(name, reason, partial(
                    _replace, keys=["block-003/measurement.json", "resources", *field], replacement=value))

    def test_window_time_and_phase_membership(self):
        for name, field, value, reason in (
            ("missing-window", ["resources", "window_end"], [], "incomplete phase resource snapshot"),
            ("cpu-before-window-end", ["resources", "window_end", 0, "read_begin_mono_ns"], 2401,
             "process sample lies outside its interval"),
            ("cpu-after-post-placement", ["resources", "after", 3, "threads", "Ok", 1, "read_end_mono_ns"], 2701,
             "task sample lies outside its placement interval"),
            ("window-over-phase", ["window_end_ns"], 101, "phase placement interval is invalid"),
            ("overlapping-phases", ["clock", "bridge_before_ns"], 2100, "phase placement interval is invalid"),
        ):
            with self.subTest(case=name):
                self.assert_rejected(name, reason, partial(
                    _replace, keys=["block-003/measurement.json", *field], replacement=value))
        self.assert_rejected("missing-phase", "incomplete S2 or placement evidence",
                             lambda data: data.pop("block-003/measurement.json"))

    def test_duplicate_keys_in_placement_receipt(self):
        self.write_fixture(self.path, _placement_fixture())
        path = self.path / "evidence/place-before.json"
        receipt = json.loads(path.read_bytes())
        path.write_bytes(b'{"ok": false,' + matrix.json_bytes(receipt)[1:])
        with self.assertRaisesRegex(ValueError, "duplicate JSON key") as raised:
            placement.verify(ROW, self.path)
        matrix.save(self.path / "refusal.json", dict(reason=str(raised.exception)))


@unittest.skipUnless(os.environ.get("C4_177A_PLACEMENT_SOURCE"), "no local C4 capture was supplied")
class CapturedPlacement(Artifacts):
    def test_local_capture_and_refusals_on_copies(self):
        source = Path(os.environ["C4_177A_PLACEMENT_SOURCE"])
        verified = placement.verify(ROW, source)
        self.assertTrue(verified["passed"])
        self.assertEqual(verified["measurement_windows"], len(ROW.order))
        matrix.save(self.path / "capture-verified.json", verified)
        for label, reason, name, change in (
            ("missing-post", "incomplete S2 or placement evidence", "place-after.json", None),
            ("foreign-request", "differs from the raw request", "place-after.json",
             partial(_replace, keys=["request_sha256"], replacement="0" * 64)),
            ("post-sample-too-early", "outside its handshake", "placement-threads-post.json",
             partial(_replace, keys=["members", 1, "sampled_mono_ns"], replacement=1)),
            ("changed-process-start", "process incarnation changed", "block-003/measurement.json",
             partial(_replace, keys=["resources", "window_end", 1, "usage", "Ok", "start_ticks"], replacement=1)),
        ):
            with self.subTest(case=label):
                copy = self.path / label
                copytree(source / "evidence", copy / "evidence")
                path = copy / "evidence" / name
                if change is None:
                    path.unlink()
                else:
                    record = json.loads(path.read_bytes())
                    change(record)
                    path.write_bytes(matrix.json_bytes(record))
                with self.assertRaisesRegex(ValueError, reason) as raised:
                    placement.verify(ROW, copy)
                matrix.save(copy / "refusal.json", dict(reason=str(raised.exception)))


if __name__ == "__main__":
    unittest.main()
