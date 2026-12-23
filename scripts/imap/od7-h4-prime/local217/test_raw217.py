"""Mutations on virtual rows only. Never invoke a network client."""
import unittest
from pathlib import Path
from unittest.mock import patch

import export217
import independent217

from export217 import g, pin, virtual_observations
from raw217 import translate
from test_independent217 import phase_fixture


class Adapter(unittest.TestCase):
    def check(self, phase, obs, valid=False):
        a,b = g._encode(phase),g._encode(obs)
        receipt, raw = translate(a,pin(a),b,pin(b))
        self.assertFalse(receipt["measurement_allowed"] or receipt["publishable"] or receipt["release_eligible"])
        for field in ("L","R","budget","margin","verdict"):
            self.assertIsNone(receipt[field])
        if valid:
            self.assertEqual(receipt["status"],"raw_complete",receipt)
            self.assertEqual(receipt["rank"],14850)
            self.assertEqual(receipt["scored_replies_in_drain"],1)
            self.assertEqual(receipt["phase_sha256"],pin(raw))
            self.assertNotIn(b'd1_reference',raw)
        else:
            self.assertEqual(receipt["status"],"stopped",receipt)
            self.assertTrue(receipt["refusals"])
            self.assertNotIn("diagnostic_p99_ns",receipt)
            self.assertIsNone(raw)

    def test_locked_raw_and_external_pins(self):
        for closed in [True,False]:
            n=phase_fixture(closed)
            obs=virtual_observations(n["key"])
            self.check(n,obs,True)
            a,b=g._encode(n),g._encode(obs)
            for x,y in [(a+b" ",b),(a,b+b" ")]:
                result,raw=translate(x,pin(a),y,pin(b))
                self.assertEqual(result["status"],"stopped")
                self.assertIsNone(raw)

    def test_c1_last_start_cannot_be_removed_by_recounting_the_replies(self):
        n=phase_fixture(True)
        n["attempts"].pop()
        n["expected_count"]-=1
        n["issued"]-=1
        self.check(n,virtual_observations(n["key"]))

    def test_context_and_time_mutations_even_when_rehashed(self):
        for fault in ("foreign_rate","expiry","offset","generation","wrong_owner","late","missing",
                      "early_cutoff","bad_outcome","false_counter","extra_id","sample_limit"):
            n=phase_fixture(False)
            obs=virtual_observations(n["key"])
            row=n["attempts"][50]
            if fault=="foreign_rate":
                n["rate"]["numerator"]+=1
            elif fault=="expiry":
                obs["expires_unix_ms"]=134000
            elif fault=="offset":
                obs["clock"]["after"]["unix_ns"]+=2000
            elif fault=="generation":
                row["connection_generation"]+=1
            elif fault=="wrong_owner":
                row.update(slot=1,owner_slot=1,connection_generation=22)
            elif fault=="late":
                row["permit_ns"]=n["attempts"][51]["scheduled_ns"]
            elif fault=="missing":
                del n["attempts"][50]
                n["issued"]-=1
            elif fault=="early_cutoff":
                n["observed_windows"]["release_end_ns"]-=1
            elif fault=="bad_outcome":
                row["outcome"]="timeout"
            elif fault=="false_counter":
                n["issued"]=True
            elif fault=="extra_id":
                row["id"]+=1
            else:
                obs["rate"]["numerator"]=n["rate"]["numerator"]=3126
            with self.subTest(fault=fault):
                self.check(n,obs)

    def test_stopped_native_prefix_has_no_rank(self):
        n=phase_fixture(True)
        n["stop_reason"]="external_stop"
        n["first_stop_ns"]=n["windows"]["drain_end_ns"]
        self.check(n,virtual_observations(n["key"]))

    def test_both_readers_reject_impossible_boundary_and_late_sdk(self):
        for fault in ("late_sdk", "late_marker", "moved_start"):
            n = phase_fixture(False)
            if fault == "late_sdk":
                n["attempts"][-1]["sdk_start_ns"] = n["windows"]["release_end_ns"]
            elif fault == "late_marker":
                n["observed_windows"]["scored_start_ns"] = 32_000_000_000
            else:
                n["observed_windows"]["warmup_start_ns"] += 1
            self.check(n, virtual_observations(n["key"]))
            with self.assertRaises(ValueError):
                independent217.audit(n, generations=[11,22,33])

    def test_readback_cannot_repin_substitution(self):
        # Substitute after the first write, before the next consumer reads it.
        files = {}
        def substitute(path, raw):
            files[path] = raw + (b" " if path.name == "c1.json" else b"")
            return pin(raw)
        with patch.object(Path, "mkdir"), patch.object(Path, "read_bytes", lambda p: files[p]), \
                patch.object(export217, "save", substitute):
            source = Path("virtual.json")
            digest = substitute(source, g._encode(dict.fromkeys(export217.PLANS, {})))
            with self.assertRaisesRegex(ValueError, "native_case_changed"):
                export217.collect(source, digest, Path("cases"))
