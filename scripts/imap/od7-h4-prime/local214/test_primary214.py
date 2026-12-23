"""Cross-reader checks with frozen inputs and explicit, stopped controlled passports."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

import get214
import group214 as group
import primary214 as pc
from read_grid import read, canonical, digest
from test_get214 import example, encode_phase
from uap211 import publish

ROOT = Path(__file__).resolve().parents[4]/"target/od7-pipeline-075"


def scope(directory, paced=False):
    phase, c, _, _ = example(paced=paced)
    source = read(ROOT/"section-211/run-04/P/prefix.json")
    trial = source["preflight"]
    cmd = trial["command"]
    before = trial["published_before_ns"]
    inventory = read(ROOT/"section-213/inventory-02.json")
    machine = {k: inventory["inventory"][k] for k in ("machine_id_sha256", "boot_id_sha256")}
    c.update(machine, registration_sha256=cmd["registration_sha256"],
             valid_from_unix_ms=source["registration"]["not_before_unix_ms"],
             expires_unix_ms=source["registration"]["expires_unix_ms"])
    c["d1_reference"].update(machine)
    c["admission"]["d1_reference"].update(machine)
    phase.update(machine, registration_sha256=c["registration_sha256"])
    shift = before + 1_000_000_000
    offset = c["valid_from_unix_ms"] * 1_000_000 - before + 5_000_000_000
    for anchor in phase["clock"].values():
        anchor["mono_before_ns"] += shift
        anchor["mono_after_ns"] += shift
        anchor["unix_ns"] = offset + anchor["mono_before_ns"] + 40
    phase["ladder_origin_ns"] += shift
    c["ladder_origin_ns"] = phase["ladder_origin_ns"]
    for k in get214.WINDOWS:
        phase["windows"][k] += shift
    for row in reversed(phase["attempts"]) if paced else phase["attempts"]:
        for k in get214.TIMES:
            row[k] += shift
    for member, old in zip(c["connections"], source["roster"]["members"], strict=True):
        member.update(accepted_mono_ns=before+1, pid=old["pid"], process_start_ticks=old["start"])
    for label in ("connections_before", "connections_after"):
        phase[label]["observed_mono_ns"] += shift
        phase[label]["members"] = deepcopy(c["connections"])
    evidence = dict(status="observed", build_profile="clean_e", **machine,
                    registration_sha256=c["registration_sha256"], sdk_executable_sha256=c["executable_sha256"],
                    connections_sha256="e"*64, snapshot_mono_ns=before+2, connections=c["connections"])
    refs = {c["key"]: deepcopy(c["d1_reference"])}
    pins = dict(server_sha256=source["executable_sha256"], e_sha256=c["executable_sha256"],
                get_context_sha256=pc.context_pin(c["binding_sha256"], refs))
    group.seal_group(directory, mode="P", state=source, scope="controlled_only",
                     pins=pins, command=cmd, published_before_ns=before,
                     clock=dict(mono_before_ns=before+3, mono_after_ns=before+3, unix_ns=before+3+offset),
                     clock_origin=machine, environment=inventory, connections=evidence)
    book = pc.Book(directory, pc.file_hash(directory/"passport.json"))
    phase, c, raw, pin = encode_phase(phase, c)
    writer = get214.PhaseWriter(context=c, before_clock=phase["clock"]["before"],
                                connections=phase["connections_before"], ladder_origin_ns=c["ladder_origin_ns"])
    for name in get214.WINDOWS:
        writer.boundary(name, phase["windows"][name])
    for row in phase["attempts"]:
        writer.observe(row)
    data = writer.close(after_clock=phase["clock"]["after"], connections=phase["connections_after"])
    if data != (raw, pin):
        raise AssertionError("event writer changed primary data")
    return book, phase, dict(context=c, references=refs, raw_phase=raw, raw_sha256=pin)


def finish(book, count, exits=(0, 0, 0)):
    return book.finish(issued=count, confirmed=count, outstanding=0, graceful=True,
                       drained=True, data_present=True, exit_codes=list(exits))


def disk(book, raw):
    plan = {key:book.group[key] for key in ("machine_id_sha256", "boot_id_sha256")}
    volume = read(book.path/"environment-214.json")["inventory"]["volumes"]["journal"]
    plan.update(filesystem="ext4", device=volume["volume"], directory_sha256=volume["directory_sha256"],
                mount_sha256="9"*64, clock_origin_mono_ns=book.group["clock"]["mono_after_ns"]+1)
    before = dict(identity=deepcopy(plan), inode=25, separate_probe=True, mono_ns=0,
                  free_bytes=pc.RESERVE + 40_960_000, result_bytes_free=pc.RESERVE, size=0)
    after = dict(before, mono_ns=20_001, cleaned=True, size=40_960_000, free_bytes=pc.RESERVE)
    return dict(raw=raw, sha256=digest(raw), before=before, after=after, plan=plan)


def controlled(path, paced=False):
    book, phase, kwargs = scope(path, paced)
    raw = (ROOT/"section-214/fake-journal.csv").read_bytes()
    receipt = book.journal(**disk(book, raw))
    if receipt["status"] != "complete":
        raise AssertionError("controlled journal")
    row = book.get(**kwargs)
    if row["status"] != "complete":
        raise AssertionError(row["refusals"])
    pin = finish(book, len(phase["attempts"]))
    rows = pc.replay(path, pin)
    if [r["status"] for r in rows] != ["complete"] * 3:
        raise AssertionError("unexpected control result")
    return dict(scope="controlled_only", status="stopped", index_sha256=pin,
                journal_rows=receipt["raw"]["confirmed"], attempts=len(phase["attempts"]),
                scored=row["evidence"]["scored"], replies_in_drain=row["evidence"]["scored_replies_in_drain"])


class PrimaryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)

    def test_roundtrip(self):
        result = controlled(self.folder)
        self.assertEqual((result["scored"], result["replies_in_drain"]), (12000, 1))
        (self.folder/"primary/000001.json").write_bytes(b"{}")
        self.assertRaises((ValueError, KeyError), pc.replay, self.folder, result["index_sha256"])

    def test_out_of_order_r8(self):
        self.assertEqual(controlled(self.folder, paced=True)["scored"], 12000)

    def test_journal_from_wrong_clock(self):
        book, _, _ = scope(self.folder)
        options = disk(book, (ROOT/"section-214/fake-journal.csv").read_bytes())
        options["plan"]["clock_origin_mono_ns"] = 0
        self.assertRaisesRegex(ValueError, "journal_outside_group", book.journal, **options)
        self.assertTrue(book.stopped)

    def test_get_changed_phase_pin(self):
        book, _, args = scope(self.folder)
        row = book.get(**dict(args, raw_sha256="0"*64))
        self.assertEqual(row["status"], "stopped")
        self.assertRaises(ValueError, book.get, **args)
        saved = pc.replay(self.folder, finish(book, 0))
        self.assertEqual(saved[0]["source_pin"], "0"*64)
        self.assertEqual(saved[-1]["status"], "stopped")

    def test_registration_change_latches_refusal(self):
        book, _, args = scope(self.folder)
        args["context"]["expires_unix_ms"] += 1
        self.assertRaisesRegex(ValueError, "foreign_registration_interval", book.get, **args)
        args["context"]["expires_unix_ms"] -= 1
        self.assertRaisesRegex(ValueError, "no_advance", book.get, **args)
        rows = pc.replay(self.folder, finish(book, 0))
        self.assertEqual(rows[0]["refusals"], ["foreign_registration_interval"])

    def test_foreign_arm_set(self):
        book, _, args = scope(self.folder)
        c = args["context"]
        for ref in (c["d1_reference"], c["admission"]["d1_reference"], args["references"][c["key"]]):
            ref["plan_sha256"] = "0"*64
        self.assertRaisesRegex(ValueError, "changed_get_registration", book.get, **args)
        self.assertTrue(book.stopped)

    def test_group_clock_shift(self):
        book, phase, args = scope(self.folder)
        for anchor in phase["clock"].values():
            anchor["unix_ns"] += 1_000_000_000
        _, _, args["raw_phase"], args["raw_sha256"] = encode_phase(phase, args["context"])
        self.assertRaisesRegex(ValueError, "wrong_group_clock", book.get, **args)

    def test_same_pid_changed_birth_and_zero_reply(self):
        phase, context, _, _ = example()
        phase["connections_after"]["members"][2]["process_start_ticks"] += 1
        for expected in ("get_sdk_generation_changed", "get_attempt_clock"):
            _, _, raw, pin = encode_phase(phase, context)
            result = get214.phase_receipt(phase, context=context, raw_phase=raw, raw_sha256=pin)
            self.assertEqual(result["refusals"], [expected])
            phase["connections_after"]["members"] = deepcopy(context["connections"])
            row = phase["attempts"][0]
            row["sdk_start_ns"] = row["reply_ns"] = row["permit_ns"]

    def test_journal_failed_row_and_replaced_identity(self):
        book, _, _ = scope(self.folder)
        raw = (ROOT/"section-214/fake-journal.csv").read_bytes()
        for bad in (raw.replace(b",4096,true,", b",4095,true,", 1),
                    raw.replace(b",true,", b",false,", 1), raw.replace(b"0,0,", b"0,1,", 1)):
            self.assertIsNotNone(pc.journal_rows(bad, digest(bad))["refusal"])
        options = disk(book, raw)
        options["before"]["identity"]["device"] = "8:2"
        self.assertEqual(book.journal(**options)["status"], "stopped")
        rows = pc.replay(self.folder, finish(book, 0))
        self.assertEqual(rows[0]["plan"]["device"], options["plan"]["device"])
        self.assertNotEqual(rows[0]["before"]["identity"]["device"], rows[0]["plan"]["device"])

    def test_partial_r9_preserves_other_workers(self):
        state = read(ROOT/"section-211/run-04/P/prefix.json")
        group.seal_group(self.folder, mode="P", state=state, pins={"server_sha256":state["executable_sha256"]})
        book = pc.Book(self.folder, pc.file_hash(self.folder/"passport.json"))
        trial = state["preflight"]
        row = book.r9(trial["command"], trial["published_before_ns"],
                      {str(i):trial["receipts"][i] for i in [0,2]})
        self.assertEqual(row["refusals"], ["missing_slot_1", "stage_incomplete"])
        self.assertEqual(len(row["confirmed_ids"]), 4)
        self.assertRaises(ValueError, book.r9, {}, 0, {})
        rows = pc.replay(self.folder, finish(book, 1, (0,0,-9)))
        self.assertIn("shutdown_unproven", rows[-1]["refusals"])
        self.assertEqual(rows[0], row)

    def test_no_passport_or_stale_book(self):
        cb = pc.FixtureCallbacks(None)
        cb.book, _, _ = scope(self.folder)
        other = self.folder/"other"
        other.mkdir()
        cb.finish(other, {}, None)
        self.assertEqual(read(other/"receipts-214-failure.json")["reason"], "missing_startup_passport")
        self.assertIsNone(cb.book)

    def test_controller_prepares_and_finalizes_one_mode(self):
        state = read(ROOT/"section-211/run-04/P/prefix.json")
        def gate(folder, data, root, command, before):
            return group.seal_group(folder, mode="P", state=data, pins={"server_sha256":data["executable_sha256"]})
        cb = pc.FixtureCallbacks(gate)
        cb.prepare(self.folder, state, self.folder, None, None)
        pin = cb.finish(self.folder, state, self.folder)
        path = self.folder/"receipts-214"
        self.assertEqual(pc.replay(path, pin)[0]["confirmed_ids"], list(range(6)))
        self.assertEqual(list(self.folder.glob("*.json")), [])
        self.assertIsNone(cb.book)

    def test_malformed_worker_does_not_hide_others(self):
        state = read(ROOT/"section-211/run-04/P/prefix.json")
        group.seal_group(self.folder, mode="P", state=state, pins={"server_sha256":state["executable_sha256"]})
        book = pc.Book(self.folder, pc.file_hash(self.folder/"passport.json"))
        row = state["preflight"]
        results = {str(i):r for i,r in enumerate(row["receipts"])}
        results["0"] = {"unreadable_sha256":"a"*64}
        partial = book.r9(row["command"], row["published_before_ns"], results)
        self.assertEqual(partial["refusals"][0], "invalid_slot_0")
        self.assertEqual(sorted(partial["finishes_ns"]), ["1", "2"])
        self.assertEqual(len(partial["confirmed_ids"]), 4)
