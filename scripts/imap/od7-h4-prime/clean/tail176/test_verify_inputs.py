import copy
import io
import json
import tarfile
import unittest
from unittest.mock import patch

import verify_inputs as verify


def window(start):
    attempts, releases, reaps = [], [], []
    for i in range(3):
        at = round(i * 1e9 / verify.RATE)
        attempts.append(dict(id=i, owner_slot=i, endpoint_slot=i, scheduled_ns=at,
                             released_ns=at + 2, permit_ns=at + 3, worker_start_ns=at + 4,
                             key_ready_ns=at + 5, primary=dict(start_ns=at + 6, reply_ns=at + 7, issue=None),
                             done_ns=at + 8, issue=None, restore=None, key_return_ns=None,
                             observed_value_sha256="a" * 64))
        releases.append(dict(id=i, deadline_mono_ns=start + at, ticket_receive_ns=at + 1))
        reaps.append(dict(id=i, reaped_ns=at + 9))
    return dict(passed=True, stop_reason=None, transport=None, window_end_ns=1_200_000,
                timer=dict(error=None, producer_terminal="completed"),
                clock=dict(start_mono_ns=start, bridge_before_ns=start - 5_000_001,
                           bridge_after_ns=start - 4_999_999, start_lead_ns=5_000_000),
                phase=dict(attempts=attempts, first_failure_id=None, planned=3, elapsed_ns=1_300_000),
                releases=releases, reaps=reaps)


class Windows(unittest.TestCase):
    def setUp(self):
        for attribute, value in (("COUNTS", dict(warmup=3, measurement=3)),
                                 ("QUOTAS", dict(warmup=(1, 1, 1), measurement=(1, 1, 1)))):
            mock = patch.object(verify, attribute, value)
            mock.start()
            self.addCleanup(mock.stop)
        self.block = dict(index=0, arm="A", generator="linux", issue=None, marked=False,
                          plan_sha256=verify.PLAN_SHA, warmup_count=3, server_marks=None, passed=True,
                          placement_stable=True, write_counters_unchanged=True,
                          server_off={"Ok": {"unchanged": True}}, warmup=window(50_000_000),
                          measurement=window(57_000_000))

    def test_warmup_history(self):
        history = verify.block(self.block, 0, dict(order="ABBABAAB"))["history"]
        self.assertEqual(history["drain_to_measurement_start_ns"], 5_700_000)
        self.assertEqual(history["last_same_owner_warmup_reply_to_first_sdk_ns"], 6_999_999)
        self.assertLess(history["last_warmup_reply_to_first_sdk_ns"],
                        history["last_same_owner_warmup_reply_to_first_sdk_ns"])

    def test_warmup_failure_refused(self):
        self.block["warmup"]["passed"] = False
        with self.assertRaisesRegex(ValueError, "incomplete window"):
            verify.block(self.block, 0, dict(order="ABBABAAB"))

    def test_overlapping_warmup_and_measurement_refused(self):
        self.block["measurement"] = window(56_000_000)
        with self.assertRaisesRegex(ValueError, "warmup drain overlaps"):
            verify.block(self.block, 0, dict(order="ABBABAAB"))

    def test_server_sensor_refused(self):
        self.block["server_marks"] = []
        with self.assertRaisesRegex(ValueError, "server sensors enabled"):
            verify.block(self.block, 0, dict(order="ABBABAAB"))

    def test_duplicate_ids_refused(self):
        for field in ("releases", "reaps"):
            with self.subTest(field=field):
                bad = copy.deepcopy(self.block["warmup"])
                bad[field][2]["id"] = 1
                with self.assertRaisesRegex(ValueError, "duplicated dispatch ID"):
                    verify.window(bad, "warmup")
        bad = self.block["warmup"]
        bad["phase"]["attempts"][2]["id"] = 1
        with self.assertRaisesRegex(ValueError, "invalid warmup GET ID 2"):
            verify.window(bad, "warmup")

    def test_reap_before_get_completion_refused(self):
        bad = self.block["measurement"]
        bad["reaps"][2]["reaped_ns"] -= 2
        with self.assertRaisesRegex(ValueError, "invalid measurement timing for ID 2"):
            verify.window(bad, "measurement")

    def test_owner_quota_refused(self):
        self.block["warmup"]["phase"]["attempts"][2].update(owner_slot=0, endpoint_slot=0)
        with self.assertRaisesRegex(ValueError, "wrong warmup quotas"):
            verify.window(self.block["warmup"], "warmup")


class Archives(unittest.TestCase):
    def archive(self, entries, expected):
        spec = dict(attempt_id="aa-b-linux-1", scope="s2-175c-aa")
        export = dict(area="attempts", key=spec["attempt_id"], scope=spec["scope"], session="replay",
                      files=expected)
        raw = json.dumps(export).encode()
        tar = io.BytesIO()
        with tarfile.open(fileobj=tar, mode="w:gz") as stream:
            for name, data in [*entries, ("export-receipt.json", raw)]:
                item = tarfile.TarInfo(name)
                item.size = len(data)
                stream.addfile(item, io.BytesIO(data))
        tar.seek(0)
        verify.archive_inputs(tar, dict(session="replay", files_checked=len(expected),
                                        manifest_sha256=verify.digest(raw), byte_limit=1_000_000),
                              spec, {})

    def test_traversal_member_refused(self):
        with self.assertRaisesRegex(ValueError, "unsafe"):
            self.archive([("../outside", b"{}")], {})

    def test_repeated_member_refused(self):
        with self.assertRaisesRegex(ValueError, "repeated"):
            self.archive([("readme", b"1"), ("readme", b"1")], {})

    def test_export_digest_and_size_refused(self):
        unsigned = verify.digest(b"old")
        for record in (dict(bytes=3, sha256=unsigned), dict(bytes=4, sha256=verify.digest(b"new"))):
            with self.subTest(record=record), self.assertRaisesRegex(ValueError, "incorrect export manifest"):
                self.archive([("readme", b"new")], dict(readme=record))

    def test_duplicate_json_key_refused(self):
        with self.assertRaisesRegex(ValueError, "duplicate JSON key"):
            verify.decode(b'{"sha256":"old","sha256":"new"}')

    def test_duplicate_registration_name_refused(self):
        with self.assertRaisesRegex(ValueError, "duplicate position or registration name"):
            verify.index([{"name": "same"}, {"name": "same"}], "name")


if __name__ == "__main__":
    unittest.main()
