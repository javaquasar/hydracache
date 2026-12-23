from contextlib import redirect_stdout
from copy import deepcopy
from fractions import Fraction
import io
import json
import unittest
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZipFile

import environment213 as env


def inventory():
    cpus = list(range(10, 24))
    return {
        "platform": "linux", "kernel": "test", "machine_id_sha256": "a" * 64,
        "boot_id_sha256": "b" * 64, "observed_monotonic_ns": 10 * env.SECOND,
        "observed_realtime_ns": 20 * env.SECOND, "affinity": cpus,
        "topology": {str(cpu): [cpu - cpu % 2, cpu - cpu % 2 + 1] for cpu in cpus},
        "cgroup": {"hierarchy_root_visible": True, "at_mount_root": False,
                   "effective_cpus": cpus.copy(), "exclusive_cpus": cpus.copy(), "partition": "isolated",
                   "cpu_max_hierarchy": ["max 100000", "max 40000"]},
        "clock": {"implementation": "clock_gettime(CLOCK_MONOTONIC)", "monotonic": True,
                  "adjustable": False, "clocksource": "test"},
        "volumes": {name: {"filesystem": "ext4", "volume": "8:1",
                           "available_bytes": 4 * env.RESERVE_BYTES, "allocation_unit_bytes": 4096,
                           "read_only": False, "directory_writable": True} for name in env.OUTPUTS},
        "unavailable": [],
    }


def plan():
    return {
        "roles": dict(zip(env.ROLES, range(10, 24, 2))), "boot_id_sha256": "b" * 64,
        "registration": {"valid_from_ns": 20 * env.SECOND, "expires_ns": 1200 * env.SECOND},
        "timing_ns": {key: 50 * env.SECOND for key in env.TIMING},
        "ladder_rates_per_s": {"read_128": 1800, "read_4096": "3501/2", "write_128": 1000},
        "planned_bytes": {name: 2 * env.JOURNAL_PROBE_BYTES for name in env.OUTPUTS},
        "stop": {"require_terminal_data": True, "allow_killed_with_data": False},
    }


def native_zip(extra=None):
    buffer = io.BytesIO()
    with ZipFile(buffer, "w", compression=ZIP_DEFLATED) as archive:
        for name in env.ARCHIVE_ANCHORS:
            archive.writestr(name, b"x" * 3)
        archive.writestr("build/build.json", b"x" * 5)
        archive.writestr("d1/calibration/a/rows.json", b"x" * 5000)
        archive.writestr("d1/primary/b/rows.json", b"x" * 7000)
        archive.writestr("process/i5-native/c/phase.json", b"x" * 11)
        archive.writestr("process/results/d/0.json", b"x" * 13)
        if extra is not None:
            archive.writestr(extra, b"")
    return buffer


class EnvironmentTests(unittest.TestCase):
    def setUp(self):
        self.archive = native_zip()
        self.estimate = env.estimate_native_archive(self.archive)
        self.inventory = inventory()
        self.plan = plan()

    def assess(self):
        return env.assess_environment(self.inventory, self.estimate, self.plan)

    def test_zip_uses_member_sizes_and_never_opens_payload(self):
        with patch.object(ZipFile, "open", side_effect=AssertionError("opened a payload")):
            estimate = env.estimate_native_archive(self.archive)
        self.assertEqual(estimate["member_bytes"], {"d1": 12011, "get": 11, "r9": 19, "journal": 3})
        self.assertEqual(estimate["total_member_bytes"], 12044)
        self.assertTrue(estimate["model_estimate_only"])

    def test_archive_rejects_incomplete_and_unaccounted_members(self):
        with ZipFile(self.archive, "w") as archive:
            archive.writestr("journal.json", b"x")
        with self.assertRaisesRegex(ValueError, "incomplete_native_archive"):
            env.estimate_native_archive(self.archive)
        for name, cause in (("elsewhere.json", "unexpected"), ("d1/../outside", "invalid")):
            with self.subTest(name=name):
                with self.assertRaisesRegex(ValueError, cause):
                    env.estimate_native_archive(native_zip(extra=name))

    def test_combines_outputs_on_same_device_and_takes_minimum_free_sample(self):
        result = self.assess()
        self.assertIn("shared_volume_capacity_exceeded", result["refusals"])
        needed = 4 * 2 * env.JOURNAL_PROBE_BYTES + env.RESERVE_BYTES
        self.assertEqual(result["space"]["by_volume"]["8:1"]["required_bytes"], needed)
        for volume in self.inventory["volumes"].values():
            volume["available_bytes"] = needed + 1
        self.inventory["volumes"]["get"]["available_bytes"] = needed - 1
        self.assertIn("shared_volume_capacity_exceeded", self.assess()["refusals"])
        self.inventory["volumes"]["get"]["available_bytes"] = needed
        result = self.assess()
        self.assertEqual(result["refusals"], [])
        self.assertTrue(result["eligible_for_review"])
        self.assertFalse(result["measurement_allowed"])

    def test_reserve_applies_to_each_volume_and_model_floor_covers_journal_probe(self):
        self.plan = None
        self.inventory["volumes"]["journal"]["volume"] = "8:2"
        result = self.assess()
        space = result["space"]
        volumes = space["by_volume"]
        self.assertEqual(volumes["8:1"]["outputs"], ["d1", "get", "r9"])
        self.assertEqual(volumes["8:2"]["required_bytes"],
                         env.RESERVE_BYTES + env.JOURNAL_PROBE_BYTES + 3 + 4095)
        self.assertIn("environment_plan_unavailable", result["refusals"])
        self.assertIn("export_byte_plan_unavailable", result["refusals"])
        self.assertTrue(volumes["8:1"]["fits"])
        self.assertEqual(space["model_member_bytes"], self.estimate["member_bytes"])

    def test_bad_destination_cannot_supply_capacity(self):
        self.inventory["volumes"]["journal"] = {"error": "unsupported_filesystem"}
        self.inventory["volumes"]["d1"]["read_only"] = True
        result = self.assess()
        self.assertIn("journal_volume_unavailable", result["refusals"])
        self.assertIn("d1_destination_not_writable", result["refusals"])
        self.assertNotIn("journal", result["space"]["by_volume"]["8:1"]["outputs"])

    def test_journal_requires_ext4_even_with_enough_space(self):
        for volume in self.inventory["volumes"].values():
            volume.update(filesystem="xfs", available_bytes=8 * env.RESERVE_BYTES)
        result = self.assess()
        self.assertTrue(result["space"]["by_volume"]["8:1"]["fits"])
        self.assertEqual(result["refusals"], ["journal_filesystem_not_ext4"])
        self.assertFalse(result["eligible_for_review"])

    def test_smt_collision_unavailable_cpu_and_inherited_cgroup_quota(self):
        self.plan["roles"]["d1"] = 11
        self.plan["roles"]["r8"] = 8
        self.inventory["cgroup"]["cpu_max_hierarchy"][1] = "35000 40000"
        self.assertTrue({"role_smt_collision", "smt_topology_unavailable",
                         "unbounded_cpu_quota_unverified"} <= set(self.assess()["refusals"]))

    def test_cgroup_and_exclusive_sibling_evidence_required(self):
        self.inventory["cgroup"]["exclusive_cpus"].remove(11)
        self.inventory["cgroup"]["partition"] = "member"
        self.inventory["affinity"].remove(11)
        self.assertTrue({"exclusive_cgroup_unverified", "smt_core_not_exclusive",
                         "smt_siblings_outside_affinity"} <= set(self.assess()["refusals"]))

    def test_both_slot_rounding_bounds_at_and_beyond_limit(self):
        self.assertEqual(env.slot_counts(3125), (100_000, 100_000))
        almost = Fraction(3_125_000_000_001, 1_000_000_000)
        self.assertEqual(env.slot_counts(almost), (100_001, 100_000))
        self.plan["ladder_rates_per_s"]["read_128"] = str(almost * Fraction(5, 4))
        result = self.assess()
        self.assertIn("slot_ceiling_exceeded", result["refusals"])
        self.assertNotIn("slot_rounded_exceeded", result["refusals"])
        self.plan["ladder_rates_per_s"]["write_128"] = 6251
        self.assertIn("slot_rounded_exceeded", self.assess()["refusals"])
        self.assertEqual(env.slot_counts(2 * env.SECOND, 1), (2, 1))  # Last slot is exactly half up.

    def test_registration_must_cover_all_budgets_and_exclude_end(self):
        result = self.assess()
        total = result["timing"]["total_budget_ns"]
        self.assertEqual(total, (16 * 32 + 7 * 50) * env.SECOND)
        self.plan["registration"]["expires_ns"] = 20 * env.SECOND + total
        self.assertIn("registration_too_short", self.assess()["refusals"])
        self.plan["registration"]["expires_ns"] += 1
        self.assertNotIn("registration_too_short", self.assess()["refusals"])
        self.inventory["observed_monotonic_ns"] = self.plan["registration"]["expires_ns"]
        self.assertIn("registration_expired", self.assess()["refusals"])

    def test_registration_requires_observed_monotonic_timestamp(self):
        for volume in self.inventory["volumes"].values():
            volume["available_bytes"] = 8 * env.RESERVE_BYTES
        for invalid in (None, -1, True):
            with self.subTest(invalid=invalid):
                self.inventory["observed_monotonic_ns"] = invalid
                result = self.assess()
                self.assertEqual(result["refusals"], ["monotonic_observation_unavailable"])
                self.assertIsNone(result["timing"]["remaining_registration_ns"])
                self.assertFalse(result["eligible_for_review"])

    def test_short_registration_bad_clock_and_killed_with_data(self):
        self.plan["registration"]["expires_ns"] = 120 * env.SECOND
        self.plan["boot_id_sha256"] = "c" * 64
        self.plan["stop"]["allow_killed_with_data"] = True
        self.inventory["clock"]["implementation"] = "CLOCK_REALTIME"
        result = self.assess()
        self.assertTrue({"registration_too_short", "registration_boot_unverified",
                         "data_stop_policy_unavailable", "monotonic_clock_unverified"}
                        <= set(result["refusals"]))
        self.assertIn("confirmed_terminal_data_before_next_stage", result["runtime_requirements"])

    def test_cli_with_real_archive_metadata_and_controlled_inventory(self):
        directory = "/fixture/example"
        invocation = ["--native-zip", f"{directory}/primary.zip"]
        for name in env.OUTPUTS:
            invocation += [f"--{name}-dir", directory]
        stdout = io.StringIO()
        with (
            patch.object(env, "collect_inventory", return_value=deepcopy(self.inventory)),
            patch.object(env, "estimate_native_archive", return_value=self.estimate),
            redirect_stdout(stdout),
        ):
            self.assertEqual(env.main(invocation), 1)
        report = json.loads(stdout.getvalue())
        self.assertEqual(report["archive_estimate"], self.estimate)
        self.assertIn("environment_plan_unavailable", report["assessment"]["refusals"])
        self.assertNotIn(directory, stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
