"""Only saved inputs and in-memory mutations. Never issue operations."""
from copy import deepcopy
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from zipfile import ZipFile

import export213 as export
from receipts213 import KEYS, d1

ROOT = d1.ROOT / "target/od7-pipeline-075"
DOC = d1.ROOT / "docs/testing/imap/0.75/od7-local-213"
PIN = "f47fd85c2752b639141e22c39a5740ea93225812c391268871040d9b940ebd9e"


class ExportTests(unittest.TestCase):
    def test_isolated_import(self):
        subprocess.run([sys.executable, "-B", "-c",
                        "import export213,sys; assert not [s for s in sys.modules if "
                        "s.startswith(('test_', 'model_', 'clock212','native212','cycle212','passport212'))]"],
                       cwd=Path(__file__).parent, check=True)

    def test_invalid_pin_retains_stop_and_cannot_overwrite(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
            out = Path(tmp)/"e"
            pin = export.export(ROOT, DOC/"passport.json", "0"*64, out)
            self.assertEqual(export.verify(out, pin)["stops"][0]["code"], "passport")
            self.assertRaises(FileExistsError, export.export, ROOT, DOC/"passport.json", PIN, out)
            (out/"other").touch()
            self.assertRaises(ValueError, export.verify, out, pin)

    def test_index_rejects_replaced_prefix(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
            out = Path(tmp)
            export.uap211.publish(out/"receipt.json", {"approved": False})
            export.uap211.publish(out/"index.json", dict(
                files={"receipt.json": d1.sha(out/"receipt.json")}, status="stopped",
                **export.NO_PUBLICATION))
            pin = d1.sha(out/"index.json")
            export.verify(out, pin)
            (out/"receipt.json").write_bytes(b"{}")
            self.assertRaises(ValueError, export.verify, out, pin)

    def test_passport_and_namespace(self):
        spec = d1.read_pin(DOC/"passport.json", PIN)
        export.validate_spec(spec)
        spec["archives"].append(spec["archives"][0])
        self.assertRaises(ValueError, export.validate_spec, spec)

    def test_empty_group_and_exact_expiry(self):
        spec = d1.read_pin(DOC/"passport.json", PIN)
        base = ROOT/"section-211"
        groups = export.read_preflight(base/"run-04", base/"daemon-04.gz", spec["uap"])["groups"]
        self.assertEqual([x["issued_gets"] for x in groups.values()], [0]*3)
        p = groups["P"]
        self.assertEqual(p["probe"]["confirmed_ids"], list(range(6)))
        self.assertEqual(len(p["probe"]["finishes_ns"]), 3)
        self.assertFalse(p["graceful_departure_proved"])
        self.assertRaises(ValueError, export.read_preflight, base/"run-01", base/"daemon-04.gz", spec["uap"])
        grid = dict(p, build_sha256=p["executable_sha256"], registration_sha256=p["registration"],
                    leader_slot=p["leader"], members=[dict(m, connection_generation=2, hc2_connections=1)
                                                     for m in p["members"]])
        timing = dict(fixed_windows_ns=10, total_budget_ns=50, remaining_registration_ns=51)
        def compare():
            return export.compare_group(p, dict(grid=grid), dict(timing=timing))
        self.assertEqual(compare(), [])
        timing["remaining_registration_ns"] = 50
        self.assertEqual(compare(), ["whole_group"])
        grid["members"][2].pop("connection_generation")
        self.assertIn("slot_2_sdk", compare())
        grid["members"][0]["process_start_ticks"] += 1
        self.assertIn("slot_0_process_start_ticks", compare())

    def test_journal_pairing_and_transfer(self):
        for g in d1.read_pin(DOC/"passport.json", PIN)["archives"]:
            root = ROOT/"section-189"
            process = root/"unpacked"/g["attempt"]
            disk = root/"d1"/("fsync-"+g["fsync"])
            manifest = d1.read_pin(root/f"manifest-{process.name}.json", g["manifest_sha256"])
            pin = manifest["fsync/fsync.json"]
            row = export.journal(disk, process, pin)
            self.assertEqual(row["journal_p99_ns"], {"04": 16521931, "05": 2845502}[process.name])
            self.assertRaises(ValueError, export.journal, disk,
                              process.parent/("05" if process.name == "04" else "04"), pin)


class ControlledLinks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base = ROOT/"section-212/native-03"
        spec = d1.read_pin(DOC/"passport.json", PIN)
        assert d1.sha(base/"primary.zip") == spec["environment"]["native_sha256"]
        cls.inputs = {}
        with ZipFile(base/"primary.zip") as z:
            def read(name):
                return d1.decode(z.read(name))
            import hashlib
            def pin(name):
                return hashlib.sha256(z.read(name)).hexdigest()
            binding = read("process/binding.json")
            plan = read("d1/plan.json")
            completed = read("d1/completed.json")
            grid = read("process/grid.json")
            machine = read("process/machine.json")
            source = {k: v for k,v in binding["d1"].items() if k != "binaries"}
            assert pin("d1/completed.json") == source["completed_sha256"]
            assert pin("d1/plan.json") == source["plan_sha256"]
            for i,key in enumerate(KEYS):
                prefix = "process/i5-native/" + key
                phase = read(prefix+"/phase.json")["measurement"]
                timer = phase["timer"]
                arms = {k:v for k,v in completed["receipts"].items()
                        if k.startswith("primary/"+key+"/") or k.startswith("calibration/"+key.split("-")[0]+"/")}
                reference = dict(source, cell=key, schema_version=2, arms=arms)
                campaign = dict(source=source, end_unix_ns=completed["end_unix_ns"],
                                cells={key:dict(reference=reference)})
                row = d1.decode((base/"summary.json").read_bytes())["group"]["cells"][key]
                cell = dict(get=row["get"], get_phase_sha256=pin(prefix+"/phase.json"),
                            timer_cpu=timer["thread"]["affinity"][0] if timer else None)
                seq = 8+3*i
                finishes = {str(s):read(f"process/results/{seq}-{s}.json")["finish_ns"] for s in range(3)}
                cls.inputs[key] = dict(key=key, binding=binding, pin=pin("process/binding.json"),
                                       plan=plan, campaign=campaign, grid=grid, admission=read(prefix+"/admission.json"),
                                       cell=cell, loaded=row["r9_loaded"], roles=dict(d1=7, r8=8),
                                       machine=machine, finishes=finishes)

    def test_all_six_field_matches_only(self):
        for data in self.inputs.values():
            self.assertTrue(export.check_link(**data))

    def test_reject_cross_binding(self):
        for path, replacement in [
                ("machine.boot_id_sha256", "0"*64), ("campaign.end_unix_ns", 10**12),
                ("admission.binding.d1_role","R"), ("admission.binding.d1_reference.cell","128-util_80"),
                ("admission.binding.phase_sha256","0"*64), ("pin","f"*64),
                ("roles.d1",6), ("cell.timer_cpu",7), ("grid.registration_sha256","e"*64),
                ("loaded.run",9), ("finishes.2",10**12), ("cell.get.release_window_ns",29_999_999_999)]:
            data = deepcopy(self.inputs["128-util_50"])
            cursor = data
            for part in path.split(".")[:-1]:
                cursor = cursor[part]
            cursor[path.split(".")[-1]] = replacement
            with self.subTest(path=path):
                self.assertRaises(ValueError, export.check_link, **data)
