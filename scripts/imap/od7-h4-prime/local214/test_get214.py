"""Saved archive replays and controlled inputs for the GET receipt adapter."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import unittest
from zipfile import ZipFile

import get214


ROOT = Path(__file__).resolve().parents[4] / "target/od7-pipeline-075"


def known_hash(label):
    return sha256(label.encode()).hexdigest()


def encode_phase(phase, context):
    raw = json.dumps(phase, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    pin = sha256(raw).hexdigest()
    context["admission"]["phase_sha256"] = pin
    return phase, context, raw, pin


def example(*, paced=False):
    """Provide one controlled full phase with drain, D1 reference and SDK observations."""
    key = "128-util_50" if paced else "128-inflight_1"
    step = 2_500_000
    ladder = 10*get214.SECOND
    start = ladder + get214.SECOND
    end = start + get214.WARMUP + get214.SCORED
    drain = end + 1_000_000
    clock_offset = 100_000 * get214.SECOND

    def anchor(mono):
        return {"mono_before_ns": mono-40, "unix_ns": clock_offset+mono, "mono_after_ns": mono+40}

    members = [{"slot": i, "pid": 17+i, "process_start_ticks": 1100+i, "connection_generation": 48+2*i,
                "accepted_mono_ns": ladder-400, "server_inode": 70+i, "client_inode": 80+i} for i in range(3)]
    identifiers = {k: known_hash(k) for k in get214.IDENTITY}
    context = {**identifiers, "key": key, "ladder_origin_ns": ladder,
               "connections": deepcopy(members), "binding_sha256": known_hash("binding"),
               "valid_from_unix_ms": clock_offset//1_000_000, "expires_unix_ms": (clock_offset+60*get214.SECOND)//1_000_000}
    ref = {k: context[k] for k in ("machine_id_sha256", "boot_id_sha256")}
    ref.update(schema_version=2, cell=key, completed_sha256=known_hash("completed"),
               plan_sha256=known_hash("plan"), build_sha256=known_hash("d1 executable"))
    labels = [f"calibration/128/{i}" for i in range(1, 4)]
    labels.extend(f"primary/{key}/{mode}/{pair:02}/{arm}" for mode in ("aa", "ab")
                  for pair in range(1, 7) for arm in ("a", "b"))
    ref["arms"] = {label: known_hash(label) for label in labels}
    context.update(d1_reference=ref, admission={"registration_sha256": context["binding_sha256"],
                                               "d1_role": "L", "d1_reference": deepcopy(ref)})
    attempts = []
    rate = {"numerator": 400, "denominator": 1} if paced else None
    for i, t in enumerate(range(start, end, step)):
        slot = i % 3
        last = t+step == end
        attempts.append({"id": i, "scheduled_ns": t, "release_ns": t,
                         "permit_ns": t+1, "sdk_start_ns": t+2, "reply_ns": end+100 if last else t+2000,
                         "done_ns": end+110 if last else t+step, "slot": slot, "owner_slot": slot,
                         "connection_generation": members[slot]["connection_generation"], "outcome": "ok"})
    phase = {**identifiers, "kind": "get", "key": key, "ladder_origin_ns": ladder,
             "clock": {"before": anchor(ladder-10_000), "after": anchor(drain+200)},
             "windows": dict(warmup_start_ns=start, scored_start_ns=start+get214.WARMUP,
                             release_end_ns=end, drain_end_ns=drain),
             "connections_before": dict(observed_mono_ns=ladder-30, members=deepcopy(members)),
             "connections_after": dict(observed_mono_ns=drain+10, members=deepcopy(members)),
             "expected_count": len(attempts), "attempts": attempts, "stop_reason": None, "rate": rate}
    context.update(expected_count=len(attempts), rate=deepcopy(rate))
    return encode_phase(phase, context)


def receipt(inputs):
    phase, context, raw_phase, pin = inputs
    return get214.phase_receipt(phase, context=context, raw_phase=raw_phase, raw_sha256=pin)


class GetReceiptTest(unittest.TestCase):
    def test_exact_windows_and_late_reply_in_score(self):
        for paced in False, True:
            with self.subTest(paced=paced):
                data = example(paced=paced)
                result = receipt(data)
                self.assertEqual(result["status"], "complete")
                self.assertFalse(result["measurement_allowed"])
                self.assertEqual(result["evidence"]["scored"], 12_000)
                self.assertEqual(result["evidence"]["scored_replies_in_drain"], 1)
                self.assertEqual(result["evidence"]["diagnostic_p99_ns"], 2_000)
                self.assertTrue(get214.validate_phase(result, context=data[1], raw_phase=data[2], raw_sha256=data[3]))
                result["evidence"]["attempts"][0]["id"] = 1
                with self.assertRaisesRegex(ValueError, "get_receipt_changed"):
                    get214.validate_phase(result, context=data[1], raw_phase=data[2], raw_sha256=data[3])

    def test_phase_hash_and_normalization(self):
        phase, context, raw, digest = example()
        self.assertEqual(receipt((phase, context, raw+b" ", digest))["refusals"], ["get_phase_hash"])
        phase["attempts"][0]["done_ns"] += 1
        self.assertEqual(receipt((phase, context, raw, digest))["refusals"], ["get_raw_mismatch"])
        duplicate = b'{"a":1,"a":2}'
        self.assertEqual(receipt(({}, context, duplicate, sha256(duplicate).hexdigest()))["refusals"],
                         ["duplicate_phase_key"])

    def test_missing_data_and_sdk_change(self):
        phase, context, _, _ = example()
        phase["attempts"].pop()
        result = receipt(encode_phase(phase, context))
        self.assertEqual(result["refusals"], ["get_attempt_count"])
        self.assertEqual(len(result["evidence"]["attempts"]), phase["expected_count"]-1)
        phase["attempts"][7]["connection_generation"] = 75001
        result = receipt(encode_phase(phase, context))
        self.assertEqual(result["refusals"], ["get_attempt_sdk"])
        self.assertEqual(len(result["evidence"]["attempts"]), 7)
        phase["connections_after"]["members"][2]["client_inode"] += 1
        self.assertEqual(receipt(encode_phase(phase, context))["refusals"], ["get_sdk_generation_changed"])

    def test_attempt_refusal_keeps_drained_rows(self):
        phase, context, _, _ = example()
        phase["attempts"][23]["outcome"] = "timeout"
        result = receipt(encode_phase(phase, context))
        self.assertEqual(result["refusals"], ["get_failed_attempt"])
        self.assertEqual(len(result["evidence"]["attempts"]), phase["expected_count"])
        self.assertNotIn("diagnostic_p99_ns", result["evidence"])

    def test_reject_foreign_ref_and_changed_clock(self):
        _, context, *_ = data = example()
        context["admission"]["d1_role"] = "R"
        self.assertEqual(receipt(data)["refusals"], ["get_admission_link"])
        context["admission"]["d1_role"] = "L"
        context["d1_reference"]["boot_id_sha256"] = known_hash("foreign boot")
        self.assertEqual(receipt(data)["refusals"], ["get_d1_reference"])
        phase, context, _, _ = example()
        phase["clock"]["after"]["unix_ns"] += 81
        self.assertEqual(receipt(encode_phase(phase, context))["refusals"], ["get_clock_discontinuity"])

    def test_exact_expiry_missing_boundary_and_ladder_origin(self):
        phase, context, _, _ = example()
        drain = phase["windows"]["drain_end_ns"]
        phase["connections_after"]["observed_mono_ns"] = drain
        phase["clock"]["after"] = {"mono_before_ns": drain, "mono_after_ns": drain,
                                   "unix_ns": 100_043*get214.SECOND+1_000_000}
        # Align the terminal snapshot and its Unix anchor exactly with expiry.
        context["expires_unix_ms"] = 100_043_001
        self.assertEqual(receipt(encode_phase(phase, context))["refusals"], ["get_registration_expiry"])
        del phase["windows"]["scored_start_ns"]
        self.assertEqual(receipt(encode_phase(phase, context))["refusals"], ["get_window_bounds"])
        phase, context, _, _ = example()
        phase["ladder_origin_ns"] += 1
        self.assertEqual(receipt(encode_phase(phase, context))["refusals"], ["get_ladder_origin"])

    def test_terminal_sdk_snapshot_must_stay_inside_clock_brackets(self):
        phase, context, _, _ = example()
        phase["connections_after"]["observed_mono_ns"] = phase["clock"]["after"]["mono_before_ns"]+1
        self.assertEqual(receipt(encode_phase(phase, context))["refusals"], ["get_clock_connection_order"])

    def test_archived_fixed_count_and_v2_reference(self):
        archive = ROOT / "section-212/native-03/primary.zip"
        legacy = ROOT / "section-189/unpacked/04/i5-native/128-inflight_1/phase.json.gz"
        with ZipFile(archive) as source:
            prefix = "process/i5-native/128-inflight_1/"
            raw = source.read(prefix+"phase.json")
            actual = get214.historical_phase_receipt(raw, sha256(raw).hexdigest())
            self.assertEqual(actual["status"], "stopped")
            self.assertEqual(actual["evidence"]["observed_rows"], 15000)
            binding = json.loads(source.read("process/binding.json"))
            admission = json.loads(source.read(prefix+"admission.json"))["binding"]
            context = {**binding, "binding_sha256": sha256(source.read("process/binding.json")).hexdigest(),
                       "d1_reference": admission["d1_reference"], "admission": admission}
            self.assertEqual(get214._admission(context, "128-inflight_1", actual["phase_sha256"]), admission)
        import gzip
        raw = gzip.decompress(legacy.read_bytes()) if legacy.exists() else legacy.with_suffix("").read_bytes()
        result = get214.historical_phase_receipt(raw, sha256(raw).hexdigest())
        self.assertEqual(result["evidence"]["observed_rows"], 10_000)
        self.assertIn("get_sdk_generation_unobserved", result["refusals"])
