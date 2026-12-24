"""Replay the preserved local fixed V2 controls without invoking the pipeline."""

from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

from rv7_p3_receipt import verify_position
from rv7_v2_export import manifest_digest


HERE = Path(__file__).resolve().parent
DEFAULT_ARCHIVES = HERE.parents[2] / "target/od7-pipeline-075/p3-v2-local-01/readback-01"
ARCHIVES = Path(os.environ.get("RV7_P3_RECEIPT_ARCHIVES", DEFAULT_ARCHIVES))


def _read(path):
    return json.loads(path.read_bytes())


def _write(path, obj):
    path.write_bytes(json.dumps(obj, separators=(",", ":")).encode() + b"\n")


def _rows(path):
    return [json.loads(row) for row in path.read_bytes().splitlines()]


def _write_rows(path, rows):
    path.write_bytes(b"".join(json.dumps(row).encode() + b"\n" for row in rows))


@contextmanager
def _restore(*paths):
    originals = [path.read_bytes() for path in paths]
    try:
        yield
    finally:
        for path, data in zip(paths, originals, strict=True):
            path.write_bytes(data)


class PositionReceiptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        names = ("sequential-accepted", "p3-accepted", "p3-second-copy", "p3-watch")
        if not all((ARCHIVES / f"{name}.zip").is_file() for name in names):
            raise unittest.SkipTest(f"local fixed V2 receipt archives unavailable at {ARCHIVES}")
        folder = TemporaryDirectory(prefix="rv7-p3-receipt-")
        cls.addClassCleanup(folder.cleanup)
        cls.base = Path(folder.name)
        for name in names:
            with ZipFile(ARCHIVES / f"{name}.zip") as archive:
                archive.extractall(cls.base / name)

    def verify(self, name, profile=None, destination=None):
        source = self.base / name
        if profile is None:
            profile = _read(source / "owner-comparison.json")
        return verify_position(source, source / "copy" if destination is None else destination, profile)

    def test_completed_positions_recompute_cells(self):
        for name, early in (("sequential-accepted", 0), ("p3-accepted", 1)):
            with self.subTest(name=name):
                result = self.verify(name)
                self.assertIs(result["simulated"], True)
                self.assertEqual(result["early_starts"], {"util_50": early, "util_80": early})
                self.assertEqual(tuple(result["cells"]), ("inflight_1", "util_50", "util_80"))
                for cell in result["cells"].values():
                    self.assertEqual((cell["rank"], cell["terminal"]), (9900, 10000))
                    self.assertGreater(cell["p99_ns"], 0)
                rows = _rows(self.base / name / "owner.jsonl")
                self.assertEqual(result["manifest_sha256"], rows[7]["receipt"]["manifest_sha256"])

    def test_q4_never_completes_position(self):
        for name in ("p3-second-copy", "p3-watch"):
            with self.subTest(name=name):
                with self.assertRaisesRegex(ValueError, "missing full V2 forced end"):
                    self.verify(name)

    def test_journal_requires_exact_sequence_and_final_confirmations(self):
        path = self.base / "p3-accepted" / "owner.jsonl"
        for change in (
            lambda rows: rows.insert(7, rows.pop(8)),
            lambda rows: rows[6].update(pid=rows[6]["pid"] + 1),
            lambda rows: rows[8].update(signal_sent=1),
            lambda rows: rows[9].update(returncode=-15),
            lambda rows: rows[-1]["termination"].reverse(),
            lambda rows: rows.append(rows[-1]),
        ):
            with self.subTest(change=change), _restore(path):
                rows = _rows(path)
                change(rows)
                _write_rows(path, rows)
                with self.assertRaisesRegex(ValueError, "V2 .*end|V2 owner journal"):
                    self.verify("p3-accepted")

    def test_profile_and_copy_identity(self):
        directory = self.base / "sequential-accepted"
        profile = _read(directory / "owner-comparison.json")
        with self.assertRaisesRegex(ValueError, "owner comparison mismatch"):
            self.verify("sequential-accepted", dict(profile, position=2))
        with self.assertRaisesRegex(ValueError, "independent evidence trees"):
            self.verify("sequential-accepted", destination=directory / "public")
        path = directory / "copy/comparison.json"
        with _restore(path):
            _write(path, dict(profile, position=2))
            with self.assertRaisesRegex(ValueError, "independent copies differ"):
                self.verify("sequential-accepted")

    def test_bad_terminal_event_and_active_client(self):
        directory = self.base / "p3-accepted"
        events = directory / "events.jsonl"
        with _restore(events):
            rows = _rows(events)
            row = next(row for row in rows if row["event"] == "terminal")
            row["id"] = 10000
            _write_rows(events, rows)
            with self.assertRaisesRegex(ValueError, "missing, duplicate or failed GET"):
                self.verify("p3-accepted")
        with _restore(events):
            with events.open("ab") as out:
                out.write(b'{"at_ns":0,"event":"complete"}\n')
            with self.assertRaisesRegex(ValueError, "late or reversed event"):
                self.verify("p3-accepted")
        final = directory / "final-counters.json"
        with _restore(final):
            data = _read(final)
            data["samples"][0]["slots"][1]["clients"]["total"]["pending_invocations"] = 1
            _write(final, data)
            with self.assertRaisesRegex(ValueError, "wrong connections or active invocations"):
                self.verify("p3-accepted")

    def test_wrong_mode_and_unbalanced_early_start(self):
        barriers = self.base / "p3-accepted" / "barriers.json"
        for field, value, reason in (
            ("enabled", 0, "wrong enabled gauge"),
            ("started_followers_before_head_ready_total", 2, "unbalanced pair counters"),
        ):
            with self.subTest(field=field), _restore(barriers):
                data = _read(barriers)
                data[5]["samples"][0]["slots"][0]["p3"][field] = value
                _write(barriers, data)
                with self.assertRaisesRegex(ValueError, reason):
                    self.verify("p3-accepted")

    def test_stop_marker_and_low_reserve(self):
        directory = self.base / "p3-accepted"
        marker = directory / "run/stop"
        marker.touch()
        try:
            with self.assertRaisesRegex(ValueError, "stop marker"):
                self.verify("p3-accepted")
        finally:
            marker.unlink()
        watch = directory / "watch.jsonl"
        with _restore(watch):
            rows = _rows(watch)
            rows[-1]["free"][2] = (64 << 20) - 1
            _write_rows(watch, rows)
            with self.assertRaisesRegex(ValueError, "watch reserve"):
                self.verify("p3-accepted")

    def test_recomputed_p99_rejects_self_consistent_false_summary(self):
        directory = self.base / "p3-accepted"
        name = "i5-native/128-util_50/summary.json"
        files = [directory / tree / name for tree in ("run", "public", "copy")]
        manifest_path = directory / "public-manifest.json"
        owner = directory / "owner.jsonl"
        with _restore(*files, manifest_path, owner):
            false_summary = _read(files[0])
            false_summary["p99_ns"] += 1
            for path in files:
                _write(path, false_summary)
            raw = files[0].read_bytes()
            manifest = _read(manifest_path)
            manifest = [[name, len(raw), sha256(raw).hexdigest()] if row[0] == name else row
                        for row in manifest]
            _write(manifest_path, manifest)
            rows = _rows(owner)
            rows[7]["receipt"].update(manifest=manifest, manifest_sha256=manifest_digest(manifest))
            _write_rows(owner, rows)
            with self.assertRaisesRegex(ValueError, "fixed cell summary: p99_ns mismatch"):
                self.verify("p3-accepted")


if __name__ == "__main__":
    unittest.main()
