"""Offline tests for the section 179 R9 rehearsal."""

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import r9


def replace_field(record, path, value):
    if not path:
        return value
    result = record.copy()
    result[path[0]] = replace_field(record[path[0]], path[1:], value)
    return result


class WireTests(unittest.TestCase):
    def test_rust_vector_run_7_ordinal_5(self):
        context = r9.Context(7, "idle", 5)
        prefix = (
            "4f44375254547631"
            "0000000000000007"
            "0000000000000005"
            "020100"
        )
        self.assertEqual(context.body().hex(), prefix + "00" + "00" * 36)
        self.assertEqual(context.body(response=True).hex(), prefix + "01" + "00" * 36)
        self.assertEqual(len(context.body()), 64)
        loaded = replace(context, phase="under_load").body(response=True)
        self.assertEqual(loaded, bytes.fromhex(prefix[:-2] + "0101" + "00" * 36))

    def test_unsigned_big_endian_context_is_exact(self):
        context = r9.Context(r9.RUN_ID, "under_load", 0x1234)
        self.assertEqual(context.body()[16:24], b"\0\0\0\0\0\0\x12\x34")
        self.assertEqual(context, r9.read_request(context.body(), context.direction))

    def test_old_members_prevent_scenario_start(self):
        old = replace(r9.ROSTER[2], versions=())
        rpc = r9.MemoryRpc((*r9.ROSTER[:2], old))
        with self.assertRaisesRegex(r9.Rejected, "^preflight_failed$"):
            r9.scenario(rpc)
        self.assertEqual(rpc.accepted, set())
        self.assertEqual([row["outcome"] for row in rpc.preflight()].count("rejected"), 4)

    def test_identity_checks_both_rosters_and_allows_version_intersection(self):
        wrong = replace(r9.ROSTER[1], identity="other-member")
        rpc = r9.MemoryRpc((r9.ROSTER[0], wrong, r9.ROSTER[2]))
        for direction, code in (((0, 1), "wrong_responder_roster"), ((1, 0), "wrong_initiator_roster")):
            with self.subTest(direction=direction):
                with self.assertRaisesRegex(r9.Rejected, f"^{code}$"):
                    rpc.negotiate(direction, *(rpc.tokens[i] for i in direction))
        wider = replace(r9.ROSTER[1], versions=(1, 2))
        rpc = r9.MemoryRpc((r9.ROSTER[0], wider, r9.ROSTER[2]))
        self.assertTrue(all(row["version"] == 1 for row in rpc.preflight()))

    def test_stale_process_generation_prevents_negotiation(self):
        old = replace(r9.ROSTER[2], generation=r9.ROSTER[2].generation - 1)
        rpc = r9.MemoryRpc((*r9.ROSTER[:2], old))
        with self.assertRaisesRegex(r9.Rejected, "^wrong_responder_roster$"):
            rpc.negotiate((0, 2), rpc.tokens[0], rpc.tokens[2])

    def test_negotiation_rejects_non_integer_offers_and_truthy_flags_on_both_ends(self):
        cases = (
            ({"versions": (True,)}, "unsupported_probe_version"),
            ({"versions": (1.0,)}, "unsupported_probe_version"),
            ({"versions": (1, True)}, "unsupported_probe_version"),
            ({"enabled": "false"}, "route_disabled"),
            ({"enabled": 1}, "route_disabled"),
        )
        for changes, error in cases:
            peer = replace(r9.ROSTER[1], **changes)
            rpc = r9.MemoryRpc((r9.ROSTER[0], peer, r9.ROSTER[2]))
            for direction in ((0, 1), (1, 0)):
                with self.subTest(changes=changes, direction=direction):
                    with self.assertRaisesRegex(r9.Rejected, f"^{error}$"):
                        rpc.negotiate(direction, *(rpc.tokens[i] for i in direction))

    def test_disconnected_exchange_does_not_generate_a_reply(self):
        rpc = r9.MemoryRpc()
        context = r9.Context(r9.RUN_ID, "idle", 0)

        def disconnected(_):
            raise r9.Rejected("disconnected")

        with self.assertRaisesRegex(r9.Rejected, "^disconnected$"):
            rpc.exchange(context, context.body(), *rpc.tokens[:2], reply_adapter=disconnected)
        with self.assertRaisesRegex(r9.Rejected, "^duplicate_request$"):
            rpc.exchange(context, context.body(), *rpc.tokens[:2])


class ScenarioTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = r9.scenario()
        cls.loaded = cls.data["phases"]["under_load"]

    def test_full_rtt_matrix_keeps_warmup_and_loaded_accounting_separate(self):
        result = r9.replay(self.data)
        self.assertIs(result["member_rtt_qualified"], False)
        for phase in ("idle", "under_load"):
            summary = result["phases"][phase]
            self.assertEqual(summary["samples"], 10002)
            self.assertEqual(summary["warmup"], 12)
            self.assertEqual([row["samples"] for row in summary["directions"]], [1667] * 6)
            self.assertEqual([tuple(row["direction"]) for row in summary["directions"]],
                             list(r9.DIRECTIONS))
        self.assertEqual(result["phases"]["idle"]["p99_ns"], 205000)
        self.assertEqual(result["phases"]["under_load"]["p99_ns"], 305000)
        bg = result["phases"]["under_load"]["background"]
        self.assertEqual((bg["warmup_completed"], bg["terminal"], bg["drain"]), (4, 5001, 1))
        self.assertEqual(bg["inflight_start"] + bg["admitted"], bg["terminal"] + bg["inflight_end"])
        self.assertEqual(bg["peak_active"], 1)

    def test_control_cases_are_explicit_and_unqualified(self):
        report = r9.controls(self.data)
        rows = report["cases"]
        self.assertIs(report["member_rtt_qualified"], False)
        self.assertEqual(len({row["case"] for row in rows}), len(rows))
        self.assertTrue(all(row["outcome"] == "rejected" and row["error"] for row in rows))
        for row in rows:
            if "negotiations" in row:
                self.assertIs(row["measurement_started"], False)
                self.assertEqual(len(row["negotiations"]), 6)

    def test_absent_phase_and_unexpected_state_change_are_fatal(self):
        with self.assertRaisesRegex(r9.Rejected, "^missing_or_extra_phase$"):
            r9.replay(dict(self.data, phases={"idle": self.data["phases"]["idle"]}))
        state = dict(self.data["state_after"], model_journal_appends_from_probe=1)
        with self.assertRaisesRegex(r9.Rejected, "^probe_changed_model_state$"):
            r9.replay(dict(self.data, state_after=state))

    def test_replay_does_not_accept_a_qualified_or_unsigned_status(self):
        for status in (True, 0):
            with self.subTest(status=status):
                changed = dict(self.data["registration"], member_rtt_qualified=status)
                with self.assertRaisesRegex(r9.Rejected, "^wrong_qualification_status$"):
                    r9.replay(dict(self.data, registration=changed))

    def test_replay_checks_clock_outcome_and_measurement_boundary(self):
        measurements = self.loaded["measurements"]
        last = measurements[-1]
        delayed = dict(last, send_ns=r9.CLOSE_NS - 1, elapsed_ns=2,
                       validated_reply_ns=r9.CLOSE_NS + 1)
        cases = (({"clock": "virtual-initiator-1"}, "wrong_clock"),
                 ({"outcome": "timeout"}, "unsuccessful_probe"),
                 (delayed, "probe_outside_window"))
        for changes, error in cases:
            with self.subTest(error=error):
                rows = measurements[:-1] + [dict(last, **changes)]
                with self.assertRaisesRegex(r9.Rejected, f"^{error}$"):
                    r9.check_samples(rows, "under_load")

    def test_background_slot_limit_includes_warmup(self):
        row = self.loaded["background"][0]
        with self.assertRaisesRegex(r9.Rejected, "^background_slot_cap$"):
            r9.check_background([row] * 100001, self.loaded["measurements"])

    def test_background_cannot_hide_a_completion_gap_inside_probe_span(self):
        rows = self.loaded["background"]
        start = r9.OPEN_NS + (r9.CLOSE_NS - r9.OPEN_NS) // 5
        end = r9.OPEN_NS + (r9.CLOSE_NS - r9.OPEN_NS) * 2 // 5
        delayed = [dict(row, terminal_ns=end + 1)
                   if start <= row["terminal_ns"] < end else row for row in rows]
        with self.assertRaisesRegex(r9.Rejected, "^background_rate$"):
            r9.check_background(delayed, self.loaded["measurements"])

    def test_registration_and_negotiation_require_typed_nested_values(self):
        cases = (
            (("registration", "wire_version"), True, "wrong_registration"),
            (("registration", "schema_version"), 1.0, "wrong_registration"),
            (("registration", "background", "minimum_warmup_completions"), 4.0, "wrong_registration"),
            (("registration", "roster", 0, "slot"), False, "wrong_registration"),
            (("registration", "roster", 1, "generation"), 11.0, "wrong_registration"),
            (("preflight", 0, "version"), True, "preflight_failed"),
            (("preflight", 0, "direction", 0), False, "preflight_failed"),
            (("preflight", 0, "target", "slot"), True, "preflight_failed"),
            (("state_before", "model_user_writes_from_probe"), False, "probe_changed_model_state"),
        )
        for path, replacement, error in cases:
            with self.subTest(path=path, replacement=replacement):
                with self.assertRaisesRegex(r9.Rejected, f"^{error}$"):
                    r9.replay(replace_field(self.data, path, replacement))

    def test_probe_rows_reject_boolean_float_and_string_substitutions(self):
        cases = (
            (("version",), True, "unsupported_probe_version"),
            (("version",), "1", "unsupported_probe_version"),
            (("wire_version",), 1.0, "unsupported_probe_version"),
            (("context", "ordinal"), False, "wrong_context_order"),
            (("context", "run"), float(r9.RUN_ID), "wrong_context_order"),
            (("context", "phase"), False, "wrong_context_order"),
            (("source", "generation"), 10.0, "wrong_initiator_roster"),
            (("target", "slot"), True, "wrong_responder_roster"),
            (("elapsed_ns",), 200000.0, "wrong_probe_timing"),
            (("outcome",), True, "unsuccessful_probe"),
        )
        measurements = self.data["phases"]["idle"]["measurements"]
        for path, replacement, error in cases:
            with self.subTest(path=path, replacement=replacement):
                changed = replace_field(measurements, (0, *path), replacement)
                with self.assertRaisesRegex(r9.Rejected, f"^{error}$"):
                    r9.check_samples(changed, "idle")

    def test_background_ids_and_times_require_integers(self):
        for field, replacement, error in (
            ("id", False, "wrong_background_order"),
            ("scheduled_ns", float(self.loaded["background"][0]["scheduled_ns"]), "wrong_background_order"),
            ("admit_ns", float(self.loaded["background"][0]["admit_ns"]), "background_failure"),
            ("terminal_ns", True, "background_failure"),
        ):
            with self.subTest(field=field):
                changed = replace_field(self.loaded["background"], (0, field), replacement)
                with self.assertRaisesRegex(r9.Rejected, f"^{error}$"):
                    r9.check_background(changed, self.loaded["measurements"])

    def test_cli_rejects_receipts_with_equal_numeric_values_of_wrong_type(self):
        summary = r9.replay(self.data)
        controls = r9.controls(self.data)
        documents = {"scenario.json": self.data, "summary.json": summary, "controls.json": controls}
        cases = (
            ("summary.json", ("schema_version",), True, "summary_mismatch"),
            ("summary.json", ("phases", "idle", "directions", 0, "direction", 0), False, "summary_mismatch"),
            ("controls.json", ("cases", -1, "measurement_started"), 0, "controls_mismatch"),
            ("controls.json", ("cases", -1, "negotiations", 0, "wire_version"), True, "controls_mismatch"),
        )
        for file, path, replacement, error in cases:
            with self.subTest(file=file, path=path):
                changed = replace_field(documents, (file, *path), replacement)
                stdout, stderr = StringIO(), StringIO()
                with patch.object(r9, "load", side_effect=lambda _, name: changed[name]):
                    with redirect_stdout(stdout), redirect_stderr(stderr), self.assertRaises(SystemExit) as exc:
                        r9.main(["verify", "--input", "unused"])
                self.assertEqual(exc.exception.code, 1)
                self.assertEqual(stdout.getvalue(), "")
                self.assertEqual(json.loads(stderr.getvalue())["error"], error)

    def test_json_loader_rejects_duplicate_keys_at_every_level(self):
        for data in ('{"version":1,"version":1}',
                     r'{"one":[{"version":true,"versi\u006fn":1}]}',
                     '{"outer":{"one":true,"one":false}}'):
            with self.subTest(data=data):
                with patch.object(Path, "read_text", return_value=data):
                    with self.assertRaisesRegex(r9.Rejected, "^duplicate_json_key$"):
                        r9.load(Path("unused"), "scenario.json")
        with patch.object(Path, "read_text", return_value='{"value":NaN}'):
            with self.assertRaisesRegex(r9.Rejected, "^invalid_json_number$"):
                r9.load(Path("unused"), "scenario.json")


if __name__ == "__main__":
    unittest.main()
