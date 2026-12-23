"""Local controller tests. No SSH, privileges or workload are used."""

import io
import os
from pathlib import Path
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import od7_h4_ax42 as controller


def archive(path, files):
    with tarfile.open(path, "w:gz") as packed:
        for name, raw in files.items():
            row = tarfile.TarInfo(name)
            row.size = len(raw)
            packed.addfile(row, io.BytesIO(raw))


class RegistrationTests(unittest.TestCase):
    def test_exact_roster_and_comparison_dependencies(self):
        protocol = {"experiment": {"calibration": {"order": "ABBA", "operations_per_block": 1024, "warmup_operations": 271},
                                    "paired_order": ["ABBABAAB", "BAABABBA", "BAABABBA", "ABBABAAB"],
                                    "ops_per_measured_block": 12288, "warmup_operations": 1024},
                    "checks": {"diagnostic_threshold_ns": [877000, 888000]}}
        raw = controller.json_bytes(protocol)
        with patch.object(controller, "PROTOCOL_SHA", controller.digest(raw)):
            plan = controller.registration(raw)
            self.assertEqual(len(plan["attempts"]), 34)
            self.assertEqual(len(controller.registration(raw, True)["attempts"]), 35)
            self.assertEqual([row["slot"] for row in plan["attempts"]], list(range(34)))
            self.assertEqual([row["stage"] for row in plan["attempts"][:3]], ["calibration", "calibration", "aa"])
            self.assertEqual(plan["attempts"][2]["group"], "noop-c1-control")
            self.assertEqual(plan["attempts"][-1]["requires_gates"], ["get-tokio-aa", "get-linux-aa"])
            self.assertEqual(plan["limits"]["diagnostic_threshold_ns"], [877000, 888000])
            with self.assertRaisesRegex(ValueError, "signed-off"):
                controller.registration(raw + b"\n")


class SourceAndExportTests(unittest.TestCase):
    def test_minimal_allow_list_distinguishes_contracts_and_fixture_secrets(self):
        self.assertTrue(controller.source_name("docs/testing/imap/0.75/operation-contract.json"))
        self.assertTrue(controller.source_name("tools/long-run-supervisor-074/Cargo.toml"))
        self.assertTrue(controller.source_name("crates/hydracache-server/tests/support/imap_od7_h4.rs"))
        self.assertTrue(controller.source_name("crates/hydracache/tests/support/fault_injector.rs"))
        self.assertFalse(controller.source_name("crates/hydracache-server/tests/redis_mtls_074.rs"))
        self.assertFalse(controller.source_name("crates/hydracache-sandbox/.env"))
        self.assertFalse(controller.source_name("crates/hydracache-sandbox/.ssh/config"))
        self.assertFalse(controller.source_name("vendor/kube-client/src/client/tls.rs"))
        self.assertFalse(controller.source_name("docs/testing/imap/0.75/notes.md"))
        with self.assertRaisesRegex(ValueError, "relative"):
            controller.source_name("crates/../../example")

    def test_artifact_names_and_sensitive_content(self):
        for paths in (["evidence/file", "evidence/FILE"], ["evidence/file", "evidence/FILE/item"]):
            with self.assertRaisesRegex(ValueError, "colliding"):
                controller.portable_listing(paths)
        with self.assertRaisesRegex(ValueError, "relative"):
            controller.portable("evidence/CON.txt")
        self.assertTrue(controller.export_allowed("attempts", "evidence/block-000.json"))
        self.assertTrue(controller.export_allowed("attempts", "evidence/retained-server-marks.json"))
        self.assertFalse(controller.export_allowed("attempts", "evidence/trace/unknown.json"))
        self.assertFalse(controller.export_allowed("attempts", "evidence/private.pem"))
        with self.assertRaisesRegex(ValueError, "sensitive"):
            controller.evidence_digest(io.BytesIO(b"x" * (1024 * 1024 - 10) + b"-----BEGIN PRIVATE KEY-----"))

    def test_export_checks_hash_before_extracting(self):
        parent = Path(os.environ.get("OD7_AX42_TEST_TEMP", tempfile.gettempdir())).resolve()
        with tempfile.TemporaryDirectory(dir=parent, prefix="od7-h4-export-") as temporary:
            scratch = Path(temporary).resolve()
            self.assertEqual(scratch.parent, parent)
            request = {"session": "od7-h4-" + "0" * 24, "area": "attempts", "key": "trial-1"}
            name, raw = "evidence/block-000.json", b"{}\n"
            seal = controller.json_bytes({"schema_version": 1, **request,
                                          "files": {name: {"bytes": len(raw), "sha256": controller.digest(raw)}}})
            valid = scratch / "valid.tar.gz"
            archive(valid, {"export-receipt.json": seal, name: raw})
            result = controller.verify_export(valid, scratch / "valid", request)
            self.assertEqual(result["files_checked"], 1)
            self.assertEqual((scratch / "valid" / name).read_bytes(), raw)
            corrupt = scratch / "corrupt.tar.gz"
            archive(corrupt, {"export-receipt.json": seal, name: b"[]\n"})
            with self.assertRaisesRegex(ValueError, "SHA differs"):
                controller.verify_export(corrupt, scratch / "corrupt", request)
            self.assertFalse((scratch / "corrupt").exists())
            unsafe = scratch / "unsafe.tar.gz"
            archive(unsafe, {"export-receipt.json": seal, "../escape": raw})
            with self.assertRaisesRegex(ValueError, "relative"):
                controller.verify_export(unsafe, scratch / "unsafe", request)
            self.assertFalse((scratch / "unsafe").exists())


class RunGuardTests(unittest.TestCase):
    def test_execution_scope_preserves_previous_attempt_path(self):
        root = Path.cwd().resolve()
        self.assertEqual(controller.scoped(root, {}), root)
        self.assertEqual(controller.scoped(root, {"scope": "path-06-repeat"}), root / "campaigns" / "path-06-repeat")
        with self.assertRaisesRegex(ValueError, "invalid execution scope"):
            controller.scoped(root, {"scope": "../previous"})

    def test_host_namespace_is_rejected_before_ip_inspection(self):
        with patch.object(controller.os, "geteuid", return_value=0, create=True), \
                patch.object(controller, "current_inodes", return_value={"net": 20}), \
                patch.object(controller, "checked") as run:
            with self.assertRaisesRegex(ValueError, "host network namespace"):
                controller.namespace_guard(20)
            run.assert_not_called()

    def test_disk_guard_accounts_for_remaining_peak_and_drain(self):
        options = {"ext4_peak_bytes": 100, "drain_reserve_bytes": 20}
        baseline = controller.FLOOR + 120
        current = {"ext4_free_bytes": baseline - 50, "tmpfs_free_bytes": controller.SCRATCH_FLOOR}
        self.assertIsNone(controller.disk_stop(current, baseline, options))
        self.assertEqual(current["ext4_remaining_forecast"], 70)
        current = {"ext4_free_bytes": baseline - 101, "tmpfs_free_bytes": controller.SCRATCH_FLOOR}
        self.assertIn("ext4 reserve", controller.disk_stop(current, baseline, options))

    def test_grid_attestation_must_match_live_start_ticks_before_pinning(self):
        parent = Path(os.environ.get("OD7_AX42_TEST_TEMP", tempfile.gettempdir())).resolve()
        with tempfile.TemporaryDirectory(dir=parent, prefix="od7-h4-placement-") as directory:
            root = Path(directory)
            members = [{"slot": i, "pid": 21 + i, "grid_tid": 31 + i, "grid_start_ticks": 40,
                        "grid_attested_mono_ns": 10} for i in range(3)]
            request = root / "request.json"
            request.write_bytes(controller.json_bytes({"schema_version": 1, "harness_pid": 20, "members": members}))
            binary = {controller.HARNESS: "harness", controller.SERVER: "server"}
            with (patch.object(controller, "identity", return_value={"start_ticks": 41}),
                  patch.object(controller.time, "monotonic_ns", return_value=100),
                  patch.object(controller.os, "sched_setaffinity", create=True) as pin):
                with self.assertRaisesRegex(ValueError, "attestation"):
                    controller.placement("apply", request, root / "ready.json", 10, 10, 50, 20, binary)
                pin.assert_not_called()
                self.assertFalse((root / "ready.json").exists())


class CampaignTests(unittest.TestCase):
    def run_ledger(self, statuses):
        parent = Path(os.environ.get("OD7_AX42_TEST_TEMP", tempfile.gettempdir())).resolve()
        with tempfile.TemporaryDirectory(dir=parent, prefix="od7-h4-campaign-") as directory:
            root = Path(directory)
            passport = {key: "test" for key in ("protocol_sha256", "registration_sha256", "build_receipt_sha256", "controller_sha256")}
            passport["scope"] = "mock-scope"
            passport_file = root / "passport.json"
            passport_file.write_bytes(controller.json_bytes(passport))
            configs = [("a", "aa", []), ("b", "aa", [])]
            roster = [{"slot": i, "attempt_id": f"{group}-{j}", "group": group, "kind": "noop", "stage": stage, "requires_gates": gates}
                      for i, (group, stage, gates, j) in enumerate(
                          [(g, s, d, r) for g, s, d in configs for r in range(1, 5)] + [("ab", "comparison", ["a", "b"], 1)])]
            permit = {"schema_version": 1, "approved": True, "passport_sha256": controller.file_sha(passport_file),
                      "phase": "campaign", "first_slot": 0, "last_slot": 8, "budgets": {"noop": {
                          key: 12 for key in ("ext4_peak_bytes", "drain_reserve_bytes", "local_peak_bytes", "max_seconds", "drain_seconds")}}}
            permit_file = root / "permit.json"
            permit_file.write_bytes(controller.json_bytes(permit))
            args = SimpleNamespace(passport=passport_file, permit=permit_file, output=root)
            issued = []

            def conduct(args, passport, attempt, budget, stage, permit_sha, gates):
                issued.append(attempt["attempt_id"])
                status = statuses.get(attempt["attempt_id"], "verified")
                stage.mkdir()
                (stage / "analysis.json").write_bytes(controller.json_bytes({"status": status, "attempt_id": attempt["attempt_id"]}))
                (stage / "attempt-receipt.json").write_bytes(controller.json_bytes({"status": "completed"}))
                return status

            with (patch.object(controller, "frozen_passport", return_value=(passport, roster)),
                  patch.object(controller, "conduct_attempt", side_effect=conduct)):
                code = controller.local_campaign(args)
                with self.assertRaisesRegex(ValueError, "already resolved"):
                    controller.local_campaign(args)
            ledger = controller.load((root / "controller.json").read_bytes())
            return code, issued, ledger["attempts"]

    def test_statistical_miss_finishes_registered_controls_and_prevents_comparison(self):
        code, issued, ledger = self.run_ledger({"a-1": "not_admitted"})
        self.assertEqual(code, 0)
        self.assertEqual(issued, ["a-1", "a-2", "a-3", "a-4", "b-1", "b-2", "b-3", "b-4"])
        self.assertEqual(ledger[-1]["status"], "unissued")
        self.assertIn("not admitted", ledger[-1]["unissued_reason"])

    def test_technical_outcome_stops_all_subsequent_launches(self):
        code, issued, ledger = self.run_ledger({"a-2": "technical_stop"})
        self.assertEqual(code, 1)
        self.assertEqual(issued, ["a-1", "a-2"])
        self.assertEqual(ledger[2]["unissued_reason"], "stopped after a-2")


if __name__ == "__main__":
    unittest.main()
