"""Saved no-GET H6 and in-memory identity substitutions for the clean E reader."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import unittest

from sdk214 import CLEAN_SOURCE, observe_sdk, verify_terminal

ROOT = Path(__file__).resolve().parents[4] / "target/od7-pipeline-075"
H6 = ROOT / "section-199/attempt-02/evidence"
OLD_E = ROOT / "section-189/unpacked/04"


class ConnectReceiptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        grid = (H6 / "grid.json").read_bytes()
        raw = (H6 / "connect-194.jsonl").read_bytes()
        if sha256(grid).hexdigest() != "8356246e9309ddaf742977dc22c53537b6014456aa7a2f831a129916cefb2bf0":
            raise ValueError("unexpected saved H6 grid")
        cls.original = json.loads(grid)
        cls.raw = raw
        cls.h6_args = dict(
            build_profile="H6", before_mono_ns=79_964_104_612,
            expected_registration_sha256="c3bd5c0c97439ff0efdbcbe96057af6097a89f532f33b9d569f2e68830e7350d",
            expected_build_sha256="ad05b39e312dc47fd9d409c5a5bc3c135c57b8ea0d3eefca9f6744163c27f005",
            expected_connections_sha256="9ba6b20cbdd441245e08b099c5ff465430286566a66d8eadb5ca104eaff2e929",
        )

    def control(self):
        grid = deepcopy(self.original)
        grid.update(connect_receipt_source=CLEAN_SOURCE, trace_features=[], quickack_variant="E",
                    sdk_executable_sha256="1"*64, machine_id_sha256="2"*64, boot_id_sha256="3"*64,
                    snapshot_mono_ns=79_964_104_611)
        roster = []
        for slot, member in enumerate(grid["members"]):
            member["process_start_ticks"] = 100 + slot
            roster.append(dict(slot=slot, pid=member["pid"], start=member["process_start_ticks"]))
        options = dict(self.h6_args, build_profile="clean_e", expected_sdk_sha256="1"*64,
                       expected_machine_id_sha256="2"*64, expected_boot_id_sha256="3"*64,
                       expected_members=roster)
        return grid, options

    def test_saved_no_get_h6_confirms_three_accepts(self):
        receipt = observe_sdk(self.original, self.raw, **self.h6_args)
        self.assertEqual(receipt["status"], "observed")
        self.assertEqual(receipt["reasons"], [])
        self.assertEqual([(row["slot"], row["connection_generation"], row["accepted_mono_ns"])
                          for row in receipt["connections"]],
                         [(0, 75001, 71_520_549_166),
                          (1, 75002, 71_568_630_721),
                          (2, 75003, 71_612_684_460)])
        self.assertEqual(len({r[key] for r in receipt["connections"]
                              for key in ("server_inode", "client_inode")}), 6)
        self.assertIsNone(receipt["sdk_executable_sha256"])
        self.assertFalse(receipt["measurement_allowed"])

    def test_archived_clean_e_does_not_infer_generation(self):
        grid = json.loads((OLD_E/"grid.json").read_bytes())
        options = dict(self.h6_args, build_profile="clean_e", expected_build_sha256=grid["build_sha256"],
                       expected_registration_sha256=grid["registration_sha256"])
        self.assertEqual(observe_sdk(grid, None, **options)["reasons"],
                         ["connection_generation_unobserved"])
        options.update(build_profile="clean_e", expected_build_sha256=self.original["build_sha256"],
                       expected_registration_sha256=self.original["registration_sha256"])
        self.assertEqual(observe_sdk(self.original, self.raw, **options)["reasons"],
                         ["clean_e_sdk_source_unverified"])

    def test_clean_e_pins_are_independent(self):
        grid, options = self.control()
        receipt = observe_sdk(grid, self.raw, **options)
        self.assertEqual(receipt["status"], "observed")
        self.assertEqual(receipt["snapshot_mono_ns"], grid["snapshot_mono_ns"])
        self.assertEqual(receipt["connections_sha256"], sha256(self.raw).hexdigest())
        self.assertEqual([row["process_start_ticks"] for row in receipt["connections"]], [100, 101, 102])
        for path, replacement in [("boot_id_sha256", "a"*64), ("machine_id_sha256", "a"*64),
                                  ("sdk_executable_sha256", "a"*64),
                                  ("registration_sha256", "a"*64), ("trace_features", ["h6"]),
                                  ("members.0.process_start_ticks", 101), ("members.0.hc2_connections", 2),
                                  ("members.0.connection_client_socket.inode", 0),
                                  ("members.0.connection_socket.inode", 0),
                                  ("members.0.connection_generation", 88001),
                                  ("snapshot_mono_ns", options["before_mono_ns"] + 1)]:
            supplied = deepcopy(grid)
            target = supplied
            components = path.split(".")
            for component in components[:-1]:
                target = target[int(component)] if type(target) is list else target[component]
            target[components[-1]] = replacement
            with self.subTest(path=path):
                result = observe_sdk(supplied, self.raw, **options)
                self.assertEqual(result["status"], "stopped")
                self.assertEqual(result["connections"], [])

    def test_connect_transcript_rejects_truncation_and_changed_rows(self):
        def checks(raw, pin):
            return observe_sdk(self.original, raw,
                               **dict(self.h6_args, expected_connections_sha256=pin))["reasons"]
        self.assertEqual(checks(self.raw + b"\n", self.h6_args["expected_connections_sha256"]),
                         ["unsealed_sdk_connect_receipt"])
        truncated = self.raw.rstrip()
        self.assertEqual(checks(truncated, sha256(truncated).hexdigest()), ["partial_sdk_connect_record"])
        no_final_slot = b"\n".join(self.raw.splitlines()[:-1]) + b"\n"
        self.assertEqual(checks(no_final_slot, sha256(no_final_slot).hexdigest()),
                         ["connection_generation_unobserved"])
        rows = [json.loads(row) for row in self.raw.splitlines()]
        rows[-1]["accepted"] = 1
        mutated = b"".join(json.dumps(row).encode() + b"\n" for row in rows)
        self.assertEqual(checks(mutated, sha256(mutated).hexdigest()),
                         ["sdk_connect_identity_or_outcome_changed"])

    def test_end_snapshot_rejects_reconnect_and_changed_pid(self):
        grid, options = self.control()
        check = observe_sdk(grid, self.raw, **options)
        end = dict(snapshot_mono_ns=grid["snapshot_mono_ns"] + 1,
                   registration_sha256=grid["registration_sha256"], release_eligible=False,
                   issued_gets=0, members=deepcopy(grid["members"]))
        self.assertEqual(verify_terminal(grid, end, check), [])
        end["members"][2]["connection_client_socket"]["inode"] += 1
        self.assertEqual(verify_terminal(grid, end, check), ["changed_terminal_sdk_connection"])
        end["registration_sha256"] = "0"*64
        self.assertEqual(verify_terminal(grid, end, check), ["foreign_sdk_terminal"])
