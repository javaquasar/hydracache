"""Read back the optimized harness export and exercise inconsistent receipts."""
from copy import deepcopy
from pathlib import Path
import unittest

import c1_receipt as receipt

ROOT = Path(__file__).resolve().parents[4]
RAW = ROOT / "target/od7-pipeline-075/section-184/c1/check-01/export/natively-local.json"


class NativeC1Receipt(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw = receipt.load(RAW)

    def test_native_export(self):
        check = receipt.local(self.raw)
        self.assertEqual(check["network_gets"], 0)
        self.assertEqual(check["success"]["calls"], [1, 1, 1])
        self.assertEqual(check["failed_call"]["calls"], [0, 0, 1])
        self.assertEqual(check["failed_call"]["complete"], False)

    def test_source_discriminator(self):
        with self.assertRaisesRegex(ValueError, "receipt type"):
            receipt.phase(self.raw["success"], "native_sdk", {})

    def test_missing_fields_and_substitutions(self):
        cases = {
            "count": lambda d: d["success"]["calls_after"].__setitem__(1, 0),
            "slot": lambda d: d["success"]["rows"][0].update(slot=0),
            "generation": lambda d: d["success"]["connections"][0].update(connection_generation=1),
            "protocol": lambda d: d["success"]["connections"][0].update(protocol_generation=5),
            "full_value": lambda d: d["success"]["expected_value"].update(hex="01" * 4096),
            "value_match": lambda d: d["success"]["rows"][0].update(bytes_equal=False),
            "space": lambda d: d["success"]["resources"]["after"]["scratch"]["Ok"].update(
                available_bytes=receipt.FLOOR - 1
            ),
            "peak": lambda d: d["success"]["resources"]["sampled_peak"].update(scratch=0),
            "stop": lambda d: d["failed_call"].update(issue=None, complete=True),
            "trace": lambda d: d["success"].update(server_trace=True),
        }
        for label, change in cases.items():
            with self.subTest(case=label):
                raw = deepcopy(self.raw)
                change(raw)
                with self.assertRaises(ValueError):
                    receipt.local(raw)

    def test_pinned_native_route_and_drain(self):
        # A constructed, in-memory reader control. It never authorizes or invokes a GET.
        reference = ROOT / "target/od7-pipeline-075/section-183/c1/full-02/value.bin"
        value = reference.read_bytes()
        model = deepcopy(self.raw["success"])
        model.update(source="native_sdk", planned=1, accepted=1, calls_after=[0, 0, 1],
                     expected_value=dict(hex=value.hex(), sha256=receipt.NATIVE_VALUE))
        for conn, endpoint in zip(model["connections"], receipt.NATIVE_ENDPOINTS, strict=True):
            conn["endpoint_sha256"] = endpoint
        model["rows"] = [dict(id=0, partition=113, use_index=0, slot=2, started_ns=1,
                              value_sha256=receipt.NATIVE_VALUE, bytes_equal=True)]
        native = dict(c1_primary=model, passed=True, transport=None, releases=[dict(id=0)],
                      reaps=[dict(id=0)], phase={"attempts": [
                          dict(id=0, owner_slot=2, endpoint_slot=2, primary=dict(start_ns=1),
                               observed_value_sha256=receipt.NATIVE_VALUE)]})
        self.assertTrue(receipt.phase(model, "native_sdk", native)["complete"])
        for field, altered in (("partition", 114), ("use_index", 1), ("id", False)):
            altered_phase = deepcopy(native)
            altered_phase["c1_primary"]["rows"][0][field] = altered
            with self.subTest(field=field), self.assertRaises(ValueError):
                receipt.phase(altered_phase["c1_primary"], "native_sdk", altered_phase)
        native["reaps"][0]["id"] = 1
        with self.assertRaisesRegex(ValueError, "release or drain ID order"):
            receipt.phase(model, "native_sdk", native)

    def test_partial_refusal(self):
        data = receipt.load(RAW.with_name("c1-partial-271.json"))
        self.assertEqual(receipt.partial(data)["warmups_preserved"], 271)
        data["measurement"] = {"attempts": []}
        with self.assertRaisesRegex(ValueError, "gate refusal"):
            receipt.partial(data)

    def test_exact_reserve(self):
        raw = deepcopy(self.raw)
        for role in receipt.VOLUMES:
            for edge in ("before", "after"):
                raw["success"]["resources"][edge][role]["Ok"]["available_bytes"] = receipt.FLOOR
        self.assertTrue(receipt.local(raw)["success"]["complete"])


if __name__ == "__main__":
    unittest.main()

