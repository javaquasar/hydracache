"""Verify the frozen H4′ fixture overlays and the preserved wrong-leader control."""

import hashlib
import json
import unittest

import fixture_install as install


class FixtureTests(unittest.TestCase):
    def overlays(self, profile):
        source = install.DEV / f"input-{'plain' if profile == 'plain' else 'instrument'}"
        overlay = install.Overlay(source)
        install.fixture(overlay, profile)
        install.client_identity(overlay)
        install.start_order(overlay)
        return source, overlay

    def test_frozen_sources_and_mask_routing(self):
        for profile in ("plain", "instrumented"):
            source, overlay = self.overlays(profile)
            manifest = install.prepare(source, profile)
            self.assertEqual(manifest, install.prepare(source, profile))
            for name, digest in manifest["inputs"].items():
                self.assertEqual(hashlib.sha256((source / name).read_bytes()).hexdigest(), digest)
            self.assertEqual(set(manifest["sha256"]), set(overlay.outputs) | {install.TEMPLATE})
            fixture = overlay.outputs[install.AX42]
            self.assertIn("let marked = sensors.sdk();", fixture)
            self.assertIn("let capture_server = sensors.server();", fixture)
            self.assertIn("index,arm,sensors:Sensors::Off,count:cfg.warmup_operations", fixture)
            self.assertIn('fixed_probe.as_ref().filter(|_| marked)', fixture)
            self.assertIn('if sensors == Sensors::Server {\n            result["request_identities"]', fixture)
            self.assertIn("cfg.observation_sensors.expect", fixture)
            self.assertIn(install.ENVIRONMENT, fixture)
            if profile == "instrumented":
                self.assertIn("assert_eq!(expected_sensors, Sensors::Both", fixture)
                self.assertIn("od7_h5::begin_members", fixture)
                self.assertIn("od7_h5::flush_members", fixture)
            else:
                self.assertIn("if marked || sensors == Sensors::Server {", fixture)
                self.assertNotIn("else if sensors == Sensors::Server", fixture)

    def test_rejects_profile_mismatch_and_protects_frozen_inputs(self):
        for profile in ("plain", "instrumented"):
            source, _ = self.overlays(profile)
            other = "plain" if profile == "instrumented" else "instrumented"
            with self.assertRaisesRegex(ValueError, "does not match"):
                install.prepare(source, other)
            with self.assertRaisesRegex(ValueError, "disposable copy"):
                install.prepare(source, profile, apply=True)

    def test_frozen_wrong_leader_receipt_and_source_gate_precede_preload(self):
        data = (install.DEV.parent.parent / "section-160/paired-01-p/attempts"
                / "observation-c-c1-1/archive/data")
        evidence = data / "evidence"
        manifest = json.loads((evidence / "manifest.json").read_bytes())["files"]
        for name in ("owners-initial.json", "owners-reference.json", "verdict.json"):
            self.assertEqual(hashlib.sha256((evidence / name).read_bytes()).hexdigest(), manifest[name])
        initial = json.loads((evidence / "owners-initial.json").read_bytes())
        self.assertFalse(initial["passed"])
        self.assertIn("expected 2, observed 0", initial["error"])
        placement = initial["observation"]["Ok"]
        self.assertEqual(placement["leader_slot"], 0)
        reference = json.loads((evidence / "owners-reference.json").read_bytes())["reference"]
        self.assertEqual(reference["leader_slot"], 2)
        self.assertEqual(placement["owners"], reference["owners"])
        self.assertEqual(len(reference["owners"]), 271)
        verdict = json.loads((evidence / "verdict.json").read_bytes())
        self.assertEqual(verdict["attempted_blocks"], 0)
        self.assertFalse(verdict["passed"])
        self.assertFalse((evidence / "preload.json").exists())
        self.assertFalse(any(evidence.glob("block-*.json")))
        for profile in ("plain", "instrumented"):
            source, overlay = self.overlays(profile)
            owners = (source / install.SUPPORT / "imap_od7_fixed_owners.rs").read_text(encoding="utf-8")
            self.assertIn("if observed.leader_slot != expected.leader_slot {", owners)
            self.assertIn("|| observed.owners != expected.owners", owners)
            fixture = overlay.outputs[install.AX42]
            for gate in ('admission.check("initial", &fixture.cluster, &[]).await?;',
                         '.check("before-preload", &fixture.cluster, &registered)\n                .await?;'):
                self.assertLess(fixture.index(gate), fixture.index("planned::preload(&plan"))
            process = overlay.outputs[install.PROCESS]
            self.assertIn("let slot2 = spawn(2);\n    let slot0 = spawn(0);\n    let slot1 = spawn(1);", process)
            self.assertIn("vec![slot0, slot1, slot2]", process)


if __name__ == "__main__":
    unittest.main()
