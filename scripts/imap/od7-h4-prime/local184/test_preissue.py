"""Independent of the Rust tests. No network or process launches."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import preissue as gate
import register


class Preissue(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.stop = self.root / "STOP"
        self.spec = dict(position="local-check", execution_authorized=False, scope="expected_only",
                         primary=register.prior.owners()["primary"],
                         first_partition=register.prior.owners()["partitions"][0],
                         clk_tck=[100]*4, reactors=[1, 2, 3], reserved_pacer=4,
                         background=[0, 5, 6, 7], storage=["evidence", "temporary", "persistent"],
                         free_floor=64*1024**2)
        self.args = (self.root, self.spec, self.stop, self.root)

    @unittest.skipUnless(sys.platform == "linux", "Linux observations")
    def test_failed_registration_is_durable(self):
        target = self.root / "registration"
        sealed = self.root / "sealed"
        sealed.write_bytes(b"{}")
        args = (sealed, sealed, "0"*64, target)
        with self.assertRaisesRegex(ValueError, "sealed input hash"):
            gate.run(*args)
        self.assertEqual(gate.read(target / "refused.json")["checkpoint"], "registration")
        with self.assertRaises(FileExistsError):
            gate.run(*args)

    def test_exact_floor_missing_source_and_clock(self):
        data = dict(scope="controller_only", pid=1, start_ticks=1, clock_ns=1, netns=1,
                    clk_tck=100, user_ticks=0, system_ticks=0, allowed=list(range(8)),
                    volumes={k:dict(device=1, available=2**26, total=2**27) for k in self.spec["storage"]})
        self.assertEqual(gate.local_errors(self.spec, data), [])
        data["volumes"]["temporary"]["available"] -= 1
        data.pop("clk_tck")
        data["volumes"].pop("persistent")
        self.assertEqual(gate.local_errors(self.spec, data),
                         ["local clock", "local volume temporary", "local volume persistent"])

    def test_unavailable_source_preserves_claim(self):
        with patch.object(gate, "snapshot", side_effect=OSError):
            result = gate.refuse(*self.args)
        self.assertIn("unavailable OSError", result["reasons"])
        self.assertEqual(result, gate.recheck(self.root, self.spec))
        with self.assertRaises(FileExistsError):
            gate.refuse(*self.args)

    def test_terminal_substitution(self):
        with patch.object(gate, "snapshot", side_effect=OSError):
            result = gate.refuse(*self.args)
        path = self.root / self.spec["position"] / "receipt.json"
        path.write_text(json.dumps(dict(result, execution_authorized=True)))
        with self.assertRaisesRegex(ValueError, "terminal receipt"):
            gate.recheck(self.root, self.spec)

    def test_forged_cpu_and_receipt(self):
        with patch.object(gate, "snapshot", side_effect=OSError):
            gate.refuse(*self.args)
        path = self.root / self.spec["position"] / "events.jsonl"
        events = path.read_text().splitlines()
        events[0] = json.dumps(dict(json.loads(events[0]), clk_tck=1))
        path.write_text("\n".join(events))
        with self.assertRaisesRegex(ValueError, "event binding"):
            gate.recheck(self.root, self.spec)

    def test_missing_stop_directory(self):
        with self.assertRaises(FileNotFoundError):
            gate.cancelled(self.root / "gone/STOP")

    def test_used_position_and_tampered_specification(self):
        with patch.object(gate, "snapshot", side_effect=OSError):
            gate.refuse(*self.args)
        bad = dict(self.spec, first_partition=1000)
        with self.assertRaisesRegex(ValueError, "event binding"):
            gate.recheck(self.root, bad)

    def test_profile_requires_offline_and_release(self):
        for flag in ("--offline", "--release", "--no-run", "--locked"):
            cmd = ["cargo", "test", "--offline", "--release", "--no-run", "--locked"]
            cmd.remove(flag)
            with self.assertRaisesRegex(ValueError, "release recipe"):
                register.check_cargo(None, cmd, ())

    def test_reject_wrong_elf_and_replacement(self):
        path = self.root / "binary"
        path.write_bytes(b"\x7fELF" + bytes(32))
        pin = gate.digest(path)
        with self.assertRaisesRegex(ValueError, "x86_64 ELF"):
            register.validate_elf(path, pin)
        path.write_bytes(b"other")
        with self.assertRaisesRegex(ValueError, "executable hash"):
            register.validate_elf(path, pin)

    @unittest.skipUnless(sys.platform == "linux", "Linux observations")
    def test_actual_stop_at_first_id(self):
        result = gate.refuse(*self.args, prepare=Path.touch)
        self.assertEqual(result["reasons"][0], "STOP")
        self.assertEqual(result["checkpoint"], "preparing_first_warmup")
        self.assertEqual(result, gate.recheck(self.root, self.spec))
        self.assertEqual(result["issued_gets"], 0)
        with self.assertRaises(FileExistsError):
            gate.refuse(*self.args)

    @unittest.skipUnless(sys.platform == "linux", "Linux observations")
    def test_no_warmup_on_existing_stop(self):
        self.stop.mkdir()
        result = gate.refuse(*self.args)
        self.assertEqual(result["checkpoint"], "before_warmup")
        self.assertEqual(result["reasons"][0], "STOP")
        self.assertEqual(result, gate.recheck(self.root, self.spec))

    @unittest.skipUnless(sys.platform == "linux", "Linux observations")
    def test_linux_real_observation_cannot_supply_missing_cluster(self):
        result = gate.refuse(*self.args)
        self.assertEqual(result["reasons"], list(gate.ABSENT))
        self.assertFalse(result["execution_authorized"])
        self.assertEqual(result, gate.recheck(self.root, self.spec))


if __name__ == "__main__":
    unittest.main()
