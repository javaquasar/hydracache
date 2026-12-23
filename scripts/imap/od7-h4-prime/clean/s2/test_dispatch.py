"""Exercise partial dispatch and log retention without starting a server."""
from contextlib import ExitStack
from pathlib import Path
import signal
import tempfile
import unittest
from unittest.mock import patch

import dispatch
import experiment as ex
import runner


class Cancellation(unittest.TestCase):
    def setUp(self):
        stack=ExitStack()
        self.addCleanup(stack.close)
        self.root=Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.data=self.root/"data"
        self.data.mkdir()
        self.reg=dict(build={"build":"test"},cases=[
            dict(tag=t,mode="linux",variant="B",order="ABBABAAB") for t in ("started","later")])
        ex.save(self.data/"registration.json",self.reg)
        self.seal=ex.sha(self.data/"registration.json")
        self.sigs={s:signal.getsignal(s) for s in (signal.SIGTERM,signal.SIGINT)}

    def exercise(self,callback):
        with self.assertRaises((Exception,KeyboardInterrupt)):
            dispatch.dispatch(self.data,self.root,self.seal,self.reg,callback)
        result=ex.read(self.data/"complete.json")
        self.assertEqual(result["unissued"],["later"])
        self.assertEqual(result["first_failure"],"started")
        self.assertEqual(result["starts"],[])
        self.assertTrue((self.data/"issued/started.json").is_file())
        self.assertEqual({s:signal.getsignal(s) for s in self.sigs},self.sigs)
        self.assertNotIn("retention_failure",result)
        return result

    def test_ctrl_c_after_child_creation(self):
        # Exercise the actual Popen polling loop and finally with an in-memory child.
        child=unittest.mock.Mock(pid=1234,returncode=None)
        child.poll.return_value=None
        def wait(_):
            child.returncode=101
            return 101
        child.wait.side_effect=wait
        def tick(_):
            signal.raise_signal(signal.SIGINT)
        with patch.object(runner,"prepare",return_value=(None,None,["mock"],{})), \
             patch.object(runner.subprocess,"Popen",return_value=child), \
             patch.object(runner.time,"sleep",side_effect=tick):
            result=self.exercise(runner.execute)
        self.assertTrue(result["failed_archive_present"])
        child.wait.assert_called_once_with(40)
        raw,side=ex.unpack(self.data,"started")
        self.assertIn("SIGINT",side["receipt"]["issue"])
        self.assertIn("controller.log",raw)
        self.assertEqual(side["receipt"]["native_exit"],101)

    def test_termination_before_archive(self):
        def simulate(*_):
            signal.raise_signal(signal.SIGTERM)
        result=self.exercise(simulate)
        self.assertIn("SIGTERM",result["issue"])
        self.assertFalse(result["failed_archive_present"])

    def test_untranslated_interrupt(self):
        def simulate(*_):
            raise KeyboardInterrupt
        result=self.exercise(simulate)
        self.assertIn("KeyboardInterrupt",result["issue"])

    def test_archive_failure_after_attempt(self):
        def fake(work,*_):
            (work/"member-1.log").write_text("first failure")
            (work/"private/member-0.log").write_text("must not copy")
            raise RuntimeError("native refusal")
        with patch.object(runner,"start",side_effect=fake), \
             patch.object(runner.helper,"pack",side_effect=OSError("cannot create tar")):
            result=self.exercise(runner.execute)
        self.assertFalse(result["failed_archive_present"])
        dest=self.data/"retained/started"
        self.assertFalse((dest/"private").exists())
        self.assertEqual((dest/"member-1.log").read_text(),"first failure")
        self.assertEqual(ex.read(dest/"receipt.json")["issue"],"native refusal")
        self.assertFalse(ex.read(dest/"retained.json")["accepted"])

    def test_sigterm_while_checking_archive(self):
        def stop(*args):
            signal.raise_signal(signal.SIGTERM)
        with patch.object(ex,"inspect",side_effect=stop):
            result=self.exercise(lambda *_: None)
        self.assertIn("SIGTERM",result["issue"])

    def test_sigint_during_issue_receipt(self):
        save=ex.save
        def hooked(path,value):
            if path.parent.name=="issued":
                signal.raise_signal(signal.SIGINT)
            save(path,value)
        with patch.object(ex,"save",side_effect=hooked):
            row=self.exercise(lambda *_: self.fail("attempt ran after stop"))
        self.assertIn("SIGINT",row["issue"])
        self.assertEqual(ex.read(self.data/"issued/started.json")["tag"],"started")

    def test_sigterm_during_completion_receipt(self):
        save=ex.save
        def hooked(path,value):
            if path.name=="complete.json":
                signal.raise_signal(signal.SIGTERM)
            save(path,value)
        def fail(*_):
            raise OSError("no launch")
        with patch.object(ex,"save",side_effect=hooked):
            result=self.exercise(fail)
        self.assertIn("no launch",result["issue"])

    def test_ledger_forbids_restart(self):
        self.exercise(lambda *_: signal.raise_signal(signal.SIGINT))
        with self.assertRaises(FileExistsError):
            dispatch.dispatch(self.data,self.root,self.seal,self.reg,lambda *_: self.fail())


if __name__=="__main__":
    unittest.main(verbosity=2)
