"""Verify failure on changed case inventories and re-sealed local registrations."""
import copy
from pathlib import Path
import shutil
import tempfile
import unittest

import audit as a
import matrix as m


ROOT = Path("target/od7-pipeline-075")
STAGE = ROOT / "section-176d"


class Audit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.trial = STAGE / "trial-01"
        cls.rows = m.catalog(STAGE / "rust02/export")
        cls.build = a.build_identity(STAGE)
        cls.reg = m.anchored(cls.trial, cls.rows, cls.build, a.OVERLAY, a.REGISTRY)

    def test_allowed_files(self):
        for rec in self.reg["entries"]:
            name = rec["case"]
            count = a.PARTIAL.get(name, len(self.rows[rec["position"]]["blocks"]))
            directory = self.trial / rec["group"] / name / "evidence"
            expected = a.evidence_names(name, count)
            with self.subTest(case=name):
                a.inventory(directory, expected | {"manifest.json"})
                self.assertEqual(expected, set(m.read(directory / "manifest.json")["files"]))
        with tempfile.TemporaryDirectory(dir=ROOT) as folder:
            root = Path(folder)
            m.save(root / "verdict.json", {"passed": True})
            m.save(root / "extra.json", {})
            # Even a complete checksum list may be for the wrong files.
            files = {f.name: m.sha(f) for f in root.iterdir()}
            m.save(root / "manifest.json", {"files": files})
            with self.assertRaisesRegex(ValueError, "inventory"):
                a.inventory(root, {"manifest.json", "verdict.json"})
            with self.assertRaisesRegex(ValueError, "inventory"):
                a.inventory(root, set(files) | {"manifest.json", "absent.json"})

    def test_declared_space_is_not_observation(self):
        p = self.rows["aa-1-original"]
        receipt = m.read(self.trial / "space-before.json")[p["position"]]
        a.verify_space(p, receipt)
        for key, value in [("origin", "synthetic"), ("free_bytes", 444596223),
                           ("limits", {"preflight": 0, "scratch": 0, "evidence": 0})]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                a.verify_space(p, receipt | {key: value})

    def test_registry_binding_after_reserialization(self):
        trial = self.trial
        got = m.reconstruct(trial, self.rows, self.build, self.reg["base"], a.OVERLAY)
        m.same(got, self.reg, "unexpected registry")
        for change in ("missing", "extra", "reversed", "issued", "legacy", "unknown", "digest", "overlay"):
            broken = copy.deepcopy(got)
            entries = broken["entries"]
            if change == "missing":
                del entries[-1]
            elif change == "extra":
                entries.append(entries[0])
            elif change == "reversed":
                entries[0], entries[1] = entries[1], entries[0]
            elif change == "issued":
                entries[1]["issued"] = True
            elif change == "legacy":
                broken["schema"] = "od7-176c-local"
            elif change == "unknown":
                entries[0]["case"] = "other"
            elif change == "digest":
                entries[0]["reference_sha256"] = entries[1]["reference_sha256"]
            else:
                broken["overlay_sha256"] = "0"*64
            with self.subTest(case=change), tempfile.TemporaryDirectory(dir=ROOT) as folder:
                root = Path(folder)
                shutil.copytree(trial / "registration", root / "registration")
                m.save(root / "registry.json", broken)
                with self.assertRaisesRegex(ValueError, "external registry pin"):
                    m.anchored(root, self.rows, self.build, a.OVERLAY, a.REGISTRY)
                with self.assertRaisesRegex(ValueError, "sealed roster"):
                    m.anchored(root, self.rows, self.build, a.OVERLAY, m.sha(root / "registry.json"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
