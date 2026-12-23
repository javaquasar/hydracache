"""Use frozen S2/R11 observations and a controlled SDK transcript."""
from copy import deepcopy
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

PRIME = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PRIME/"local214"))
import group214 as group
import primary214 as primary
from evidence211 import canonical, check_receipt, digest, read
import uap211 as ctl

ARCHIVES = PRIME.parents[2]/"target/od7-pipeline-075"


class ConnectionOnlyTests(unittest.TestCase):
    def setUp(self):
        state = self.state = read(ARCHIVES/"section-211/run-04/P/prefix.json")
        self.second = state["snapshots"].pop()
        registration = digest(canonical(state["registration"]))
        state.update(connection_only=True, preflight=None, connection_open=None,
                     connection_close=None, connection_errors=[], issued_r9=0, r9_worker_enabled=False)
        end = state["snapshots"][0]["end_ns"]
        before = end+20
        valid = state["registration"]["not_before_unix_ms"] * 1_000_000
        wall = valid + 1_000_000_000
        self.clock = dict(mono_before_ns=before, unix_ns=wall, mono_after_ns=before+10)
        self.origin = {name: pin*64 for name, pin in (("machine_id_sha256", "a"), ("boot_id_sha256", "b"))}
        self.opener = dict(status="observed", build_profile="clean_e", registration_sha256=registration,
                           sdk_executable_sha256="e"*64, connections_sha256="c"*64,
                           snapshot_mono_ns=end+10, **self.origin,
                           connections=[dict(slot=row["slot"], pid=row["pid"], process_start_ticks=row["start"],
                               accepted_mono_ns=end+5, connection_generation=row["slot"]+41,
                               server_inode=131+row["slot"], client_inode=181+row["slot"])
                               for row in state["roster"]["members"]])
        self.closer = dict(deepcopy(self.opener), status="closed", terminal_sha256="8"*64, closed_sha256="9"*64,
                           closed_mono_ns=end+50, helper_exit=0)
        self.pins = dict(server_sha256=state["executable_sha256"], e_sha256="e"*64)
        self.destinations = {name: ARCHIVES for name in ("d1", "get", "r9", "journal")}

    def test_driver_validates_before_creating_path(self):
        with self.assertRaisesRegex(ValueError, "connection-only mode"):
            ctl.run_mode("P", None, None, None, connection_only=True)
        with self.assertRaisesRegex(ValueError, "connection-only mode"):
            ctl.run_mode("A", None, None, None, connection_only=True,
                         prepare_command=lambda: None, close_connection=lambda: None)

    def test_close_then_recheck_even_if_opening_failed(self):
        calls = []

        def prepare(command, before):
            self.assertIsNone(command)
            self.assertIsNone(before)
            calls.append("open")
            raise RuntimeError("controlled unavailable")

        def close(state, root):
            calls.append("close")
            return dict(status="stopped", reasons=["controlled_partial"])

        def snapshot(*args):
            calls.append("snapshot")
            return self.second

        with patch.object(ctl, "snapshot", snapshot):
            with self.assertRaisesRegex(ValueError, "proof incomplete"):
                ctl.connect_only(self.state, Path("private"), {}, "", prepare, close)
        self.assertEqual(calls, ["open", "close", "snapshot"])
        self.assertEqual(self.state["connection_errors"], ["opening_unproven", "closing_unproven"])
        self.assertIs(self.state["snapshots"][1], self.second)

    def complete_prefix(self):
        receipt = dict(connection_receipt=self.opener, clock=self.clock)
        with patch.object(ctl, "snapshot", return_value=self.second):
            ctl.connect_only(self.state, Path("private"), {}, "",
                             lambda *args: receipt, lambda *args: self.closer)
        return check_receipt(self.state, "P", self.pins["server_sha256"])

    def test_complete_rechecks_r11_and_no_issuance(self):
        self.assertEqual(self.complete_prefix()["sdk_disposition"], "closed")
        self.assertEqual(self.state["issued_r9"], 0)
        self.assertIsNone(self.state["preflight"])
        for field, altered in (("process_start_ticks", 999), ("connection_generation", 999), ("slot", 2)):
            with self.subTest(field=field):
                bad = deepcopy(self.state)
                bad["connection_close"]["connections"][0][field] = altered
                with self.assertRaisesRegex(ValueError, "identity changed"):
                    check_receipt(bad, "P", self.pins["server_sha256"])
        bad = deepcopy(self.state)
        bad["connection_close"]["closed_mono_ns"] = bad["snapshots"][1]["start_ns"]+1
        with self.assertRaisesRegex(ValueError, "lifecycle out of order"):
            check_receipt(bad, "P", self.pins["server_sha256"])
        bad = deepcopy(self.state)
        bad["connection_close"]["closed_mono_ns"] = 0
        with self.assertRaisesRegex(ValueError, "lifecycle out of order"):
            check_receipt(bad, "P", self.pins["server_sha256"])

    def test_gate_records_generation_without_measurement_permission(self):
        base = ARCHIVES/"section-215"
        base.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=base) as temp:
            directory = Path(temp)
            gate = group.CommandGate(pins=self.pins, destinations=self.destinations,
                                     connect_receipt=lambda *args: self.opener, connection_only=True)
            leaves = [member["leaf_sha256"] for member in self.state["registration"]["members"]]
            cb = primary.FixtureCallbacks(gate, close_receipt=lambda *args: self.closer)
            with patch.object(group.env, "collect_inventory", return_value=self.origin), \
                    patch.object(group.env, "assess_environment", return_value=dict(refusals=["isolated_cpu_unverified"])), \
                    patch.object(group, "capture_clock", return_value=self.clock), \
                    patch.object(group.ssl, "PEM_cert_to_DER_cert", side_effect=[bytes(row) for row in leaves]), \
                    patch.object(group, "digest", side_effect=lambda value: value.hex() if len(value) == 32
                                 else digest(value)):
                # In the saved registration the leaf fields are already SHA-256 digests.
                for slot in range(3):
                    (directory/f"{slot}.pem").write_text("controlled")
                result = cb.prepare(directory, self.state, directory, None, None)
            self.assertEqual(result["status"], "stopped")
            self.assertFalse(result["measurement_allowed"])
            self.assertIsNone(result["opening_command_sha256"])
            self.assertEqual(result["connection_receipt"], self.opener)
            self.assertEqual(cb.close_connection(self.state, directory), self.closer)
            with self.assertRaisesRegex(ValueError, "connection_only_scope"):
                cb.book.r9({}, 0, {})
            prefix_pin = cb.finish(directory, self.state, directory)
            rows = primary.replay(directory/"receipts-214", prefix_pin)
            self.assertEqual([row["kind"] for row in rows], ["refusal", "terminal"])
