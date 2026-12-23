import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest

import blocks


def admitted(ident, offset, slot):
    row = dict(id=ident, owner_slot=slot, endpoint_slot=slot, scheduled_ns=offset,
               released_ns=offset+3, permit_ns=offset+4, worker_start_ns=offset+5,
               primary=dict(start_ns=offset+6, reply_ns=offset+70, issue=None),
               done_ns=offset+71, issue=None)
    release = dict(id=ident, sequence=ident, decision_ns=offset, wake_kind="slept",
                   producer_release_ns=offset+1, producer_release_mono_ns=501+offset, ticket_receive_ns=offset+2)
    return row, release


def complete_window():
    a, ea = admitted(0, 0, 0)
    b, eb = admitted(1, 10, 1)
    return dict(phase=dict(attempts=[a,b], elapsed_ns=85, planned=2, peak_active=2,
                           first_failure_id=None), releases=[ea,eb],
                reaps=[dict(id=0, sequence=2, reaped_ns=72),dict(id=1, sequence=3, reaped_ns=83)],
                active_at_window_end=2, window_end_ns=20, passed=True,
                clock=dict(start_mono_ns=500, bridge_before_ns=493, bridge_after_ns=498, start_lead_ns=5), timer=dict(producer_terminal="complete"),
                transport=None)


class ReconstructionTests(unittest.TestCase):
    def test_only_the_bracketed_timer_boundary_can_cross(self):
        window = complete_window()
        signal = window["releases"][1]
        signal.update(producer_release_ns=15, producer_release_mono_ns=515)
        result = blocks.analyze_phase(window)
        self.assertEqual(result["clock_bridge"]["negative_ticket_residuals"],
                         [{"id": 1, "receipt_minus_emit_ns": -3}])
        self.assertEqual(result["all"]["p99"]["total_ns"], 70)
        signal.update(producer_release_ns=16, producer_release_mono_ns=516)
        with self.assertRaises(ValueError):
            blocks.analyze_phase(window)
        signal.update(producer_release_ns=15, producer_release_mono_ns=515)
        window["phase"]["attempts"][1]["released_ns"] = 11
        with self.assertRaises(ValueError):
            blocks.analyze_phase(window)

    def test_completed_work_sum_by_id(self):
        trial = blocks.analyze_phase(complete_window())
        self.assertEqual(trial["peak_active"], 2)
        self.assertEqual(trial["all"]["p99_rank"], 2)
        row = trial["all"]["p99"]
        self.assertEqual((row["id"], row["total_ns"], row["sdk_ns"], row["before_sdk_ns"]),
                         (1,70,64,6))
        self.assertEqual(row["before_sdk_ns"], sum(row[key] for key in
                         ("producer_lag_ns","ticket_wait_ns","receipt_to_release_ns",
                          "release_to_permit_ns","permit_to_worker_ns","worker_to_sdk_ns")))
        self.assertEqual(trial["reply_gap_during_issuing"]["elapsed_ns"], 20)
        self.assertEqual(trial["bins"][0]["successful_reaps_by_slot"], [1,1,0])

    def test_limit_has_one_more_release_than_admission(self):
        pairs = [admitted(i, i, i%3) for i in range(blocks.LIMIT)]
        for i,(r, _) in enumerate(pairs):
            r["primary"]["reply_ns"] = 2000+i
            r["done_ns"] = 2001+i
        denied, event = admitted(blocks.LIMIT, blocks.LIMIT, 0)
        denied.update(permit_ns=None, owner_slot=None, endpoint_slot=None, worker_start_ns=None,
                      primary=dict(start_ns=None, reply_ns=None, issue=None), done_ns=None,
                      issue=dict(kind="in_flight_limit", limit=blocks.LIMIT))
        # The worker of the last admitted request needs to start before the refusal.
        denied["released_ns"] = 1100
        window = complete_window()
        window.update(releases=[e for _,e in pairs]+[event], window_end_ns=1101,
                      active_at_window_end=blocks.LIMIT, passed=False)
        window["phase"] = dict(attempts=[r for r,_ in pairs]+[denied], elapsed_ns=3100,
                               planned=blocks.LIMIT+1, peak_active=blocks.LIMIT,
                               first_failure_id=blocks.LIMIT)
        window["reaps"] = [dict(id=i, sequence=blocks.LIMIT+1+i, reaped_ns=2002+i)
                           for i in range(blocks.LIMIT)]
        trial = blocks.analyze_phase(window)
        self.assertEqual(trial["released"], blocks.LIMIT+1)
        self.assertEqual(trial["admitted"], blocks.LIMIT)
        self.assertEqual(trial["reaped"], blocks.LIMIT)
        failure = trial["failures"][0]
        self.assertEqual(failure["queue"]["stages"], {"sdk_pending":blocks.LIMIT})
        self.assertEqual(failure["queue"]["active_by_slot"], [342,341,341])
        self.assertEqual(failure["queue"]["thresholds"]["1024"]["sustained_since_ns"], 1027)
        self.assertEqual(failure["queue"]["responses_after_stop_by_slot"], [342,341,341])

    def test_sequence_and_active_boundary_fail_closed(self):
        broken = complete_window()
        broken["active_at_window_end"] = 1
        with self.assertRaisesRegex(ValueError, "queue fails reconciliation"):
            blocks.analyze_phase(broken)
        broken = complete_window()
        broken["reaps"][1]["sequence"] = 2
        with self.assertRaisesRegex(ValueError, "sequence gap"):
            blocks.analyze_phase(broken)

    def test_sdk_witness_must_be_inside_call(self):
        trial = complete_window()
        trial["transport"] = {"rows":[dict(id=0, invoke_submit_ns=7, grpc_request_stream_poll_ns=8,
                                             grpc_decoded_response_ns=69, invoke_done_ns=70)]}
        row = blocks.analyze_phase(trial)["groups"]["0"]["p99"]
        self.assertEqual(row["sdk_poll_to_decode_ns"], 61)
        trial["transport"]["rows"][0]["grpc_decoded_response_ns"] = 80
        with self.assertRaisesRegex(ValueError, "witness outside call"):
            blocks.analyze_phase(trial)

    def test_pending_stage_is_sampled_at_the_specified_boundary(self):
        trial = complete_window()
        a = blocks.operation(trial["phase"]["attempts"][0], trial["releases"][0], trial["reaps"][0],
                             1, dict(invoke_submit_ns=7, grpc_request_stream_poll_ns=8,
                                     grpc_decoded_response_ns=69, invoke_done_ns=70))
        b = blocks.operation(trial["phase"]["attempts"][1], trial["releases"][1], trial["reaps"][1],2,None)
        snapshots = [blocks.pending_snapshot([0,1], stamp, {0:a,1:b})["sdk_pending_by_slot"]
                     for stamp in (7, 42, 69)]
        self.assertEqual(snapshots[0], [{"before_grpc_request_poll":1}, {}, {}])
        self.assertEqual(snapshots[1], [{"grpc_poll_to_response_decode":1}, {"missing_witness":1}, {}])
        self.assertEqual(snapshots[2], [{"response_decode_to_sdk_reply":1}, {"missing_witness":1}, {}])


class ArchiveTests(unittest.TestCase):
    def test_both_integrity_layers(self):
        # Test files stay in the writable checkout because of the Win32 sandbox.
        base = Path.cwd() / "target/od7-pipeline-075/section-163/block-dev"
        with tempfile.TemporaryDirectory(dir=base) as tmp:
            root = Path(tmp)
            path = root / "probe.tar.gz"
            receipt = dict(tag="probe", qualification=False, scope="local_loopback")
            body = json.dumps(receipt).encode("utf-8")
            for authenticated in (True, False):
                inner_hash = hashlib.sha256(body).hexdigest() if authenticated else "0"*64
                with tarfile.open(path, "w:gz") as tar:
                    for name, content in (("receipt.json", body),
                                          ("SHA256SUMS", (inner_hash+"  receipt.json\n").encode())):
                        info = tarfile.TarInfo(name)
                        info.size = len(content)
                        tar.addfile(info, io.BytesIO(content))
                sidecar = dict(bytes=path.stat().st_size, files=2, receipt=receipt,
                               sha256=hashlib.sha256(path.read_bytes()).hexdigest())
                side = root / "probe.json"
                side.write_text(json.dumps(sidecar), encoding="utf-8")
                if authenticated:
                    self.assertEqual(blocks.archive(root, "probe")[1], receipt)
                    side.write_text(json.dumps(sidecar | {"bytes":1}), encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, "outer archive checksum or length"):
                        blocks.archive(root, "probe")
                else:
                    with self.assertRaisesRegex(ValueError, "internal checksum or membership"):
                        blocks.archive(root, "probe")


if __name__ == "__main__":
    unittest.main()
