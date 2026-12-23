"""Synthetic P connection input and regression tests for the §186 gate."""

from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from connections import COLLECTOR_MISSING, FIXTURE_SCOPE, LIVE_SCOPE, SDK_FILE, SOCKET_FILE
from connections import verify, verify_fixture


ATTEMPT = "synthetic-p-connection-01"
POSITION = "p-short-e-linux-1-p"
SPECIFICATION = "1" * 64
BEFORE_NS = 2000
ROOT = Path(__file__).resolve().parents[4]
WORK = ROOT / "target/od7-pipeline-075/section-186/connection"


def fixture():
    """Return three independent documents for the offline positive control."""
    generator = dict(pid=30, role="generator", slot=None, start_ticks=7000)
    processes = [generator]
    members, handshakes, pairs = [], [], []
    for slot in range(3):
        generation, pid = 75001 + slot, 40 + slot
        process = dict(pid=pid, role="member", slot=slot, start_ticks=8000 + slot)
        processes.append(process)
        member = dict(slot=slot, pid=pid, node_id=f"fixture-node-{slot}", loopback=True,
                      connection_generation=generation, listeners=dict(hc2_slot=9 + slot))
        members.append(member)
        remote = dict(address="127.0.0.1", port=30000 + slot)
        local = dict(address="127.0.0.1", port=40000 + slot)
        handshakes.append(dict(slot=slot, endpoint=remote, socket_inode=100 + slot,
                               connect_started_ns=1001 + 10 * slot, sdk_ok_ns=1002 + 10 * slot,
                               sdk_connect_ok=True, submitted_generation=generation,
                               handshake_correlation_id=1,
                               handshake_ack=dict(ack_connection_generation=generation,
                                                  envelope_connection_generation=generation,
                                                  ack_protocol_generation=6,
                                                  envelope_protocol_generation=6, correlation_id=1)))
        pairs.append(dict(slot=slot, observed_ns=1040, state="ESTABLISHED", hc2_slot=9 + slot,
                          generator=generator, member=dict(process, node_id=member["node_id"]),
                          generator_local=local, generator_peer=remote, member_local=remote,
                          member_peer=local, generator_socket_inode=100 + slot,
                          member_socket_inode=200 + slot))
    binding = dict(schema_version=1, attempt=ATTEMPT, position=POSITION, scope=FIXTURE_SCOPE,
                   specification=SPECIFICATION, clock="CLOCK_MONOTONIC", boot_id="2" * 32,
                   netns_inode=501)
    run = dict(processes=[dict(pid=x["pid"], role=x["role"], slot=x["slot"]) for x in processes], members=members)
    sdk = dict(binding, source="p_sdk_handshake", generator=generator, connections=handshakes)
    sockets = dict(binding, source="p_proc_socket_pairs", processes=processes, connections=pairs)
    # Documents are independently written, even where the synthetic values match.
    return tuple(json.loads(json.dumps(doc)) for doc in (run, sdk, sockets))


def write_fixture(directory, sdk, sockets):
    for name, value in ((SDK_FILE, sdk), (SOCKET_FILE, sockets)):
        (directory / name).write_text(json.dumps(value), encoding="utf-8")


class ConnectionsTests(unittest.TestCase):
    def setUp(self):
        WORK.mkdir(parents=True, exist_ok=True)
        self.folder = Path(self.enterContext(TemporaryDirectory(dir=WORK)))
        self.run_doc, self.sdk, self.sockets = fixture()

    def inspect(self, checker=verify_fixture, before_ns=BEFORE_NS):
        return checker(self.folder, ATTEMPT, POSITION, SPECIFICATION, self.run_doc, before_ns)

    def assert_blocked(self, result, reason):
        self.assertIs(result["verified"], False)
        self.assertIn(reason, result["missing"])
        self.assertIs(result["execution_authorized"], False)
        self.assertEqual(result["issued_gets"], 0)

    def test_synthetic_connection_evidence_is_diagnostic(self):
        write_fixture(self.folder, self.sdk, self.sockets)
        result = self.inspect()
        self.assertEqual(result, dict(scope=FIXTURE_SCOPE, verified=True, missing=[],
                                      execution_authorized=False, issued_gets=0))
        self.assert_blocked(self.inspect(verify), COLLECTOR_MISSING)

    def test_relabeling_fixture_cannot_enable_live_verification(self):
        self.sdk["scope"] = self.sockets["scope"] = LIVE_SCOPE
        write_fixture(self.folder, self.sdk, self.sockets)
        self.assertEqual(self.inspect(verify)["missing"], [COLLECTOR_MISSING])
        self.assert_blocked(self.inspect(), f"attempt binding {SDK_FILE}")

    def test_run_declaration_alone_refused(self):
        (self.folder / "run.json").write_text(json.dumps(self.run_doc), encoding="utf-8")
        result = self.inspect(verify)
        self.assertEqual(result["scope"], LIVE_SCOPE)
        self.assert_blocked(result, f"missing regular primary file {SDK_FILE}")

    def test_archived_s2_roster_alone_refused(self):
        archive = (ROOT / "target/od7-pipeline-075/section-175c"
                   / "s2-175c-aa/attempts/aa-b-linux-1/archive/data/evidence")
        path = archive / "run.json"
        if not path.is_file():
            self.skipTest("retained S2 archive unavailable")
        self.run_doc = json.loads(path.read_bytes())
        result = verify(archive, ATTEMPT, POSITION, SPECIFICATION, self.run_doc, BEFORE_NS)
        self.assert_blocked(result, f"missing regular primary file {SDK_FILE}")

    def test_one_missing_primary_file_refused(self):
        write_fixture(self.folder, self.sdk, self.sockets)
        (self.folder / SOCKET_FILE).unlink()
        self.assert_blocked(self.inspect(), f"missing regular primary file {SOCKET_FILE}")

    def test_malformed_and_duplicate_primary_fields_refused(self):
        for raw in ('{', '{"scope":"synthetic", "scope":"live"}'):
            with self.subTest(raw=raw):
                (self.folder / SDK_FILE).write_text(raw, encoding="utf8")
                self.assert_blocked(self.inspect(), f"unreadable primary file {SDK_FILE}")

    def test_attempt_clock_and_namespace_binding(self):
        for key, wrong, reason in (
            ("attempt", "other", f"attempt binding {SOCKET_FILE}"),
            ("position", "other", f"attempt binding {SOCKET_FILE}"),
            ("specification", "2" * 64, f"attempt binding {SOCKET_FILE}"),
            ("clock", "CLOCK_REALTIME", f"source or clock {SOCKET_FILE}"),
            ("source", "configuration", f"source or clock {SOCKET_FILE}"),
            ("boot_id", "3" * 32, "clock or namespace mismatch"),
            ("netns_inode", 502, "clock or namespace mismatch"),
        ):
            with self.subTest(field=key):
                sockets = dict(self.sockets, **{key: wrong})
                write_fixture(self.folder, self.sdk, sockets)
                self.assert_blocked(self.inspect(), reason)

    def test_slot_endpoint_handshake_and_pid_contradictions(self):
        cases = (
            ("slot", "SDK connection roster", lambda r, s, p: s["connections"][0].update(slot=1)),
            ("connect success", "successful SDK connect missing",
             lambda r, s, p: s["connections"][0].update(sdk_connect_ok=1)),
            ("ack generation", "HC/2 handshake generation",
             lambda r, s, p: s["connections"][0]["handshake_ack"].update(ack_connection_generation=75002)),
            ("envelope generation", "HC/2 handshake generation",
             lambda r, s, p: s["connections"][0]["handshake_ack"].update(envelope_connection_generation=75002)),
            ("ack correlation", "HC/2 handshake correlation",
             lambda r, s, p: s["connections"][0]["handshake_ack"].update(correlation_id=2)),
            ("protocol generation", "HC/2 wire protocol generation",
             lambda r, s, p: s["connections"][0]["handshake_ack"].update(ack_protocol_generation=75001)),
            ("membership in place of HC/2", "HC/2 handshake generation",
             lambda r, s, p: s["connections"][0]["handshake_ack"].update(
                 ack_connection_generation=p["processes"][1]["start_ticks"])),
            ("peer", "SDK endpoint or established socket pair",
             lambda r, s, p: p["connections"][0]["generator_peer"].update(port=99)),
            ("member tuple", "SDK endpoint or established socket pair",
             lambda r, s, p: p["connections"][0]["member_peer"].update(port=99)),
            ("state", "SDK endpoint or established socket pair",
             lambda r, s, p: p["connections"][0].update(state="SYN_SENT")),
            ("SDK process", "observed process incarnation", lambda r, s, p: s["generator"].update(pid=91)),
            ("member start", "socket member incarnation or listener slot",
             lambda r, s, p: p["connections"][0]["member"].update(start_ticks=75001)),
            ("member identity", "socket member incarnation or listener slot",
             lambda r, s, p: p["connections"][0]["member"].update(node_id="foreign")),
            ("listener slot", "socket member incarnation or listener slot",
             lambda r, s, p: p["connections"][0].update(hc2_slot=10)),
            ("PID alias", "S2 process PIDs", lambda r, s, p: r["processes"][0].update(pid=40)),
            ("socket reuse", "SDK socket inode or reused socket",
             lambda r, s, p: p["connections"][0].update(member_socket_inode=101)),
        )
        for case, reason, change in cases:
            with self.subTest(case=case):
                run, sdk, sockets = deepcopy((self.run_doc, self.sdk, self.sockets))
                change(run, sdk, sockets)
                write_fixture(self.folder, sdk, sockets)
                self.assert_blocked(verify_fixture(self.folder, ATTEMPT, POSITION, SPECIFICATION,
                                                   run, BEFORE_NS), reason)

    def test_receipt_must_be_observed_strictly_before_first_window(self):
        write_fixture(self.folder, self.sdk, self.sockets)
        for cutoff in (1040, 1000, True):
            with self.subTest(cutoff=cutoff):
                self.assert_blocked(self.inspect(before_ns=cutoff), "connection not observed before the first window")
        self.sockets["connections"][0]["observed_ns"] = 1001
        write_fixture(self.folder, self.sdk, self.sockets)
        self.assert_blocked(self.inspect(), "connection not observed before the first window")


if __name__ == "__main__":
    unittest.main()
