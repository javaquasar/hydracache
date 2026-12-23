"""Linux-only checks on short-lived, private test process groups."""
import subprocess
import sys
import unittest
from unittest.mock import patch

from writers import adopt_children, join_group, require_sealed, members_alive


class Writers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        adopt_children()

    def fixture(self, code):
        job = subprocess.Popen([sys.executable, "-B", "-c", code], stdout=subprocess.PIPE,
                               start_new_session=True, text=True)
        self.addCleanup(job.stdout.close)
        self.addCleanup(join_group,job,lambda:None,0.05,0.1,1.0)
        self.assertEqual(job.stdout.readline().strip(), "ready")
        return job

    def test_normal(self):
        p = self.fixture("print('ready',flush=True)")
        p.wait(timeout=3)
        info = join_group(p, lambda: self.fail())
        self.assertFalse(info["requested"])
        require_sealed(info)

    def test_natural_drain(self):
        p = self.fixture("import time;print('ready',flush=True);time.sleep(0.15)")
        info = join_group(p,lambda:None,2,0.1,1)
        require_sealed(info)
        self.assertEqual(info["sent"], [])
        self.assertTrue(info["requested"])

    def test_both_deadlines_expire(self):
        p = self.fixture("import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);print('ready',flush=True);time.sleep(15)")
        info = join_group(p,lambda:None,0.05,0.08,1.5)
        self.assertEqual(info["sent"], ["SIGTERM","SIGKILL"])
        self.assertEqual(info["exit_code"], -9)
        require_sealed(info)

    def test_parent_exit_does_not_count_as_group_exit(self):
        p = self.fixture("import os,time;child=os.fork();child and os._exit(0);print('ready',flush=True);time.sleep(15)")
        p.wait(timeout=3)
        self.assertTrue(members_alive(p))
        info = join_group(p,lambda:None,0.05,1,1)
        self.assertEqual(info["sent"], ["SIGTERM"])
        self.assertFalse(members_alive(p))
        require_sealed(info)

    def test_nonempty_and_missing_refuse_publication(self):
        for info in ({}, {"group_empty":False,"exit_code":0}, {"group_empty":True,"exit_code":None}):
            with self.assertRaises(RuntimeError):
                require_sealed(info)

    def test_missing_group_proof_after_final_timeout(self):
        p = self.fixture("print('ready',flush=True)")
        p.wait(timeout=3)
        with patch("writers.members_alive",return_value=True), patch("writers.os.killpg"):
            info = join_group(p,lambda:None,0,0,0)
        self.assertEqual(info["sent"], ["SIGTERM","SIGKILL"])
        with self.assertRaises(RuntimeError):
            require_sealed(info)
