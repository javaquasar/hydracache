"""Archived U/A/P evidence and command-boundary negative controls."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import group214 as group
from evidence211 import canonical, digest, read
from d1_211 import read_pin
import uap211 as ctl


ROOT = Path(__file__).resolve().parents[4]
ARCHIVES = ROOT/"target/od7-pipeline-075"
DOC = ROOT/"docs/testing/imap/0.75/od7-local-213"
RECEIPTS = ARCHIVES/"section-211/run-04"
TEST_OUTPUT = ARCHIVES/"section-214"


class SavedGroupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.spec = read(DOC/"passport.json")["uap"]
        cls.pin = cls.spec["daemon_sha256"]

    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=TEST_OUTPUT)
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)

    def state(self, mode="P"):
        return read_pin(RECEIPTS/mode/"prefix.json", self.spec["prefix_sha256"][mode])

    def seal(self, mode, state=None, **options):
        dest = self.folder / mode
        dest.mkdir(exist_ok=True)
        return group.seal_group(dest, mode=mode, state=state or self.state(mode),
                                pins={"server_sha256": self.pin}, **options)

    def test_three_archive_passports_stop_without_invented_boot(self):
        passports = [self.seal(m) for m in "UAP"]
        for passport in passports:
            mode = passport["mode"]
            self.assertEqual(passport["status"], "stopped")
            self.assertEqual(passport["scope"], "saved_archive")
            self.assertIn("retrospective_receipt", passport["refusals"])
            self.assertEqual(passport["r11"]["partitions"], 271)
            self.assertEqual([m["slot"] for m in passport["members"]], [0,1,2])
            self.assertIsNone(passport["machine_id_sha256"])
            self.assertIsNone(passport["boot_id_sha256"])
            self.assertIsNone(passport["connections"])
            self.assertIsNone(passport["opening_command_sha256"])
            self.assertEqual(group.verify_group(self.folder/mode/"passport.json",
                                                digest(canonical(passport))), passport)
        self.assertIsNone(passports[0]["registration_sha256"])
        self.assertNotEqual(passports[1]["registration_sha256"], passports[2]["registration_sha256"])
        self.assertTrue(all(m["tls_leaf_sha256"] for p in passports[1:] for m in p["members"]))

    def test_archive_cannot_attest_future_clock_or_command(self):
        with self.assertRaisesRegex(ValueError, "invented_archive_observation"):
            self.seal("P", clock=group.capture_clock())
        with self.assertRaisesRegex(ValueError, "invented_archive_observation"):
            self.seal("P", command=self.state()["preflight"]["command"])

    def test_archive_pid_and_registration_and_map_mutations(self):
        base = self.state()
        for attr, change in (
                ("pid", lambda s: s["roster"]["members"][2].__setitem__("pid", 123)),
                ("cert", lambda s: s["registration"]["members"][1]["leaf_sha256"].__setitem__(0, 0)),
                ("map", lambda s: s["snapshots"][0]["pages"][0][0]["partitions"][0].__setitem__("state", "present"))):
            with self.subTest(attr=attr):
                data = deepcopy(base)
                change(data)
                with self.assertRaises(ValueError):
                    self.seal("P", data)

    def test_native_passport_cannot_replace_or_relabel_saved_bytes(self):
        receipt = self.seal("P")
        path = self.folder/"P/passport.json"
        pin = digest(canonical(receipt))
        with self.assertRaises(FileExistsError):
            self.seal("P")
        group.verify_group(path, pin)
        path.write_bytes(canonical(dict(receipt, status="verified_empty_startup")))
        with self.assertRaises(ValueError):
            group.verify_group(path, pin)

    def test_p_before_command_stops_with_historical_environment(self):
        state = self.state()
        command = state["preflight"]["command"]
        before = state["preflight"]["published_before_ns"]
        source = read(ARCHIVES/"section-213/inventory-02.json")
        receipt = self.seal("P", state,
                           scope="local_empty_preflight", command=command, published_before_ns=before,
                           environment=source)
        self.assertEqual(receipt["opening_command_sha256"], digest(canonical(command)))
        self.assertIn("clock_bridge_unavailable", receipt["refusals"])
        self.assertIn("sdk_connection_generation_unobserved", receipt["refusals"])
        self.assertIn("cpu_roles_unavailable", receipt["refusals"])
        self.assertEqual(receipt["status"], "stopped")
        self.assertFalse(receipt["active_load"])

    def test_p_refuses_different_command_or_assessment(self):
        state = self.state()
        command = dict(state["preflight"]["command"], loaded=True)
        before = state["preflight"]["published_before_ns"]
        with self.assertRaisesRegex(ValueError, "first_command"):
            self.seal("P", state, scope="local_empty_preflight", command=command,
                      published_before_ns=before)
        source = read(ARCHIVES/"section-213/inventory-02.json")
        source["assessment"]["refusals"] = []
        with self.assertRaisesRegex(ValueError, "environment_assessment_changed"):
            self.seal("P", state, scope="local_empty_preflight",
                      command=state["preflight"]["command"], published_before_ns=before, environment=source)

    def test_environment_sidecar_keeps_backing_and_owner_stops(self):
        state = self.state()
        inventory = read(ARCHIVES/"section-213/inventory-02.json")
        self.assertEqual(inventory["inventory"]["volumes"]["journal"]["filesystem"], "ext4")
        receipt = self.seal("P", state, environment=inventory)
        path = self.folder/"P/passport.json"
        sidecar = path.with_name("environment-214.json")
        self.assertEqual(read(sidecar), inventory)
        self.assertIn("host_backing_capacity_unverified", receipt["refusals"])
        self.assertIn("owner_run_decision_absent", receipt["refusals"])
        self.assertEqual(group.verify_group(path, digest(canonical(receipt))), receipt)
        sidecar.write_bytes(canonical(dict(inventory, policy={})))
        with self.assertRaises(ValueError):
            group.verify_group(path, digest(canonical(receipt)))

    def test_expiry_excludes_exact_command_start(self):
        state = self.state()
        command = state["preflight"]["command"]
        before = state["preflight"]["published_before_ns"]
        expiry = state["registration"]["expires_unix_ms"] * 1_000_000
        bridge = dict(mono_before_ns=before, unix_ns=expiry-command["start_ns"]+before,
                      mono_after_ns=before)
        with self.assertRaisesRegex(ValueError, "group_outside_registration"):
            self.seal("P", state, scope="local_empty_preflight", command=command,
                      published_before_ns=before, clock=bridge)
        bridge["unix_ns"] -= 1
        receipt = self.seal("P", state, scope="local_empty_preflight", command=command,
                            published_before_ns=before, clock=bridge)
        self.assertEqual(receipt["status"], "stopped")
        self.assertEqual(receipt["clock"], bridge)

    def test_sdk_snapshot_inside_callback_and_get_context_pin(self):
        state = self.state()
        command = state["preflight"]["command"]
        before = state["preflight"]["published_before_ns"]
        inventory = read(ARCHIVES/"section-213/inventory-02.json")
        origin = {k: inventory["inventory"][k] for k in ("machine_id_sha256", "boot_id_sha256")}
        sdk, context = "c"*64, "d"*64
        pins = dict(server_sha256=self.pin, e_sha256=sdk, get_context_sha256=context)
        bridge_after_snapshot = before+2
        expiry = state["registration"]["expires_unix_ms"] * 1_000_000
        bridge = dict(mono_before_ns=bridge_after_snapshot, mono_after_ns=bridge_after_snapshot,
                      unix_ns=expiry-command["start_ns"]+bridge_after_snapshot-1)
        witness = dict(status="observed", build_profile="clean_e",
                       registration_sha256=command["registration_sha256"],
                       sdk_executable_sha256=sdk, **origin,
                       connections_sha256="e"*64, snapshot_mono_ns=before+1,
                       connections=[dict(slot=i, pid=m["pid"], process_start_ticks=m["start"],
                                         accepted_mono_ns=before+1, connection_generation=i+1,
                                         server_inode=i+200, client_inode=i+300)
                                    for i,m in enumerate(state["roster"]["members"])])
        receipt = group.seal_group(self.folder, mode="P", state=state, pins=pins,
                                   scope="local_empty_preflight", clock=bridge, clock_origin=origin,
                                   environment=inventory, command=command, published_before_ns=before,
                                   connections=witness)
        self.assertEqual(receipt["get_context_sha256"], context)
        self.assertEqual(receipt["connection_receipt"], witness)
        self.assertEqual(receipt["status"], "stopped")
        self.assertFalse(receipt["measurement_allowed"])
        self.assertIn("owner_run_decision_absent", receipt["refusals"])
        other = self.folder/"sdk-missing"
        other.mkdir()
        refused = group.seal_group(other, mode="P", state=state, pins=pins,
                                   scope="local_empty_preflight", clock=bridge, clock_origin=origin,
                                   environment=inventory, command=command, published_before_ns=before,
                                   connections={"status": "stopped", "reasons": ["foreign_sdk_terminal"]})
        self.assertIn("foreign_sdk_terminal", refused["refusals"])
        self.assertIsNone(refused["connections"])


class PreflightHookTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=TEST_OUTPUT)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.command_path = self.root/"probe/commands/0.json"
        self.command_path.parent.mkdir(parents=True)
        results = self.root/"probe/results"
        results.mkdir()
        self.reg = "a"*64
        from types import SimpleNamespace
        self.children = [SimpleNamespace(pid=i+12) for i in range(3)]
        self.workers = [dict(slot=i, pid=c.pid, registration_sha256=self.reg)
                        for i,c in enumerate(self.children)]
        for i, worker in enumerate(self.workers):
            ctl.publish(results/f"ready-{i}.json", worker)
            ctl.publish(results/f"0-{i}.json", worker)

    def test_hook_runs_before_first_command(self):
        def wait(paths, children, root):
            return [read(path) for path in paths]

        def seal(command, before):
            self.assertFalse(self.command_path.exists())
            self.assertFalse(command["loaded"])
            self.assertLess(before, command["start_ns"])
            ctl.publish(self.root/"passport.json", {"command": command})

        with patch.object(ctl, "wait", side_effect=wait):
            ctl.preflight(self.root, self.children, self.reg, prepare_command=seal)
        self.assertEqual(read(self.command_path), read(self.root/"passport.json")["command"])

    def test_refused_hook_preserves_stop_and_leaves_command_absent(self):
        def refuse(command, before):
            ctl.publish(self.root/"passport.json", {"status": "stopped"})
            raise ValueError("refused")
        with patch.object(ctl, "wait", return_value=self.workers):
            with self.assertRaisesRegex(ValueError, "refused"):
                ctl.preflight(self.root, self.children, self.reg, prepare_command=refuse)
        self.assertFalse(self.command_path.exists())
        self.assertEqual(read(self.root/"passport.json")["status"], "stopped")


class ConnectionBindingTests(unittest.TestCase):
    def test_controlled_sdk_readback_requires_distinct_inodes_and_matching_processes(self):
        boot, machine, registration, sdk = (c*64 for c in "abcd")
        members = [dict(slot=i, pid=i+42, start=i+100) for i in range(3)]
        witness = dict(status="observed", build_profile="clean_e", registration_sha256=registration,
                       sdk_executable_sha256=sdk, machine_id_sha256=machine, boot_id_sha256=boot,
                       connections_sha256="e"*64, snapshot_mono_ns=110,
                       connections=[dict(slot=i, pid=m["pid"], process_start_ticks=m["start"],
                                         accepted_mono_ns=90, connection_generation=i+1,
                                         server_inode=i+200, client_inode=i+300)
                                    for i,m in enumerate(members)])

        def verify(receipt):
            return group._checked_connections(receipt, members, sdk, machine, boot, registration, 100, 120)

        self.assertEqual([x["connection_generation"] for x in verify(witness)["connections"]], [1,2,3])
        for field in ("process_start_ticks", "pid", "connection_generation", "client_inode"):
            with self.subTest(field=field):
                copy = deepcopy(witness)
                copy["connections"][1][field] = (300 if field == "client_inode" else 0)
                with self.assertRaises(ValueError):
                    verify(copy)
        with self.assertRaisesRegex(ValueError, "connection_scope_changed"):
            verify(dict(witness, build_profile="H6"))
