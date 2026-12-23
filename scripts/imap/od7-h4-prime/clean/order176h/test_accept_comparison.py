"""Offline controls for the four comparison positions, with no transport calls."""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import accept_comparison as comparison


PIPELINE = Path("target/od7-pipeline-075")
FROZEN = PIPELINE / "section-176e/rust01/export"
CALIBRATION = PIPELINE / "section-176f"
WORK = PIPELINE / "section-176h/developer"
read, sha = comparison.m.read, comparison.m.sha


class Registration(unittest.TestCase):
    def test_comparison_composition_binds_all_four_slots_and_sixty_four_contracts(self):
        # Compose an unexecuted local fixture, without registering or issuing a position.
        source = CALIBRATION / "source-01"
        build = read(CALIBRATION / "build/build-receipt.json")
        master = Path(comparison.ap.__file__)
        module = comparison.ap.s2.module("_offline_comparison_adapter", master, master.read_text(encoding="utf-8"))
        module.LOCK = sha(source / "source-lock.json")
        module.SUFFIX = {"comparison": "comparison"}
        module.OWNER_PIN = "0" * 64
        _, registration = module.registration(FROZEN, source, build)
        common = {k: v for k, v in registration.items() if k != "positions"}
        module.OWNER_PIN = comparison.ap.digest(common | dict(registration_sha256=comparison.ap.digest(registration),
                                                              externally_authorized=True))
        adapter = module.Adapter(FROZEN, source, build, comparison.SCOPE.removesuffix("-comparison"))
        envelope = read(CALIBRATION / "forecast-02.json")["control_implementation"]
        src, specs = adapter.compose("comparison", budget=envelope["budget"], scratch=envelope["scratch"])
        with TemporaryDirectory(dir=WORK, prefix="model-registration-") as tmp:
            stage = Path(tmp) / comparison.SCOPE
            refs = stage / "references"
            refs.mkdir(parents=True)
            path = stage / "controller.py"
            path.write_bytes(src.encode("utf-8"))
            controller = comparison.ap.s2.module("_offline_comparison_controller", path, src)
            for spec in specs:
                name = spec["attempt_id"]
                native = read(CALIBRATION / f"paired/section-176f/trial-01/registration/{name}/reference.json")
                native.update(build=adapter.registration["build"],
                              cpu=dict(harness="0,5-7", members=["0,5-7"] * 3, grid=["1", "2", "3"]))
                ref = refs / f"{name}.json"
                ref.write_bytes(comparison.ap.raw(native))
                spec["reference_sha256"] = sha(ref)
                controller.prime_inputs(spec, comparison.SCOPE, build)
            path = stage / "registration.json"
            document = dict(attempts=specs, scope=comparison.SCOPE, controller_sha256=sha(stage / "controller.py"),
                            protocol_sha256=adapter.protocol, budget=envelope["budget"],
                            preflight_sha256="1" * 64, qualified=False)
            path.write_bytes(comparison.ap.raw(document))
            rows, pins = comparison.registered(adapter, controller, FROZEN, stage, envelope)
            self.assertEqual(list(rows), list(comparison.POSITIONS))
            self.assertEqual([s["slot"] for s in rows.values()], [10, 11, 12, 13])
            self.assertEqual(pins["stage_registration_sha256"], sha(path))
            self.assertEqual(sum(len(read(p)["plans"]) for p in refs.glob("*.json")), 64)
            for label, foreign in (
                ("wrong order", list(reversed(specs))),
                ("missing", specs[:-1]),
                ("duplicate", [specs[0]] + specs[:3]),
                ("wrong stage", [specs[0] | {"stage": "aa"}, *specs[1:]]),
                ("wrong slot", [specs[0] | {"slot": 2}, *specs[1:]]),
            ):
                with self.subTest(label=label), self.assertRaisesRegex(ValueError, "registration rows"):
                    path.write_bytes(comparison.ap.raw(document | {"attempts": foreign}))
                    comparison.registered(adapter, controller, FROZEN, stage, envelope)
            path.write_bytes(comparison.ap.raw(document))
            ref = refs / "comparison-1-cap4.json"
            wrong = read(ref)
            wrong["plans"] = read(refs / "comparison-1-original.json")["plans"]
            ref.write_bytes(comparison.ap.raw(wrong))
            with self.assertRaisesRegex(ValueError, "reference differs: plans"):
                comparison.registered(adapter, controller, FROZEN, stage, envelope)
            with self.assertRaisesRegex(ValueError, "resource envelope"):
                comparison.registered(adapter, controller, FROZEN, stage, envelope | {"scratch": 2048 * comparison.stops.MIB})

    def test_foreign_position_is_refused_before_any_file_access(self):
        for name in ("aa-1-original", "comparison-3-cap4", "calibration-1-original"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "only the four comparison"):
                comparison.collect_pins(None, None, None, None, name, None)


class RetainedWindows(unittest.TestCase):
    def test_both_real_legacy_comparison_orders_replay_full_original_windows(self):
        r = comparison.reader
        selected = r.archived_get.series_inputs(FROZEN)
        for i in (1, 2):
            name = f"comparison-e-linux-{i}"
            folder = PIPELINE / "section-175c/s2-175c-be/attempts" / name
            with self.subTest(name=name):
                self.check_windows(folder, selected[f"comparison-{i}-original"], "od7_h4_ax42_pair")

    def test_real_cap4_windows_bind_same_phase_plans_as_comparison(self):
        r = comparison.reader
        selected = r.archived_get.series_inputs(FROZEN)["comparison-1-cap4"]
        folder = PIPELINE / "section-176g/order176e-176g-aa/attempts/aa-1-cap4"
        self.check_windows(folder, selected, comparison.ap.ISSUED)

    def check_windows(self, folder, selected, target):
        r = comparison.reader
        data = folder / "archive/data"
        get = lambda n: read(data / "evidence" / n)
        cfg, run = read(data / "config.json"), get("run.json")
        self.assertEqual(cfg["order"], selected["doc"]["block_order"])
        env = r.verify_resource_views(data, selected, run, cfg, True, expected_test=target)
        self.assertEqual(len(env["traffic"]["block_counts"]), 8)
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
        computed = comparison.full.measure(data, cfg["order"])
        self.assertEqual({k: computed[k] for k in ("denominator", "rank", "p99_ns")}, ranks.summarize())
        self.assertEqual(len(computed["sdk_order"]), 16)
        peaks = r.observed_storage(data, read(data / "export-receipt.json"), windows=windows)
        receipt = read(data / "attempt-receipt.json")
        outcome = dict(peaks=peaks, windows=windows, drain_ns=max(w["drain_ns"] for w in windows),
                       elapsed_ns=r.nanos_since(receipt["started_utc"], receipt["finished_utc"]))
        envelope = read(CALIBRATION / "forecast-02.json")["control_implementation"]
        comparison.full.verify_reserves(data, outcome, envelope)
        transfer_path = folder / "archive/verified-transfer.json"
        transfer = read(transfer_path)
        self.assertEqual(comparison.ap.s2.check_s2(folder)["archive_sha256"], transfer["archive_sha256"])


class AdmissionModel(unittest.TestCase):
    def test_partial_transfer_gets_pins_without_reading_outcome(self):
        name = comparison.POSITIONS[0]
        firmware = {"session": "offline-model"}
        adapter = SimpleNamespace(build=firmware, registration={}, rows={name: {"plans": {}}})
        spec = dict(attempt_id=name, scope=comparison.SCOPE, stage="policy_comparison")
        envelope = {"budget": {"local_peak_bytes": 2048 << 20}}
        folder = Path("model") / "attempts" / name
        transfer = {"manifest_sha256": "1" * 64}
        pin = {"position": name}
        with (patch.object(comparison, "registered", return_value=({name: spec}, {})),
              patch.object(comparison.full, "verify_transfer", return_value=transfer) as verify,
              patch.object(comparison.full, "prefix_pins", return_value=pin) as bind,
              patch.object(comparison.reader, "position") as reader):
            result = comparison.collect_pins(adapter, None, None, Path("model"), name, envelope)
            identity = dict(area="attempts", key=name, scope=comparison.SCOPE, session="offline-model",
                            byte_limit=(2048 << 20) // 3)
            verify.assert_called_once_with(None, folder, identity)
            bind.assert_called_once_with(None, firmware, folder, spec, {}, {}, adapter.rows[name], transfer)
            reader.assert_not_called()
            self.assertEqual(result, dict(pin=pin, transfer=transfer, identity=identity))

    def test_no_aa_gate_on_technically_complete_comparison(self):
        name = comparison.POSITIONS[0]
        pins = dict.fromkeys(("authority_sha256", "registration_sha256", "stage_registration_sha256",
                              "build_receipt_sha256"), "1" * 64) | {"build": {}}
        transfer = dict(archive_sha256="2" * 64, manifest_sha256="3" * 64)
        p99 = {"A": {"all": {"sdk": 1000}}, "B": {"all": {"sdk": 1200}}}
        stats = dict(p99_ns=p99, denominator={}, rank={})
        outcome = stats | dict(reader_validated=True, qualification=False, status="complete", technical_result="PASS",
                               blocks_attempted=8, cpu_windows=16, windows=list(range(16)), final_boundary_accepted=True,
                               first_execution_error=None, controller_stop_reason=None)
        receipt = dict(attempt={"order": "ABBABAAB"}, status="completed", exit_code=0, stop_reason=None)
        witness = dict(result="PASS", archive_sha256=transfer["archive_sha256"], export_sha256=transfer["manifest_sha256"])
        adapter = SimpleNamespace(build={}, rows={name: {}})
        with (patch.object(comparison, "collect_pins", return_value=dict(pin=pins, transfer=transfer, identity={})),
              patch.object(comparison.m, "read", return_value=receipt) as read_receipt,
              patch.object(comparison.export, "check_order_receipts"),
              patch.object(comparison.calibration, "launch_pins", return_value=pins),
              patch.object(comparison.calibration, "verify_transcript"),
              patch.object(comparison.reader, "position", return_value=outcome) as reader,
              patch.object(comparison.full, "verify_reserves"),
              patch.object(comparison.full, "measure", return_value=stats) as measure,
              patch.object(comparison.ap.s2, "check_s2", return_value=witness)):
            self.assertEqual(comparison.precheck(adapter, None, None, Path("model"), name, None)["outcome"]["p99_ns"], p99)
            reader.reset_mock()
            read_receipt.return_value = receipt | dict(status="failed", exit_code=101, stop_reason="model stop")
            with self.assertRaisesRegex(ValueError, "technical comparison stop"):
                comparison.precheck(adapter, None, None, Path("model"), name, None)
            reader.assert_not_called()
            read_receipt.return_value = receipt
            reader.return_value = outcome | {"blocks_attempted": 7}
            measure.reset_mock()
            with self.assertRaisesRegex(ValueError, "incomplete comparison"):
                comparison.precheck(adapter, None, None, Path("model"), name, None)
            measure.assert_not_called()

    def test_actual_prior_aa_receipt_cannot_bind_comparison(self):
        stage = PIPELINE / "section-176g/order176e-176g-aa"
        folder = stage / "attempts/aa-1-original"
        scope, name = comparison.SCOPE, comparison.POSITIONS[0]
        spec = read(folder / "attempt-receipt.json")["attempt"] | dict(scope=scope, attempt_id=name,
                                                                     stage="policy_comparison", slot=10)
        with self.assertRaisesRegex(ValueError, "receipt does not match the registered row"):
            comparison.full.prefix_pins(None, None, folder, spec, {}, {}, {}, {})
        transfer = read(folder / "archive/verified-transfer.json")
        identity = {k: transfer[k] for k in comparison.calibration.IDENTITY} | {"scope": scope, "key": name}
        controller_path = stage / "controller.py"
        controller = comparison.export.load_controller(controller_path, sha(controller_path))
        with self.assertRaisesRegex(ValueError, "transfer identity or limit differs"):
            comparison.full.verify_transfer(controller, folder, identity)


if __name__ == "__main__":
    WORK.mkdir(parents=True, exist_ok=True)
    unittest.main()
