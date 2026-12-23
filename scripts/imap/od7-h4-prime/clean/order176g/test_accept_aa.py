"""Offline regressions for §176g registration, transfer and full A/A measurements."""

from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest

import accept_aa as aa


PIPELINE = Path("target/od7-pipeline-075")
FROZEN = PIPELINE / "section-176e/rust01/export"
CALIBRATION = PIPELINE / "section-176f"
CAL_SCOPE = CALIBRATION / "order176e-176f-cal"
CAL_NAME = "calibration-1-original"
FULL = PIPELINE / "section-175c/s2-175c-aa/attempts/aa-e-linux-1"
WORK = PIPELINE / "section-176g/developer"
read, sha = aa.m.read, aa.m.sha


class FullReplay(unittest.TestCase):
    def test_retained_full_original_windows_match_frozen_plan(self):
        r = aa.reader
        data = FULL / "archive/data"
        get = lambda n: read(data / "evidence" / n)
        selected = r.archived_get.series_inputs(FROZEN)[aa.POSITIONS[0]]
        cfg, run = read(data / "config.json"), get("run.json")
        env = r.verify_resource_views(data, selected, run, cfg, True, expected_test="od7_h4_ax42_pair")
        pin = dict(reference_sha256=run["reference_sha256"])
        states, windows = [], []
        ranks = r.Ranks()
        for i, arm in enumerate(cfg["order"]):
            block = get(f"block-{i:03}.json")
            r.archive_c.check_readiness(block, selected["plans"]["measurement"]["placement"]["leader"]["epoch"])
            for phase in r.PHASES:
                raw = block[phase]
                offsets = "scheduled_ns" if phase == "measurement" else "warmup_scheduled_ns"
                plan = selected["plans"][phase]
                stats = r.archived_get.phase_outcome(raw, plan, selected["mapping"][offsets], require_full=True)
                r.archived_get.quickack(get(f"quickack-block-{i:03}-{phase}.json"), pin["reference_sha256"], stats, plan)
                states.append((i, phase, raw))
                windows.append(r.block_window(raw, arm, i, phase))
            ranks.add(arm, block["measurement"])
        self.assertEqual(r.observed_cpu(data, states, run, env, pin), dict(verified=16, failed=[]))
        result = aa.measure(data, cfg["order"])
        self.assertEqual({k: result[k] for k in ("denominator", "rank", "p99_ns")}, ranks.summarize())
        self.assertEqual(result["denominator"], {a: aa.COUNTS for a in ("A", "B")})
        self.assertEqual(len(result["sdk_order"]), 16)
        peaks = r.observed_storage(data, read(data / "export-receipt.json"), windows=windows)
        receipt = read(data / "attempt-receipt.json")
        outcome = dict(peaks=peaks, windows=windows, drain_ns=max(w["drain_ns"] for w in windows),
                       elapsed_ns=r.nanos_since(receipt["started_utc"], receipt["finished_utc"]))
        envelope = read(CALIBRATION / "forecast-02.json")["control_implementation"]
        aa.verify_reserves(data, outcome, envelope)
        with self.assertRaisesRegex(ValueError, "resource budget exceeded"):
            aa.verify_reserves(data, outcome | {"elapsed_ns": 601 * aa.stops.SECOND}, envelope)
        with self.assertRaisesRegex(ValueError, "did not bracket all phase windows"):
            aa.verify_reserves(data, outcome | {"windows": [windows[0] | {"start_mono_ns": 1}]}, envelope)

    def test_rate_tolerance_is_inclusive(self):
        # A rational nominal rate makes the exact 99% and 101% boundaries integral nanoseconds.
        aa.check_rate(9999, 100_990_000_000, 100.0)
        aa.check_rate(9999, 98_990_000_000, 100.0)
        with self.assertRaisesRegex(ValueError, "release rate"):
            aa.check_rate(9999, 100_990_000_001, 100.0)
        with self.assertRaisesRegex(ValueError, "release rate"):
            aa.check_rate(9999, 98_989_999_999, 100.0)

    def test_other_phase_cannot_enter_reader(self):
        for name in ("calibration-1-original", "comparison-1-original", "aa-5-cap4"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "only the eight A/A"):
                aa.collect_pins(None, None, None, None, name, None)


class TransferReplay(unittest.TestCase):
    def setUp(self):
        self.controller = aa.export.load_controller(CAL_SCOPE / "controller.py", read(CAL_SCOPE / "registration.json")["controller_sha256"])
        self.build = read(CALIBRATION / "build/build-receipt.json")
        self.recorded = read(CALIBRATION / f"developer/{CAL_NAME}/pin.json")
        self.row = aa.m.catalog(FROZEN)[CAL_NAME]
        self.base = CAL_SCOPE / "attempts" / CAL_NAME

    def test_authenticated_attempt_prefix_can_recompute_pin_before_native_issue_exists(self):
        # Reuse an existing authentic launch: materialize only the files available in a prefix.
        with TemporaryDirectory(dir=WORK) as tmp:
            folder = Path(tmp)
            data = folder / "archive/data"
            data.mkdir(parents=True)
            shutil.copyfile(self.base / "attempt-receipt.json", folder / "attempt-receipt.json")
            for name in ("attempt-receipt.json", "config.json", "namespace.json", "harness-command.json"):
                shutil.copyfile(self.base / "archive/data" / name, data / name)
            stage_keys = ("authority_sha256", "registration_sha256", "stage_registration_sha256", "build_receipt_sha256")
            args = (self.controller, self.build, folder, read(folder / "attempt-receipt.json")["attempt"],
                    {k: self.recorded[k] for k in stage_keys}, self.controller.E_REG,
                    self.row, read(self.base / "archive/verified-transfer.json"))
            self.assertEqual(aa.prefix_pins(*args), self.recorded)
            command = data / "harness-command.json"
            bad = read(command)
            bad["argv"][-6] += ".other"
            command.write_bytes(aa.ap.raw(bad))
            with self.assertRaisesRegex(ValueError, "launcher or target differs"):
                aa.prefix_pins(*args)

    def test_verified_transfer_requires_unchanged_identity_and_archive(self):
        transfer = read(self.base / "archive/verified-transfer.json")
        identity = {k: transfer[k] for k in aa.calibration.IDENTITY}
        self.assertEqual(aa.verify_transfer(self.controller, self.base, identity), transfer)
        with self.assertRaisesRegex(ValueError, "transfer identity or limit differs"):
            aa.verify_transfer(self.controller, self.base, identity | {"byte_limit": identity["byte_limit"] - 1})
        with TemporaryDirectory(dir=WORK) as tmp:
            folder = Path(tmp) / CAL_NAME
            shutil.copytree(self.base / "archive", folder / "archive")
            member = folder / "archive/data/config.json"
            raw = member.read_bytes()
            member.write_bytes(raw[:-1] + b" ")
            with self.assertRaisesRegex(ValueError, "extracted member differs from TAR"):
                aa.verify_transfer(self.controller, folder, identity)


class RegistrationReplay(unittest.TestCase):
    def test_full_roster_binds_both_plans_for_all_eight_rows(self):
        # Compose only. This local fixture doesn't call registration, dispatch, or transport entry points.
        source = CALIBRATION / "source-01"
        build = read(CALIBRATION / "build/build-receipt.json")
        master = Path(aa.ap.__file__)
        module = aa.ap.s2.module("_offline_aa_test_adapter", master, master.read_text(encoding="utf-8"))
        module.LOCK = sha(source / "source-lock.json")
        module.SUFFIX = {"aa": "aa"}
        module.OWNER_PIN = "0" * 64
        _, registration = module.registration(FROZEN, source, build)
        common = {k: v for k, v in registration.items() if k != "positions"}
        module.OWNER_PIN = aa.ap.digest(common | dict(registration_sha256=aa.ap.digest(registration), externally_authorized=True))
        adapter = module.Adapter(FROZEN, source, build, aa.SCOPE.removesuffix("-aa"))
        envelope = read(CALIBRATION / "forecast-02.json")["control_implementation"]
        src, specs = adapter.compose("aa", budget=envelope["budget"], scratch=envelope["scratch"])
        with TemporaryDirectory(dir=WORK) as tmp:
            stage = Path(tmp) / aa.SCOPE
            refs = stage / "references"
            refs.mkdir(parents=True)
            path = stage / "controller.py"
            path.write_bytes(src.encode("utf-8"))
            controller = aa.ap.s2.module("_offline_aa_test_controller", path, src)
            for spec in specs:
                name = spec["attempt_id"]
                native = read(CALIBRATION / f"paired/section-176f/trial-01/registration/{name}/reference.json")
                native.update(build=adapter.registration["build"],
                              cpu=dict(harness="0,5-7", members=["0,5-7"] * 3, grid=["1", "2", "3"]))
                ref = refs / f"{name}.json"
                ref.write_bytes(aa.ap.raw(native))
                spec["reference_sha256"] = sha(ref)
            path = stage / "registration.json"
            document = dict(attempts=specs, scope=aa.SCOPE, controller_sha256=sha(stage / "controller.py"),
                            protocol_sha256=adapter.protocol, budget=envelope["budget"],
                            preflight_sha256="1" * 64, qualified=False)
            path.write_bytes(aa.ap.raw(document))
            rows, pins = aa.registered(adapter, controller, FROZEN, stage, envelope)
            self.assertEqual(tuple(rows), aa.POSITIONS)
            self.assertEqual(pins["stage_registration_sha256"], sha(path))
            self.assertEqual(sum(len(read(p)["plans"]) for p in refs.glob("*.json")), 128)
            path.write_bytes(aa.ap.raw(document | {"attempts": list(reversed(specs))}))
            with self.assertRaisesRegex(ValueError, "registration rows"):
                aa.registered(adapter, controller, FROZEN, stage, envelope)
            path.write_bytes(aa.ap.raw(document))
            ref = refs / "aa-1-cap4.json"
            wrong = read(ref)
            wrong["plans"] = read(refs / "aa-1-original.json")["plans"]
            ref.write_bytes(aa.ap.raw(wrong))
            with self.assertRaisesRegex(ValueError, "reference differs: plans"):
                aa.registered(adapter, controller, FROZEN, stage, envelope)
            with self.assertRaisesRegex(ValueError, "resource envelope"):
                aa.registered(adapter, controller, FROZEN, stage, envelope | {"scratch": 2048 * aa.stops.MIB})


if __name__ == "__main__":
    WORK.mkdir(parents=True, exist_ok=True)
    unittest.main()
