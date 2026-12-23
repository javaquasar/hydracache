"""Local tests for the disposable full-C4 source overlay."""

import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest

from c4_177 import matrix
from c4_177c import entry


SCRATCH = matrix.SECTION / "section-177c" / "developer"
FIXED_POSITIONS = (
    "full-c4-b-128-1",
    "full-c4-e-128-1",
    "full-c4-e-4096-1",
    "full-c4-b-4096-1",
    "full-c4-b-4096-2",
    "full-c4-e-4096-2",
    "full-c4-e-128-2",
    "full-c4-b-128-2",
)


class EntryOverlay(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(parents=True, exist_ok=True)
        temporary = TemporaryDirectory(dir=SCRATCH)
        self.addCleanup(temporary.cleanup)
        self.tree = Path(temporary.name) / "tree"
        self.module = self.tree / entry.MODULE
        self.module.parent.mkdir(parents=True)
        self.adapter = (entry.HERE.parent / "c4_177a" / "adapter.rs").read_bytes()
        self.prior = (
            b"fn rows() { /* twelve positions for plan verification */ }\n"
            b"fn c4_177_contracts() { /* only the native plan exporter */ }\n"
            + entry.OLD_ENTRY
            + b" {\n    let native = load_issue(&output, &name, &cfg);\n"
            b"    coordinate_placement();\n    gate(&output, index, name);\n"
            b"    coordinate_placement();\n    coherent_pages(value);\n}\n"
            + self.adapter
        )
        self.module.write_bytes(self.prior)
        self.launcher = self.tree / entry.MODULE.parent.parent / "hc2_daemon_process.rs"
        self.launcher_input = b'            value_profile,\n            Path::new(env!("CARGO_BIN_EXE_hydracache-server")),'
        self.launcher.write_bytes(self.launcher_input)
        self.reference = self.module.with_suffix(".json")
        self.reference.write_bytes(b'{"approved_before":true}\n')
        self.receipt = self.tree / entry.PARENT_MANIFEST
        self.manifest = dict(
            adapter="c4-177a", runtime="s2-loopback", profile="P", map_sha256=matrix.MAP,
            local_only=True, qualification=False, authorized_stand_positions=0,
            test_files={
                entry.MODULE.as_posix(): matrix.digest(self.prior),
                self.launcher.relative_to(self.tree).as_posix(): matrix.digest(self.launcher_input),
            },
            adapter_sha256=matrix.digest(self.adapter),
        )
        self.save_manifest()

    def save_manifest(self):
        self.receipt.write_bytes(matrix.json_bytes(self.manifest))

    def test_only_the_entry_and_loader_in_the_diagnostic_copy_change(self):
        untouched = {path: path.read_bytes() for path in (self.receipt, self.reference, self.launcher)}
        installed = entry.install(self.tree)
        rendered = self.module.read_bytes()
        self.assertEqual(installed["entry"], "imap_od7::h4_ax42::c4_local::c4_177c_full")
        self.assertEqual(installed["runtime"], "s2-c4-full")
        self.assertEqual(json.loads(json.dumps(installed)), installed)
        self.assertEqual(installed["positions"], list(FIXED_POSITIONS))
        self.assertEqual(installed["changes"], {entry.MODULE.as_posix(): dict(
            before=matrix.digest(self.prior), after=matrix.digest(rendered))})
        self.assertEqual({path: path.read_bytes() for path in untouched}, untouched)
        self.assertEqual(rendered[:rendered.index(b"\n// Admission for")],
                         self.prior[:self.prior.index(entry.LOADER_START)].replace(entry.OLD_ENTRY, entry.NEW_ENTRY))
        self.assertEqual(rendered[rendered.index(entry.GATE_START):],
                         self.prior[self.prior.index(entry.GATE_START):])
        self.assertNotIn(entry.OLD_ENTRY, rendered)
        self.assertIn(b"fn c4_177a_rejects_retried_pages()", rendered)
        self.assertNotIn(b"@C4_FULL_REGISTRY@", rendered)

    def test_exact_full_registry_matches_eight_pinned_native_positions(self):
        entry.install(self.tree)
        body = self.module.read_bytes()
        raw = re.search(rb'const C4_FULL_REGISTRY: &str = r#"(.*?)"#;', body, re.DOTALL).group(1)
        registry = json.loads(raw)
        self.assertEqual([item["row"]["attempt_id"] for item in registry], list(FIXED_POSITIONS))
        self.assertEqual([item["row"]["ordinal"] for item in registry], list(range(4, 12)))
        for item, row in zip(registry, matrix.roster()[4:], strict=True):
            self.assertEqual(item["row"]["phase"], "full")
            self.assertEqual(item["row"]["order"], "ABBABAAB" if row.ordinal < 8 else "BAABABBA")
            self.assertEqual(item["row"]["warmup_operations"], 1024)
            self.assertEqual(item["row"]["operations_per_block"], 12288)
            self.assertEqual(item["configuration"] | {"row": item["row"]}, matrix.expected_inputs(row))
        self.assertEqual(len(matrix.roster()), 12)

    def test_package_pairs_the_relocated_harness_with_its_server(self):
        installed = entry.install_package(self.tree)
        rewritten = self.launcher.read_bytes()
        self.assertIn(b"std::env::current_exe().unwrap().parent().unwrap().parent().unwrap()", rewritten)
        self.assertIn(b'.join("hydracache-server")', rewritten)
        self.assertNotIn(b"CARGO_BIN_EXE_hydracache-server", rewritten)
        self.assertEqual(
            installed["changes"][self.launcher.relative_to(self.tree).as_posix()],
            dict(before=matrix.digest(self.launcher_input), after=matrix.digest(rewritten)),
        )
        self.assertEqual(len(installed["changes"]), 2)

    def test_fresh_override_refuses_reinstallation(self):
        entry.install(self.tree)
        installed = self.module.read_bytes()
        with self.assertRaisesRegex(ValueError, "parent module hash differs"):
            entry.install(self.tree)
        self.assertEqual(self.module.read_bytes(), installed)
        self.assertFalse(list(self.module.parent.glob(".c4-177c-*")))

    def test_altered_module_or_adapter_does_not_get_patched(self):
        mutated = self.prior.replace(b"page[", b"page  [")
        self.assertNotEqual(mutated, self.prior)
        self.module.write_bytes(mutated)
        with self.assertRaisesRegex(ValueError, "parent module hash differs"):
            entry.install(self.tree)
        self.manifest["test_files"][entry.MODULE.as_posix()] = matrix.digest(mutated)
        self.save_manifest()
        with self.assertRaisesRegex(ValueError, "parent loader or gates differ"):
            entry.install(self.tree)
        self.assertEqual(self.module.read_bytes(), mutated)

    def test_refuses_a_git_checkout_or_unapproved_manifest(self):
        git = self.tree / ".git"
        git.write_text("gitdir: existing-worktree\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "disposable diagnostic copy"):
            entry.install(self.tree)
        git.unlink()
        self.manifest["authorized_stand_positions"] = 4
        self.save_manifest()
        with self.assertRaisesRegex(ValueError, "locally sealed"):
            entry.install(self.tree)
        self.assertEqual(self.module.read_bytes(), self.prior)


if __name__ == "__main__":
    unittest.main()
