"""Exercise the actual file callback with controlled saved receipt bytes."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import tempfile
import unittest

from sdk_adapter214 import SDKFileCallback
import test_sdk214


class SDKFileCallbackTests(unittest.TestCase):
    def setUp(self):
        helper = test_sdk214.ConnectReceiptTests()
        helper.setUpClass()
        grid, options = helper.control()
        self.grid = grid
        temporary = tempfile.TemporaryDirectory(dir=test_sdk214.ROOT/"section-214")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.directory = self.root/"sdk"
        self.directory.mkdir()
        state = self.state = dict(mode="P", registration={"id": "controlled-group"},
                                  roster=dict(members=options["expected_members"]))
        raw_registration = json.dumps(state["registration"], separators=(",", ":")).encode()
        (self.root/"registration.json").write_bytes(raw_registration)
        registration_pin = grid["registration_sha256"] = sha256(raw_registration).hexdigest()
        rows = [json.loads(row) for row in helper.raw.splitlines()]
        for row in rows:
            row["registration_sha256"] = registration_pin
        raw = b"".join(json.dumps(row).encode()+b"\n" for row in rows)
        (self.directory/"connect-194.jsonl").write_bytes(raw)
        self.callback = SDKFileCallback(
            self.directory,
            pins=dict(grid_sha256=self.save("connect-grid.json", grid),
                      connections_sha256=sha256(raw).hexdigest(),
                      server_sha256=grid["build_sha256"], e_sha256=grid["sdk_executable_sha256"]),
            machine_id_sha256=grid["machine_id_sha256"], boot_id_sha256=grid["boot_id_sha256"],
            clock=lambda: grid["snapshot_mono_ns"]+3,
        )

    def save(self, name, data):
        raw = json.dumps(data).encode()
        (self.directory/name).write_bytes(raw)
        return sha256(raw).hexdigest()

    def close_rows(self):
        terminal = dict(registration_sha256=self.grid["registration_sha256"],
                        snapshot_mono_ns=self.grid["snapshot_mono_ns"]+1,
                        issued_gets=0, release_eligible=False, members=deepcopy(self.grid["members"]))
        closed = dict(registration_sha256=terminal["registration_sha256"],
                      snapshot_mono_ns=self.grid["snapshot_mono_ns"]+2,
                      issued_gets=0, release_eligible=False, slots=[0, 1, 2],
                      client_inodes=sorted(r["connection_client_socket"]["inode"]
                                           for r in terminal["members"]))
        return terminal, closed

    def test_open_then_end_then_observed_close(self):
        opened = self.callback(self.state, self.root)
        self.assertEqual(opened["status"], "observed")
        self.assertEqual(len(opened["connections"]), 3)
        terminal, closed = self.close_rows()
        options = dict(terminal_sha256=self.save("connect-terminal.json", terminal),
                       closed_sha256=self.save("connect-closed.json", closed), helper_exit=0)
        self.assertEqual(self.callback(self.state, self.root)["reasons"], ["sdk_already_released"])
        final = self.callback.closed(self.state, self.root, **options)
        self.assertEqual(final["status"], "closed")
        self.assertFalse(final["measurement_allowed"])
        self.assertEqual(final["connections"], opened["connections"])
        self.assertEqual(self.callback.closed(self.state, self.root, **dict(options, helper_exit=-9))["reasons"],
                         ["sdk_helper_failed"])

    def test_missing_and_changed_end_evidence(self):
        terminal, closed = self.close_rows()
        terminal["members"][1]["pid"] += 1
        options = dict(terminal_sha256=self.save("connect-terminal.json", terminal),
                       closed_sha256="b"*64, helper_exit=0)
        self.assertEqual(self.callback.closed(self.state, self.root, **options)["reasons"],
                         ["sdk_source_not_regular"])
        options["closed_sha256"] = self.save("connect-closed.json", closed)
        self.assertEqual(self.callback.closed(self.state, self.root, **options)["reasons"],
                         ["changed_terminal_sdk_connection"])
        terminal, closed = self.close_rows()
        options["terminal_sha256"] = self.save("connect-terminal.json", terminal)
        closed["client_inodes"].pop()
        options["closed_sha256"] = self.save("connect-closed.json", closed)
        self.assertEqual(self.callback.closed(self.state, self.root, **options)["reasons"],
                         ["sdk_close_identity_changed"])
