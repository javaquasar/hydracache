"""Exercise the series capacity gate with synthetic filesystem statistics."""

import json
from pathlib import Path
from stat import S_IFDIR
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import rv7_p3_space as space


class SpaceTests(unittest.TestCase):
    def setUp(self):
        self.work = Path("work")
        self.export = Path("export")

    def mock_volumes(self, devices, available, block_size=1):
        by_path = dict(zip((self.work, self.export), zip(devices, available)))

        def directory_stat(path):
            return SimpleNamespace(st_mode=S_IFDIR, st_dev=by_path[path][0])

        def filesystem_stat(path):
            blocks = by_path[path][1] // block_size
            return SimpleNamespace(f_bavail=blocks, f_bfree=blocks + 100_000,
                                   f_frsize=block_size, f_bsize=block_size * 2)

        stat_mock = patch.object(Path, "stat", autospec=True, side_effect=directory_stat)
        vfs_mock = patch.object(space.os, "statvfs", create=True, side_effect=filesystem_stat)
        stat_mock.start()
        vfs_mock.start()
        self.addCleanup(stat_mock.stop)
        self.addCleanup(vfs_mock.stop)

    def test_full_series_shared_volume_counts_reserve_once(self):
        required = (20 * (512 + 192 + 2) + 64) << 20
        self.mock_volumes((10, 10), (required, required), block_size=4096)
        report = space.require_space(self.work, self.export, 20)
        self.assertEqual(report, {
            "remaining": 20,
            "sufficient": True,
            "volumes": [{"device": 10, "roles": ["work", "export"],
                        "free_bytes": required, "required_bytes": required,
                        "reserve_bytes": 64 << 20, "shortfall_bytes": 0}],
            "work_bytes_per_position": 512 << 20,
            "export_bytes_per_position": 192 << 20,
            "journal_bytes_per_position_per_root": 1 << 20,
        })
        self.assertEqual(json.loads(json.dumps(report)), report)

    def test_last_position_requires_both_devices_and_both_reserves(self):
        work_required = (512 + 1 + 64) << 20
        export_required = (192 + 1 + 64) << 20
        self.mock_volumes((10, 11), (work_required, export_required))
        report = space.require_space(self.work, self.export, 1)
        self.assertEqual(report["remaining"], 1)
        self.assertEqual(report["volumes"], [
            {"device": 10, "roles": ["work"], "free_bytes": work_required,
             "required_bytes": work_required, "reserve_bytes": 64 << 20, "shortfall_bytes": 0},
            {"device": 11, "roles": ["export"], "free_bytes": export_required,
             "required_bytes": export_required, "reserve_bytes": 64 << 20, "shortfall_bytes": 0},
        ])

    def test_shared_volume_fails_on_either_paths_lower_available_space(self):
        required = (2 * (512 + 192 + 2) + 64) << 20
        self.mock_volumes((10, 10), (required - 1, required))
        report = space.estimate(self.work, self.export, 2)
        self.assertFalse(report["sufficient"])
        self.assertEqual(report["volumes"][0]["shortfall_bytes"], 1)
        with self.assertRaisesRegex(ValueError, rf"work/export device 10 requires {required} bytes, "
                                                rf"has {required - 1} bytes.*shortfall 1 bytes"):
            space.require_space(self.work, self.export, 2)

    def test_surplus_on_work_device_cannot_cover_short_export(self):
        work_required = (3 * (512 + 1) + 64) << 20
        export_required = (3 * (192 + 1) + 64) << 20
        self.mock_volumes((10, 11), (work_required + export_required, export_required - 1))
        report = space.estimate(self.work, self.export, 3)
        self.assertFalse(report["sufficient"])
        self.assertEqual([v["shortfall_bytes"] for v in report["volumes"]], [0, 1])
        with self.assertRaisesRegex(ValueError, rf"export device 11 requires {export_required} bytes, "
                                                rf"has {export_required - 1} bytes"):
            space.require_space(self.work, self.export, 3)

    def test_errors_include_all_deficient_devices(self):
        self.mock_volumes((10, 11), (0, 0))
        with self.assertRaisesRegex(ValueError, "work device 10.*export device 11"):
            space.require_space(self.work, self.export, 1)

    def test_invalid_remaining(self):
        for remaining in (0, 21, True, 1.0, "1"):
            with self.subTest(remaining=remaining):
                with self.assertRaisesRegex(ValueError, "integer from 1 to 20"):
                    space.estimate(self.work, self.export, remaining)

    def test_missing_and_nondirectory_paths(self):
        regular_file = Path(__file__)
        with self.assertRaisesRegex(ValueError, "work must be an existing directory"):
            space.require_space(regular_file / "missing", regular_file.parent, 1)
        with self.assertRaisesRegex(ValueError, "export must be an existing directory"):
            space.estimate(regular_file.parent, regular_file, 1)


if __name__ == "__main__":
    unittest.main()
