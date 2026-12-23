"""No starts. Exercise refusal and cleanup using mock children and optional local receipts."""
import os
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import uap211 as ctl
from evidence211 import check_receipt, read, RESERVE


class StopTests(unittest.TestCase):
    def test_receipt_publication_never_replaces(self):
        with tempfile.TemporaryDirectory() as name:
            path = Path(name) / "first.json"
            ctl.publish(path, {"run": 1})
            with self.assertRaises(FileExistsError):
                ctl.publish(path, {"run": 2})
            self.assertEqual(read(path), {"run": 1})
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_reserve_both_filesystems(self):
        for left, right in ((RESERVE, RESERVE), (RESERVE - 1, RESERVE), (RESERVE, RESERVE - 1)):
            data = {"reserve": []}
            with patch.object(ctl.shutil, "disk_usage", side_effect=[Mock(free=left), Mock(free=right)]):
                if min(left, right) < RESERVE:
                    with self.assertRaisesRegex(ValueError, "reserve"):
                        ctl.reserve(data, "end", "a", "b")
                else:
                    ctl.reserve(data, "end", "a", "b")
                self.assertEqual(len(data["reserve"]), 1)

    def test_failed_markers_cannot_orphan_children(self):
        children = {i: Mock() for i in range(3)}
        for p in children.values():
            p.poll.return_value = None
            p.wait.return_value = -9
        with tempfile.TemporaryDirectory() as name:
            data = {}
            root = Path(name)
            with patch.object(Path, "touch", side_effect=OSError(28, "controlled refusal")):
                ctl.stop_and_reap(data, children, root, root)
            self.assertEqual(len(data["stop_errors"]), 2)
            for child in children.values():
                child.kill.assert_called_once()
                child.wait.assert_called_once()

    def test_stop_with_incomplete_prefix(self):
        with tempfile.TemporaryDirectory() as name:
            probe = Path(name)
            (probe / "results").mkdir()
            (probe / "results/0-1.json").touch()
            self.assertEqual(ctl.stopped_prefix(probe, {}, seconds=0), [0, 2])

    def test_directory_reuse_stops_before_execution(self):
        with tempfile.TemporaryDirectory() as name:
            with patch("sys.argv", ["controller", name, "--sha256", "e"*64, "--binary", "unused"]):
                with self.assertRaises(FileExistsError):
                    ctl.main()
            self.assertFalse(list(Path(name).iterdir()))

    def test_bad_image_stops_before_first_member(self):
        with tempfile.TemporaryDirectory() as name:
            dest = Path(name) / "attempt"
            with patch("sys.argv", ["controller", str(dest), "--sha256", "e"*64, "--binary", __file__]):
                with self.assertRaisesRegex(ValueError, "foreign executable"):
                    ctl.main()
            self.assertTrue((dest / "failure.json").is_file())
            self.assertFalse((dest / "U").exists())


@unittest.skipUnless(os.environ.get("OD7_211_RESULTS"), "no local §211 receipt directory")
class SavedGroupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(os.environ["OD7_211_RESULTS"])
        cls.pin = os.environ["OD7_211_BINARY_SHA256"]
        cls.rows = {m: read(cls.root / m / "prefix.json") for m in ctl.MODES}

    def test_all_states(self):
        result = ctl.replay(self.root, self.pin)
        self.assertEqual([g["probes"] for g in result["groups"]], [0, 0, 6])
        self.assertFalse(result["cost_accepted"])

    def test_mutated_preflights(self):
        def replace_epoch(row):
            row["snapshots"][1]["begin"][0]["leader"]["epoch"] += 1

        def flip_owner(row):
            p = row["snapshots"][1]["pages"][0][0]["partitions"][0]
            p["local_backup"] = not p["local_backup"]

        def swap_registration(row):
            row["registration"] = self.rows["A"]["registration"]

        changes = [
            ("foreign registration", swap_registration),
            ("stale epoch", replace_epoch), ("R11 mismatch", flip_owner),
            ("expired", lambda r: r["registration"].update(expires_unix_ms=r["end_ms"])),
            ("wrong digest", lambda r: r["snapshots"][1]["binary_sha256"].pop()),
            ("changed PID", lambda r: r["snapshots"][0]["members"][0].update(pid=0)),
            ("wrong term", lambda r: r["snapshots"][0]["end"][2]["leader"].update(term=2)),
            ("one snapshot", lambda r: r["snapshots"].pop()),
            ("duplicated snapshot", lambda r: r["snapshots"].__setitem__(1, r["snapshots"][0])),
            ("nonempty", lambda r: r["snapshots"][0]["pages"][1][0]["partitions"][2].update(certified_version=1)),
            ("listener", lambda r: r["s2"]["ready-2"].update(registration_sha256=None)),
            ("early exit", lambda r: r.update(exit_codes=[0, -9, -9])),
            ("signal failure", lambda r: r.update(stop_errors=[{"errno": 28}])),
            ("low space", lambda r: r["reserve"][1].update(private=RESERVE - 1)),
            ("wrong mode", lambda r: r.update(mode="A")),
            ("wrong phase", lambda r: r["preflight"]["command"].update(stage="measurement")),
            ("wrong command scope", lambda r: r["preflight"]["command"].update(registration_sha256="b"*64)),
            ("foreign command", lambda r: r["preflight"]["command"].update(run=11)),
            ("partial", lambda r: r["preflight"]["receipts"][1]["series"]["samples"].pop()),
            ("undrained", lambda r: r["preflight"]["receipts"][0].update(finish_ns=r["snapshots"][1]["end_ns"])),
            ("stopped", lambda r: r["preflight"]["receipts"][0]["series"].update(stopped="disabled")),
            ("wire", lambda r: r["preflight"]["receipts"][2]["series"]["samples"][1]["request"].pop()),
        ]
        for label, change in changes:
            with self.subTest(case=label):
                data = deepcopy(self.rows["P"])
                change(data)
                with self.assertRaises(ValueError):
                    check_receipt(data, "P", self.pin)

    def test_wrong_listener_or_unplanned_probes(self):
        for mode in ("U", "A"):
            with self.subTest(mode=mode):
                data = deepcopy(self.rows[mode])
                data["preflight"] = self.rows["P"]["preflight"]
                with self.assertRaisesRegex(ValueError, "inactive"):
                    check_receipt(data, mode, self.pin)
                data = deepcopy(self.rows[mode])
                data["s2"]["release-tick-1"].pop("registration_sha256")
                with self.assertRaisesRegex(ValueError, "marker"):
                    check_receipt(data, mode, self.pin)


if __name__ == "__main__":
    unittest.main()
