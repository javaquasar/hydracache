"""Independent reader controls. Old S2/R11 observations and synthetic socket witnesses."""
from copy import deepcopy
from pathlib import Path
import json
import tempfile
import unittest

import independent215 as reader


ROOT = Path(__file__).resolve().parents[4]/"target/od7-pipeline-075"


def sockets():
    roster, members = [], []
    for i, port in enumerate(reader.PORTS[9:]):
        roster.append(dict(slot=i, pid=i+100, start=i+1000))
        server = f"127.0.0.1:{port}"
        client = f"127.0.0.1:{port+100}"
        pair = dict(inode=i+10, local=server, remote=client, state="01")
        listener = dict(inode=i+30, local=server, remote="0.0.0.0:0", state="0A")
        members.append(dict(slot=i, pid=i+100, process_start_ticks=i+1000, connection_generation=i+9,
                            hc2_addr=server, hc2_connections=1, connection_socket=pair, sockets=[listener, pair],
                            connection_client_socket=dict(inode=i+20, local=client, remote=server, state="01")))
    return dict(members=members), dict(members=deepcopy(members)), {
        "slots":[0,1,2], "client_inodes":[20,21,22]}, {"server_fds":[[30,99],[31],[32,91]]}, roster


class IndependentEvidenceTests(unittest.TestCase):
    def test_s2_archive_hash_and_raw_quorum_pages(self):
        prefix = reader.decode((ROOT/"section-211/run-04/P/prefix.json").read_bytes())
        reg = reader.object_pin(prefix["registration"])
        self.assertEqual(len(reader.verify_s2(prefix, prefix["s2"], reg)), 3)
        first, last = prefix["snapshots"]
        pins = prefix["roster"]["members"], prefix["executable_sha256"]
        self.assertEqual(reader.verify_r11(first, *pins), reader.verify_r11(last, *pins))
        first["pages"][2][-1]["partitions"][-1]["certified_version"] = 1
        self.assertRaisesRegex(ValueError, "nonempty_or_missing_partition", reader.verify_r11, first, *pins)

    def test_r11_divergence_and_s2_birth(self):
        prefix = reader.decode((ROOT/"section-211/run-04/P/prefix.json").read_bytes())
        reg, sidecars = reader.object_pin(prefix["registration"]), deepcopy(prefix["s2"])
        prefix["roster"]["members"][2]["start"] += 1
        with self.assertRaisesRegex(ValueError, "changed_s2_roster"):
            reader.verify_s2(prefix, sidecars, reg)
        snapshot = prefix["snapshots"][0]
        snapshot["end"][1]["leader"]["term"] = 2
        with self.assertRaisesRegex(ValueError, "authority_changed"):
            reader.verify_r11(snapshot, snapshot["members"], prefix["executable_sha256"])

    def test_handshake_retry_and_foreign_generation(self):
        roster = sockets()[-1]
        reg = "a"*64
        rows = [dict(slot=i, pid=roster[i]["pid"], connection_generation=i+9, attempt=1,
                     registration_sha256=reg, start_mono_ns=i*10+10, finish_mono_ns=i*10+12,
                     accepted=True, error_code=None, error_detail=None) for i in range(3)]
        rows.insert(1, dict(rows[1], start_mono_ns=16, finish_mono_ns=18, accepted=False,
                            error_code="controlled", error_detail=None))
        rows[2]["attempt"] = 2
        self.assertEqual(reader.verify_transcript(rows, roster, reg, [9,10,11], 1, 50), ([1,2,1], [12,22,32]))
        rows[3]["connection_generation"] = 10
        with self.assertRaisesRegex(ValueError, "handshake_identity_changed"):
            reader.verify_transcript(rows, roster, reg, [9,10,11], 1, 50)

    def test_socket_mutations(self):
        for expected, mutate in (
                ("changed_terminal_socket", lambda args: args[1]["members"][0].update(pid=999)),
                ("changed_process_birth", lambda args: args[4][1].update(start=999)),
                ("client_close_inode_mismatch", lambda args: args[2].update(client_inodes=[20,21,25])),
                ("server_socket_still_open", lambda args: args[3]["server_fds"][1].append(11)),
                ("server_socket_still_open", lambda args: args[3]["server_fds"][1].clear()),
                ("missing_closed_slot", lambda args: args[2].update(slots=[0,1]))):
            with self.subTest(expected=expected):
                args = sockets()
                self.assertEqual(reader.verify_sockets(*args), ([9,10,11], [20,21,22], [10,11,12]))
                mutate(args)
                self.assertRaisesRegex(ValueError, expected, reader.verify_sockets, *args)
        args = sockets()
        args[1]["members"][0]["sockets"].append(
            dict(inode=200, local="127.0.0.1:2000", remote="127.0.0.1:3000", state="01"))
        self.assertEqual(reader.verify_sockets(*args), ([9,10,11], [20,21,22], [10,11,12]))

    def test_manifest_changes(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temp:
            root = Path(temp)
            (root/"e").write_bytes(b"e")
            raw = b'{"e":"'+reader.pin(b"e").encode()+b'"}'
            (root/"manifest.json").write_bytes(raw)
            self.assertEqual(reader.sealed(root, reader.pin(raw))[1], {"e":b"e"})
            self.assertRaisesRegex(ValueError, "different_manifest_pin", reader.sealed, root, "0"*64)
            (root/"e").write_bytes(b"d")
            self.assertRaisesRegex(ValueError, "file_hash_or_coverage", reader.sealed, root, reader.pin(raw))

    def test_same_bytes_with_duplicate_keys_rejected(self):
        self.assertRaisesRegex(ValueError, "duplicate_json_key", reader.decode, b'{"issued_gets":2,"issued_gets":0}')

    def test_complete_recount_and_submitted_counter(self):
        prefix = reader.decode((ROOT/"section-211/run-04/P/prefix.json").read_bytes())
        first, last = prefix["snapshots"]
        start = first["end_ns"]+1
        reg = prefix["registration"]
        roster = prefix["roster"]["members"]
        registration = reader.object_pin(reg)
        daemon = prefix["executable_sha256"]
        sdk = "f"*64
        opening, _, closed, lifecycle, _ = sockets()
        transcript = []
        observed = []
        for i,m in enumerate(roster):
            opening["members"][i].update(pid=m["pid"], process_start_ticks=m["start"])
            fin = start+2*i+2
            transcript.append(dict(slot=i, pid=m["pid"], attempt=1, start_mono_ns=fin-1,
                                   finish_mono_ns=fin, accepted=True, error_code=None, error_detail=None,
                                   connection_generation=i+9, registration_sha256=registration))
            observed.append(dict(slot=i, pid=m["pid"], process_start_ticks=m["start"],
                                 accepted_mono_ns=fin, connection_generation=i+9,
                                 client_inode=i+20, server_inode=i+10))
        wall = (reg["not_before_unix_ms"]+3000)*1_000_000
        machine = dict(machine_id_sha256="b"*64, boot_id_sha256="c"*64)
        clock = dict(mono_before_ns=start+9, unix_ns=wall, mono_after_ns=start+10)
        base = dict(registration_sha256=registration, release_eligible=False)
        opening.update(base, **machine, schema_version=1, quickack_variant="E", trace_features=[],
                       connect_receipt_source="sdk_handshake_clean_e", snapshot_mono_ns=start+7,
                       build_sha256=daemon, sdk_executable_sha256=sdk)
        terminal = dict(base, snapshot_mono_ns=start+12, members=opening["members"],
                        issued_gets=0, submitted_by_slot=[0,0,0])
        closed.update(base, snapshot_mono_ns=start+13, issued_gets=0)
        lifecycle.update(status="closed", helper_exit=0, helper_pid=999, helper_start_ticks=1000,
                         argv=reader.ARGV, server_sha256=daemon, e_sha256=sdk, registration_sha256=registration,
                         start_ns=start, opened_ns=start+8, release_ns=start+11, helper_exit_ns=start+14,
                         server_check_ns=start+15, issued_gets=0, r9_commands=0)
        raw = lambda obj: json.dumps(obj, separators=(",", ":")).encode()
        log_lines = b"\n".join(raw(row) for row in transcript)+b"\n"
        opening_receipt = dict(status="observed", connections_sha256=reader.pin(log_lines), connections=observed)
        close_receipt = dict(opening_receipt, status="closed", terminal_sha256=reader.pin(raw(terminal)),
                             closed_sha256=reader.pin(raw(closed)), closed_mono_ns=start+13, helper_exit=0)
        prefix.update(connection_only=True, preflight=None, connection_open=opening_receipt,
                      connection_close=close_receipt, connection_errors=[], r9_worker_enabled=False, issued_r9=0)
        passport = dict(base, **machine, mode="P", scope="local_connection_only", opening_command_sha256=None,
                        builds=dict(server_sha256=daemon, e_sha256=sdk), roster_id=reg["id"], clock=clock,
                        monotonic_to_unix_offset_bounds_ns=[wall-start-10, wall-start-9],
                        registration_unix_ms=[reg["not_before_unix_ms"], reg["expires_unix_ms"]],
                        members=[dict(slot=i, pid=m["pid"], process_start_ticks=m["start"],
                                      tls_leaf_sha256=bytes(reg["members"][i]["leaf_sha256"]).hex())
                                 for i,m in enumerate(roster)],
                        r11=dict(map_sha256=reader.MAP_SHA, epoch=first["begin"][0]["leader"]["epoch"],
                                 leader_slot=2, term=1, partitions=271, start_ns=first["start_ns"],
                                 end_ns=first["end_ns"]), s2_sha256=reader.object_pin(prefix["s2"]),
                        connections=observed)
        passport_pin = reader.pin(raw(passport))
        row = dict(previous_sha256=passport_pin, passport_sha256=passport_pin, ordinal=0,
                   record=dict(kind="terminal", status="stopped", issued=0, confirmed=0, outstanding=0))
        index = dict(schema="od7.prefix.v1", status="stopped", records=1, passport_sha256=passport_pin,
                     last_sha256=reader.pin(raw(row)), release_eligible=False, measurement_allowed=False, publishable=False)
        files = {
            "lifecycle.json":raw(lifecycle), "P/prefix.json":raw(prefix), "P/receipts-214/passport.json":raw(passport),
            "P/receipts-214/primary/index.json":raw(index), "P/receipts-214/primary/000000.json":raw(row),
            "sdk/connect-grid.json":raw(opening), "sdk/connect-terminal.json":raw(terminal), "sdk/connect-closed.json":raw(closed),
            "sdk/connect-194.jsonl":log_lines, "sdk/release":b"",
            "helper.log":f"running 1 test\ntest {reader.TEST} ... ok\ntest result: ok. 1 passed; 0 failed; 0 ignored;\n".encode(),
            **{f"P/s2-{n}.json":raw(obj) for n,obj in prefix["s2"].items()},
        }
        with tempfile.TemporaryDirectory(dir=ROOT) as temp:
            root = Path(temp)

            def export():
                for name, blob in files.items():
                    path = root/name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(blob)
                manifest = raw({name:reader.pin(blob) for name,blob in files.items()})
                (root/"manifest.json").write_bytes(manifest)
                return reader.pin(manifest)

            self.assertEqual(reader.verify_attempt(root, export())["closed_slots"], [0,1,2])
            terminal["submitted_by_slot"][1] = 1
            files["sdk/connect-terminal.json"] = raw(terminal)
            self.assertRaisesRegex(ValueError, "unexpected_requests", reader.verify_attempt, root, export())
