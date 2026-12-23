"""Offline regression controls for the full-C4 journal, authority and failure retention."""

from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import zipfile

from c4_177 import matrix
from c4_177c import compose, endpoint, full, transport


TESTER = matrix.SECTION / "section-177c/guard-tests"


def generated(name, code):
    module = ModuleType(name)
    module.__file__ = f"{name}.py"
    exec(compile(code, module.__file__, "exec"), module.__dict__)
    return module


def request(row, **extra):
    record = dict(attempt_id=row.attempt_id, local_only=False, stand_authorized=True, qualification=False,
                  runtime="s2-c4-full", stop_at="never", row=asdict(row),
                  network_evidence="private_lo_tc", profile="P", **extra)
    return dict(record, key=matrix.digest(matrix.json_bytes(record)))


def store(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(matrix.json_bytes(value))


def snapshot(folder):
    return {p.relative_to(folder).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns)
            for p in folder.rglob("*") if p.is_file()}


class Guards(unittest.TestCase):
    def setUp(self):
        TESTER.mkdir(parents=True, exist_ok=True)
        temporary = TemporaryDirectory(prefix="guards-", dir=TESTER)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.requests = [request(row) for row in matrix.roster()[4:]]
        self.journal = generated("test_cal_journal", compose.journal())
        self.ledger = self.root / "journal"

    def response(self, issued, folder):
        export = folder / "export"
        export.mkdir()
        (export / "evidence.tar.gz").write_bytes(b"synthetic archive for testing journal reservation only")
        store(export / "export-receipt.json", dict(attempt_id=issued["attempt_id"], key=issued["key"]))
        return dict(attempt_id=issued["attempt_id"], key=issued["key"])

    def validate(self, issued, folder, response):
        self.assertEqual(self.journal._record(folder / "reservation.json")[0]["key"], issued["key"])
        self.assertEqual(issued["key"], response["key"])
        ranks = []
        for arm in "AB":
            ns = 1000 if issued["row"]["policy"] == "B" else 1050 + int(
                (issued["row"]["payload_bytes"],issued["row"]["replicate"],arm) in getattr(self,"failures",set()))
            for role, count in (("all",49152), ("F0",16400), ("F1",16324), ("L2",16428)):
                ranks.append(dict(position=issued["attempt_id"],arm=arm, role=role, count=count,
                                  rank=(count*99+99)//100, schedule_ns=ns))
        return dict(passed=True, ranks=ranks)

    def advance(self, through, sender=None, requests=None):
        return self.journal.advance(self.ledger, self.requests if requests is None else requests,
                                    through, self.response if sender is None else sender, self.validate)

    def test_replay_exact_prefix_never_reserves_the_next_key(self):
        for count in (1, 2):
            with self.subTest(count=count):
                self.advance(count)
                before = snapshot(self.ledger)
                self.assertEqual(len(full.replay(self.journal, self.ledger, self.requests, count, self.validate)), count)
                with self.assertRaisesRegex(ValueError, "exact confirmed prefix"):
                    full.replay(self.journal, self.ledger, self.requests, count+1, self.validate)
                self.assertEqual(snapshot(self.ledger), before)
                self.assertFalse((self.ledger / self.requests[count]["attempt_id"]).exists())

    def test_ninth_issue_is_refused_before_transport(self):
        for count in range(1, 9):
            self.advance(count)
        send = Mock(side_effect=AssertionError("attempted ninth transport call"))
        with self.assertRaisesRegex(ValueError, "invalid through"):
            self.advance(9, send)
        send.assert_not_called()
        self.assertEqual(len((self.ledger / "ledger.jsonl").read_bytes().splitlines()), 16)

    def test_reordered_issue_is_refused_before_transport(self):
        altered = [self.requests[1], self.requests[0], *self.requests[2:]]
        send = Mock(side_effect=AssertionError("attempted transport out of order"))
        with self.assertRaisesRegex(ValueError, "reordered"):
            self.advance(1, send, altered)
        send.assert_not_called()

    def test_repeated_key_is_refused_and_repeat_send_is_blocked(self):
        self.advance(1)
        send = Mock(side_effect=AssertionError("attempted duplicate transport"))
        with self.assertRaisesRegex(ValueError, "one fresh position"):
            self.advance(1, send)
        send.assert_not_called()
        altered = self.requests[:1] + [dict(self.requests[1], key=self.requests[0]["key"])] + self.requests[2:]
        with self.assertRaisesRegex(ValueError, "reused"):
            self.advance(2, send, altered)
        send.assert_not_called()

    def test_unknown_response_reserves_once_and_blocks_next_key(self):
        first, second = [self.ledger / r["attempt_id"] for r in self.requests[:2]]
        send = Mock(return_value=None)
        with self.assertRaisesRegex(ValueError, "uncertain response"):
            self.advance(1, send)
        send.assert_called_once()
        reservation = (first / "reservation.json").read_bytes()
        ledger = (self.ledger / "ledger.jsonl").read_bytes()
        with self.assertRaisesRegex(ValueError, "unresolved reservation"):
            self.advance(2, send)
        send.assert_called_once()
        self.assertEqual((first / "reservation.json").read_bytes(), reservation)
        self.assertEqual((self.ledger / "ledger.jsonl").read_bytes(), ledger)
        self.assertFalse((first / "confirmation.json").exists())
        self.assertFalse(second.exists())

    def test_missing_receipt_blocks_next_key(self):
        self.advance(1)
        (self.ledger / self.requests[0]["attempt_id"] / "export/export-receipt.json").unlink()
        send = Mock(side_effect=AssertionError("attempted transport after lost receipt"))
        with self.assertRaisesRegex(ValueError, "missing export-receipt"):
            self.advance(2, send)
        send.assert_not_called()
        self.assertFalse((self.ledger / self.requests[1]["attempt_id"]).exists())

    def authority_files(self):
        docs = self.root / "docs"
        path = docs / "od7-local-177a/PROTOCOL.md"
        path.parent.mkdir(parents=True)
        path.write_text("test-only protocol\n", encoding="utf-8")
        session_path = self.root / "session.txt"
        session_path.write_text("fixture-" + "7"*24 + "\n", encoding="utf-8")
        store(self.root / "boundary.json", dict(session_hash=endpoint.sha(session_path), order=endpoint.ORDER,
              protocol=endpoint.sha(path), full=True, qualification=False, production_changes=False,
              next=endpoint.sha(full.DOCS/"od7-local-177b/NEXT.md"), maximum=8,
              forecast=endpoint.sha(full.DOCS/"od7-local-177b/tables/forecast.json"),
              prior_plan=endpoint.sha(full.CAL/"plan.json"), calibrations=endpoint.read(full.CAL/"through-4.json")["hashes"]))
        for name in ("od7-local-177b/NEXT.md","od7-local-177b/tables/forecast.json"):
            (docs/name).parent.mkdir(parents=True,exist_ok=True)
            (docs/name).write_bytes((full.DOCS/name).read_bytes())
        return docs, path, session_path

    def test_authority_rejects_changed_session_and_protocol(self):
        docs, protocol, session = self.authority_files()
        with patch.multiple(full, D=self.root, DOCS=docs):
            self.assertEqual(full.check_authority(), "c4-full-" + "7"*24)
            for path in (session, protocol):
                with self.subTest(path=path.name):
                    baseline = path.read_bytes()
                    path.write_bytes(baseline + b"x")
                    with self.assertRaisesRegex(ValueError, "unauthorized session or protocol"):
                        full.check_authority()
                    path.write_bytes(baseline)

    def test_forged_readiness_false_and_other_session(self):
        docs, _, _ = self.authority_files()
        kit = self.root / "kit"
        session = "c4-full-" + "7"*24
        fixtures = ["local-gate.json", "kit/pins.json", "kit/io/probe/stdout.json", "out/stdout.jsonl"]
        for name in fixtures:
            store(self.root / name, dict(fixture=name))
        store(kit / "session.json", dict(session=session, files="test-file-digest"))
        good = dict(passed=True, session=session, approval=endpoint.sha(self.root / "boundary.json"),
                    order=endpoint.ORDER, local_gate=endpoint.sha(self.root / fixtures[0]),
                    pins=endpoint.sha(self.root / fixtures[1]), probe=endpoint.sha(self.root / fixtures[2]),
                    files="test-file-digest", receipt=endpoint.sha(self.root / fixtures[3]),
                    folder="out", qualification=False, full=True)
        path = self.root / "ready.json"
        with patch.multiple(full, D=self.root, DOCS=docs):
            store(path, good)
            full.ready(kit)
            for change in (dict(passed=False), dict(session="c4-full-" + "8"*24)):
                with self.subTest(change=change):
                    store(path, good | change)
                    with self.assertRaisesRegex(ValueError, "stand readiness not confirmed"):
                        full.ready(kit)

    def reject_delivery(self, request, ticket, report, archive):
        root = self.root / "receiver"
        plan = dict(requests=[request])
        store(root / "plan.json", plan)
        session = dict(session="fixture", files="test-file-digests", lane="local")
        store(root / "session.json", session)
        holder = root / "journal" / request["attempt_id"]
        holder.mkdir(parents=True)
        (holder / "reservation.json").write_bytes(ticket)
        for action in ("issue", "fetch"):
            folder = root / "io" / f"1-{action}"
            output = folder / ("stdout.json" if action == "issue" else "evidence.zip")
            store(folder / "request.json", dict(**session, operation=action, index=0,
                  registration=endpoint.sha(root / "plan.json"),
                  payload=endpoint.digest(ticket if action == "issue" else b"")))
            (folder / "stderr.log").write_bytes(b"")
            output.write_bytes(endpoint.canonical(report) if action == "issue" else archive.read_bytes())
            store(folder / "receipt.json", dict(exit=0, stdout=endpoint.sha(output),
                  stderr=endpoint.sha(folder / "stderr.log"), request=endpoint.sha(folder / "request.json"),
                  receiver_free=64*endpoint.MIB))
        pack = Mock(side_effect=AssertionError("failed transport reached export"))
        with patch.object(transport, "exchange", side_effect=[report, root/"io/1-fetch/evidence.zip"]) as exchange:
            with self.assertRaisesRegex(ValueError, "unconfirmed or incomplete transport"):
                pack(transport.send(root, request, holder))
            self.assertEqual(exchange.call_count, 2)
        pack.assert_not_called()
        return root / "raw" / request["attempt_id"]

    def endpoint_run(self, request, child, fail_room=True):
        remote = self.root / "remote"
        remote.mkdir()
        ordinal = request["row"]["ordinal"] - 4
        control = dict(index=ordinal, registration="test-registration", files="test-file-digests", lane="local")
        doc = dict(requests=[request], registry_sha256="test-registry")
        ticket = endpoint.canonical(dict(ordinal=ordinal, attempt_id=request["attempt_id"],
                  key=request["key"], request_sha256=endpoint.digest(endpoint.canonical(request)),
                  registry_sha256=doc["registry_sha256"], previous_confirmation_sha256=None))
        with patch.object(endpoint, "check_plan", return_value=doc), patch.object(endpoint, "isolated", side_effect=child):
            final_room = ValueError("final room refused") if fail_room else dict(free=1000)
            with patch.object(endpoint, "room", side_effect=[dict(free=1000), final_room]):
                report = endpoint.position(self.root, remote, control, ticket)
        return report, remote / (request["attempt_id"] + ".zip"), ticket, remote

    def test_final_room_retains_actual_worker_status_and_archive_but_blocks_export(self):
        issued = self.requests[0]

        def child(base, remote, control, index, mode):
            store(remote / issued["attempt_id"] / "raw/evidence/partial.json", dict(preserved=True))
            return SimpleNamespace(returncode=0, stdout=b"retained stdout", stderr=b"")

        report, archive, ticket, remote = self.endpoint_run(issued, child)
        saved = remote / issued["attempt_id"] / "result.json"
        self.assertEqual(endpoint.read(saved)["exit"], 0)
        self.assertEqual(report["exit"], -2)
        self.assertEqual(report["result_sha256"], endpoint.sha(saved))
        self.assertEqual(report["space"], dict(error="final room refused"))
        self.assertEqual(report["sha256"], endpoint.sha(archive))
        with zipfile.ZipFile(archive) as transfer:
            self.assertEqual(transfer.read("result.json"), saved.read_bytes())
            self.assertEqual(transfer.read("stdout.log"), b"retained stdout")
        retained = self.reject_delivery(issued, ticket, report, archive)
        self.assertEqual(endpoint.read(retained / "evidence/partial.json"), dict(preserved=True))

    def test_generated_engine_final_sample_keeps_native_status_and_raw_for_rejection(self):
        import loopback

        mock_netns = SimpleNamespace(sample=Mock(return_value=dict(end_ns=0)))
        with patch.dict(sys.modules, {"matrix": matrix, "loopback": loopback}):
            engine = generated("test_cal_engine", compose.engine())
        engine.sys = SimpleNamespace(platform="linux")
        build = self.root / "build"
        binary = build / "release/deps/test"
        placing = build / "run.py"
        native = build / "export" / (self.requests[0]["attempt_id"]+".json")
        for path in (binary, binary.parent.parent / "hydracache-server", placing, native):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"# local fixture\n")
        engine.PLACING = placing
        real_path = Path

        def local_path(*args):
            if args == ("/proc/thread-self/ns/net",):
                return SimpleNamespace(stat=lambda: SimpleNamespace(st_ino=12))
            return real_path(*args)

        engine.Path = local_path
        engine.sample = Mock(side_effect=[[1, 2, 0, 0, engine.FULL_RESERVE, engine.FULL_RESERVE],
                                          ValueError("terminal sample refused")])
        auth = dict(campaign="guard", scope="full-comparison", order=endpoint.ORDER, lane="local",
                    full=True, qualification=False)
        issued = request(matrix.roster()[4], campaign="guard", inputs=dict(
            binaries={p.name: endpoint.sha(p) for p in (binary, binary.parent.parent / "hydracache-server")},
            placing=endpoint.sha(placing), authorization=endpoint.digest(endpoint.canonical(auth))))

        def child(base, remote, control, index, mode):
            holder = remote / issued["attempt_id"]
            work = holder / "work"
            # The generated worker reads the parent authorization document.
            store(remote / "authorization.json", auth)
            proc = SimpleNamespace(poll=lambda: 0, returncode=0, pid=111)
            engine.subprocess = SimpleNamespace(Popen=Mock(return_value=proc), STDOUT=-2)
            with patch.dict(sys.modules, {"netns": mock_netns}):
                with self.assertRaisesRegex(ValueError, "terminal sample refused"):
                    engine.execute(build, binary, build, work, holder / "raw", issued,
                                   network=dict(parent_inode=1, private_inode=12))
            engine.subprocess.Popen.assert_called_once()
            self.assertEqual(engine.sample.call_count, 2)
            return SimpleNamespace(returncode=1, stdout=b"", stderr=b"terminal sample refused")

        report, archive, ticket, remote = self.endpoint_run(issued, child, fail_room=False)
        with zipfile.ZipFile(archive) as transfer:
            self.assertIn("raw/result.code", transfer.namelist(),
                          transfer.read("exception.log").decode() if "exception.log" in transfer.namelist() else "")
            self.assertEqual(transfer.read("raw/result.code"), b"0\n")
            self.assertEqual(transfer.read("raw/evidence/final-sample-error.json"),
                             endpoint.canonical(dict(reason="terminal sample refused")))
        self.assertEqual(endpoint.read(remote / issued["attempt_id"] / "result.json")["exit"], 1)
        self.assertEqual(report["exit"], 1)
        retained = self.reject_delivery(issued, ticket, report, archive)
        self.assertEqual((retained / "result.code").read_bytes(), b"0\n")
        self.assertTrue((retained / "evidence/resources.json").is_file())

    def check_sequence(self, failures, expected):
        self.failures = failures
        self.ledger = self.root / str(len(list(self.root.iterdir())))
        for count, index in enumerate(expected, 1):
            self.journal = generated("new_journal", compose.journal())
            results = self.advance(count)
            self.assertEqual([x["ordinal"] for x in results], expected[:count])
            if count > 1:
                self.assertEqual(results[-1]["previous_confirmation_sha256"],
                                 endpoint.sha(self.ledger/results[-2]["attempt_id"]/"confirmation.json"))
            state = full.decision.decide(results)
            self.assertEqual(state["next_index"], expected[count] if count < len(expected) else None)
            for pair in state["pairs"]:
                for arm, value in pair["arms"].items():
                    self.assertEqual(value["bound_ns"], 1050)
                    self.assertEqual(value["passed"], (pair["payload_bytes"],pair["replicate"],arm) not in failures)
        self.assertEqual(set(state["blocked"]),{x[0] for x in failures})
        self.assertTrue(state["finished"])
        self.assertEqual(state["skipped"],[n for i,n in enumerate(endpoint.ORDER) if i not in expected])
        for name in state["skipped"]:
            self.assertFalse((self.ledger/name).exists())
        self.assertEqual(len((self.ledger/"ledger.jsonl").read_bytes().splitlines()), 2*len(expected))
        self.assertFalse(any((self.ledger/"refusals").iterdir()))
        fresh = generated("reopen",compose.journal())
        records = full.replay(fresh,self.ledger,self.requests,len(expected),self.validate)
        self.assertEqual(full.decision.decide(records),state)
        if state["skipped"]:
            send = Mock(side_effect=AssertionError("attempted blocked key"))
            with self.assertRaisesRegex(ValueError,"no eligible"):
                self.advance(len(expected)+1, send)
            send.assert_not_called()

    def test_integer_equality_and_reverse_pass(self):
        self.check_sequence(set(),list(range(8)))

    def test_one_ns_over_on_either_arm_each_size_each_pass(self):
        for arm in "AB":
            for size in (128,4096):
                for rep in (1,2):
                    with self.subTest(arm=arm,size=size,rep=rep):
                        expected = list(range(8)) if rep==2 else list(range(6)) if size==128 else [0,1,2,3,6,7]
                        self.check_sequence({(size,rep,arm)},expected)

    def test_both_first_pairs_fail(self):
        self.check_sequence({(128,1,"B"),(4096,1,"A")},[0,1,2,3])

    def test_recomputed_ranks_differ(self):
        self.advance(1)
        self.advance(2)
        self.failures = {(128,1,"A")}
        send = Mock()
        with self.assertRaisesRegex(ValueError, "metrics changed"):
            self.advance(3, send)
        send.assert_not_called()

    def test_fault_before_next_reservation_is_terminal(self):
        self.advance(1)
        send = Mock()
        with self.assertRaisesRegex(ValueError,"one fresh position"):
            self.advance(3,send)
        with self.assertRaisesRegex(ValueError,"refused series"):
            self.advance(2,send)
        send.assert_not_called()
