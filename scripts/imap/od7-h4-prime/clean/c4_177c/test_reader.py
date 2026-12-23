"""Offline §177c controls with a disposable copy of a sealed local full position."""

from contextlib import contextmanager
from dataclasses import asdict
import csv
from pathlib import Path
import shutil
import tarfile
import tempfile
import unittest

from c4_177a import independent as raw, witness
from c4_177c import reader


SECTION = witness.matrix.SECTION
ORIGINAL = SECTION / "section-177a/cycle-04/coverage-04/raw/full-c4-b-128-1"
OUT = SECTION / "section-177c/tester"


def write(path, value):
    path.write_bytes(raw.canonical(value))


@contextmanager
def temporary_record(path, value):
    original = path.read_bytes()
    write(path, value)
    try:
        yield
    finally:
        path.write_bytes(original)


class ReaderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        OUT.mkdir(exist_ok=True, parents=True)
        sandbox = tempfile.TemporaryDirectory(dir=OUT, prefix="reader-")
        cls.addClassCleanup(sandbox.cleanup)
        root = Path(sandbox.name).resolve()
        cls.source = root / "raw" / ORIGINAL.name
        cls.folder = root / "journal" / ORIGINAL.name
        cls.folder.mkdir(parents=True)
        shutil.copytree(ORIGINAL, cls.source)
        (cls.source / "confirmed.json").unlink()

        cls.request = raw.read(cls.source / "reserved.json")
        del cls.request["key"]
        cls.request.update(runtime=reader.RUNTIME, local_only=False, stand_authorized=True)
        cls.request["key"] = raw.digest(raw.canonical(cls.request))
        sha = raw.digest(raw.canonical(cls.request))
        write(cls.source / "reserved.json", cls.request)
        write(cls.folder / "reservation.json", dict(
            ordinal=0, attempt_id=cls.source.name, key=cls.request["key"], request_sha256=sha,
            registry_sha256="b"*64, previous_confirmation_sha256=None))

        cls.evidence = cls.source / "evidence"
        issue = cls.evidence / "issue-consumed.json"
        write(issue, raw.read(issue) | dict(runtime=reader.RUNTIME, issue_sha256=sha,
                                          key=cls.request["key"], stand_authorized=True))
        net = cls.evidence / "netns.json"
        write(net, raw.read(net) | dict(scope=reader.SCOPE, local_only=False, stand_authorized=True))
        for path in cls.evidence.glob("block-*/gate-*.json"):
            write(path, raw.read(path) | dict(key=cls.request["key"]))

        space_path = cls.evidence / "resources.json"
        space = raw.read(space_path)
        # Exact boundary controls for the additional volume and the full working envelope.
        space["required"] = reader.MINIMUM_SPACE
        space["samples"][0][-2:] = [reader.MINIMUM_SPACE] * 2
        space["binary_space"] = [[s[0], s[0], 64*reader.MIB] for s in space["samples"]]
        write(space_path, space)

        files = raw.inventory(cls.source)
        (cls.source / "SHA256SUMS").write_text(
            "".join(f"{h}  {name}\n" for name, (_, h) in sorted(files.items())
                    if name not in ("reserved.json", "SHA256SUMS")), encoding="utf-8")
        files = raw.inventory(cls.source)
        dest = cls.folder / "export"
        dest.mkdir()
        archive, receipt, model = (dest / name for name in raw.EXPORT_NAMES)
        write(model, witness.make_model(reader.ROWS[cls.source.name], cls.source))
        with tarfile.open(archive, "x:gz", compresslevel=2) as packed:
            for name in sorted(files):
                packed.add(cls.source / name, arcname=name, recursive=False)
        write(receipt, dict(schema=1, attempt_id=cls.source.name, key=cls.request["key"], request_sha256=sha,
                            native_sha256=cls.request["native_sha256"], archive_bytes=archive.stat().st_size,
                            archive_sha256=raw.sha(archive), model_sha256=raw.sha(model), files=files,
                            complete=True, local_only=False, stand_authorized=True, qualification=False))
        cls.response = dict(attempt_id=cls.source.name, key=cls.request["key"], request_sha256=sha,
                            status="delivered", local_only=False, receipt_sha256=raw.sha(receipt))

    def test_full_fixture_and_exact_reserves_before_confirmation(self):
        result = reader.check(self.source, self.request, self.folder, self.response)
        self.assertTrue(result["passed"] and result["network"]["passed"])
        self.assertEqual((result["confirmed_phases"], result["map_observations"]), (16, 27))
        self.assertEqual(sum(p["count"] for p in result["phases"]), 106_496)
        self.assertEqual(len(result["network"]["windows"]), 8)
        self.assertEqual(result["space"]["required_bytes"], 2_717_908_992)
        self.assertEqual(result["space"]["binary_free_bytes"], 64 << 20)
        self.assertEqual(result["space"]["minimum_free_bytes"], 2_717_908_992)
        self.assertFalse((self.folder / "confirmation.json").exists())
        self.assertEqual(len(result["ranks"]), 8)
        by_arm = [r for r in result["ranks"] if r["role"] == "all"]
        self.assertEqual([(r["arm"], r["count"], r["rank"]) for r in by_arm],
                         [("A", 49_152, 48_661), ("B", 49_152, 48_661)])
        for arm in "AB":
            self.assertEqual(result["drain"][arm]["all"]["count"], 49_152)
            self.assertGreater(result["drain"][arm]["all"]["completed_after_window"], 0)
        reference = SECTION / "section-177a/isolated-replay-01/ranks.csv"
        with reference.open(newline="", encoding="utf-8") as file:
            table = [r for r in csv.DictReader(file) if r["position"] == self.source.name]
        self.assertEqual([{k: str(v) for k,v in r.items()} for r in result["ranks"]], table)
        write(OUT / "reader-full-position.json", result)

    def test_short_position_and_scope_are_rejected(self):
        other = self.request | dict(attempt_id="cal-c4-b-128-1")
        with self.assertRaisesRegex(ValueError, "eight ordered full positions"):
            reader.check(self.source, other, self.folder, {})
        with self.assertRaisesRegex(ValueError, "full-series request scope"):
            reader.check(self.source, self.request | dict(runtime="s2-c4-short"), self.folder, {})

    def test_wrong_reservation_uses_matrix_ordinal(self):
        path = self.folder / "reservation.json"
        with temporary_record(path, raw.read(path) | dict(ordinal=4)):
            with self.assertRaisesRegex(ValueError, "reservation is not bound"):
                reader.check(self.source, self.request, self.folder, {})

    def test_full_position_requires_preceding_confirmation_after_first(self):
        for row in reader.ROWS.values():
            with self.subTest(row=row.attempt_id):
                source = self.source.parent / row.attempt_id
                folder = self.folder.parent / row.attempt_id
                package = raw.read(self.source / "reserved.json")
                expected = witness.matrix.expected_inputs(row)
                del expected["row"]
                package.update(attempt_id=row.attempt_id, row=asdict(row), configuration=expected)
                del package["key"]
                package["key"] = raw.digest(raw.canonical(package))
                source.mkdir(exist_ok=True)
                folder.mkdir(exist_ok=True)
                if row.ordinal == 4:
                    continue
                write(source / "reserved.json", package)
                reservation = dict(ordinal=row.ordinal-4, attempt_id=row.attempt_id, key=package["key"],
                                   request_sha256=raw.digest(raw.canonical(package)), registry_sha256="b"*64,
                                   previous_confirmation_sha256="a"*64)
                write(folder / "reservation.json", reservation)
                self.assertEqual(reader.check_request(source, package, folder)[0], row)
                with temporary_record(folder / "reservation.json",
                                      reservation | dict(previous_confirmation_sha256=None)):
                    with self.assertRaisesRegex(ValueError, "reservation is not bound"):
                        reader.check_request(source, package, folder)

    def test_late_owner_observation_rejects_retry(self):
        path = self.evidence / "block-007/owners-after.json"
        record = raw.read(path)
        record["Ok"]["observation"]["pages"][2]["conflicts"] = 1
        plan = raw.read(self.evidence / "block-000/plan.json")
        with temporary_record(path, record):
            with self.assertRaisesRegex(ValueError, "ownership conflict|owner pagination retried"):
                reader.check_maps(self.evidence, plan, self.request["row"]["order"])

    def test_final_sample_failure_is_refused_even_when_native_exit_was_zero(self):
        marker = self.evidence / "final-sample-error.json"
        write(marker, dict(reason="terminal sample fault"))
        try:
            with self.assertRaisesRegex(ValueError, "final resource sampling failed"):
                reader.check_primary(self.source, self.request, reader.ROWS[self.source.name], "0"*64)
        finally:
            marker.unlink()

    def test_minus_one_byte_fails_on_either_volume(self):
        path = self.evidence / "resources.json"
        namespace = raw.read(self.evidence / "netns.json")
        pids = [p[0] for p in namespace["processes"]["before"]]
        for field,index,expected in (("samples", 4, "space or namespace sample coverage"),
                                     ("binary_space", 2, "binary volume reserve")):
            with self.subTest(field=field):
                bad = raw.read(path)
                bad[field][0][index] -= 1
                grid = dict(admitted_mono_ns=bad["samples"][0][1], post_mono_ns=bad["samples"][-1][0])
                with temporary_record(path, bad):
                    with self.assertRaisesRegex(ValueError, expected):
                        reader.check_resources(self.evidence, grid, [], pids, reader.PORTS)

    def test_cpu_window_begin_one_ns_inside_clock_uncertainty(self):
        path = self.evidence / "block-000/warmup.json"
        data = raw.read(path)
        first = min(data["resources"]["window_end"], key=lambda item: item["read_begin_mono_ns"])
        clock = data["clock"]
        first["read_begin_mono_ns"] = (clock["bridge_after_ns"] + clock["start_lead_ns"] +
                                       data["window_end_ns"] - 1)
        with temporary_record(path, data):
            with self.assertRaisesRegex(ValueError, "CPU sample crossed"):
                reader.check_primary(self.source, self.request, reader.ROWS[self.source.name],
                                     self.response["request_sha256"])

    def test_wrong_response_key_is_refused_before_primary_metrics(self):
        with self.assertRaisesRegex(ValueError, "response is not bound to the export"):
            reader.check(self.source, self.request, self.folder, self.response | dict(key="a"*64))
