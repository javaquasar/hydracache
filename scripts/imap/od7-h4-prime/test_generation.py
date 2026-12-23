"""The registered source must regenerate byte for byte after a JSON round trip."""

import unittest

import aa_campaign as aa
import campaign as c
import profile_campaign as profile
import profile_compose


class RoundTrip(unittest.TestCase):
    def assert_replay(self, phase, build):
        scope = "observation-order"
        records = [r for r in c.roster(scope, "a" * 64, phase) if r.get("quickack_variant") in ("B", "C", "D", "E")]
        args = dict(scope=scope, attempts=records, budget=profile.CALIBRATION_BUDGET)
        restored = c.load(c.json_bytes(args))
        self.assertEqual(build(args), build(restored))
        restored["attempts"][0]["arm_b"]["marked"] = not restored["attempts"][0]["arm_b"]["marked"]
        self.assertNotEqual(build(args), build(restored))

    def test_instrument(self):
        for phase in ("calibration", "observation"):
            with self.subTest(phase=phase):
                def build(args):
                    rows = [dict(r, profile="instrumented") for r in args["attempts"]
                            if r.get("quickack_variant") in ("B","C","D","E")]
                    return profile_compose.Compose(args["scope"], rows, args["budget"], 2**30).compose()
                self.assert_replay(phase, build)

    def test_aa(self):
        def build(args):
            forecast = dict(budget=args["budget"], tmpfs_forecast_per_run=2**30)
            return aa.AACompose(args["scope"], args["attempts"], forecast).compose()
        self.assert_replay("aa", build)
