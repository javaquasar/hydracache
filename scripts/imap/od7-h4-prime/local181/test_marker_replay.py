import unittest

from marker_replay import RAW, datasets, digest
from marker_summary import p99, summarize, verify_series


LINE = b"1\tindex_done\t00000000000000000000000000000000\t8\n"
PROJECTED = dict(server_mono_ns=1, event="index_done", context="0" * 32, fields=["8"])


def marks(epoch, accumulated, rows):
    return dict(epoch=epoch, errors=[], rows=[dict(PROJECTED, slot=slot) for slot in range(3)],
                receipts=[dict(written=rows, dropped=0, total_file_bytes=accumulated)] * 3)


class ArchiveReplay(unittest.TestCase):
    def setUp(self):
        size = len(LINE)
        self.blocks = {0: None, 1: marks(3, size * 2, 2), 3: marks(7, size * 3, 1)}
        self.cpu = {1: [1, 2, 3], 3: [1, 2, 3]}
        self.raw = dict.fromkeys(RAW, LINE * 3)

    def test_complete_replay_preserves_duplicates_and_slices_by_byte_count(self):
        ordered = list(datasets(self.blocks, self.cpu, self.raw))
        for index, (window, body) in enumerate(ordered):
            slot = index % 3
            expected = LINE * (2 if index < 3 else 1)
            self.assertEqual(body, expected)
            self.assertEqual(window["pid"], slot + 1)
            self.assertEqual(window["sha256"], digest(expected))
            self.assertEqual(window["events"], {"index_done": len(body) // len(LINE)})

    def test_projection_preserves_missing_raw_row_in_separate_counter(self):
        window, body = next(datasets(self.blocks, self.cpu, {}))
        self.assertEqual(body, LINE)
        self.assertEqual(window["receipt_rows"], 2)
        self.assertEqual(window["exported_rows"], 1)
        self.assertEqual(window["receipt_bytes"], 2 * len(LINE))

    def test_raw_suffix_and_changed_pid_cannot_be_ignored(self):
        self.raw[RAW[0]] += LINE
        with self.assertRaisesRegex(ValueError, "unexamined raw suffix"):
            list(datasets(self.blocks, self.cpu, self.raw))
        self.cpu.pop(1)
        with self.assertRaisesRegex(ValueError, "missing or failed capture"):
            list(datasets(self.blocks, self.cpu, {}))

    def test_summary_rejects_duplicate_windows_and_uses_nearest_rank(self):
        series = dict(tag="bad", scope="complete_raw_tsv_section_162",
                      windows=[dict(block=1, slot=2)] * 12)
        with self.assertRaisesRegex(ValueError, "12 unique"):
            summarize(series, None)
        with self.assertRaisesRegex(ValueError, "missing or reordered"):
            verify_series([dict(tag="t05-server-legacy")], ["--scope", "raw"])
        self.assertEqual(p99(range(1, 101)), 99)
        self.assertEqual(p99((4, 8, 2)), 8)


if __name__ == "__main__":
    unittest.main()
