"""Negative controls for the offline reader."""
from hashlib import sha256
import unittest

from independent import decode, stats, verify_manifest


class ReaderControls(unittest.TestCase):
    def test_digest_detects_one_byte(self):
        original = b'123'
        name = 'evidence/block-001.json'
        digest = sha256(original).hexdigest()
        manifest = (f'{digest}  {name}\n').encode()
        verify_manifest(manifest, {name:digest}, 2)
        with self.assertRaisesRegex(ValueError, 'inventory or digest'):
            verify_manifest(manifest, {name:sha256(b'124').hexdigest()}, 2)

    def test_repeated_manifest_entry(self):
        name = 'evidence/block-001.json'
        d = sha256(b'x').hexdigest()
        line = f'{d}  {name}\n'.encode()
        with self.assertRaisesRegex(ValueError, 'manifest row'):
            verify_manifest(line + line, {name:d}, 2)

    def test_extraction_needs_correct_generation(self):
        capture = b'7\thc2_dispatch\t0\t75002\t1\t\n'
        with self.assertRaisesRegex(ValueError, 'wrong stream generation'):
            decode(capture, 0)
        calls, _, _ = decode(capture, 1)
        self.assertEqual(calls[(75002,1)][b'hc2_dispatch'], 7)

    def test_repeated_local_stage_is_error(self):
        capture = b'7\tbegin\tctx\n8\tbegin\tctx\n'
        with self.assertRaisesRegex(ValueError, 'repeated local ReadIndex'):
            decode(capture, 0)

    def test_ambiguous_network_event_is_preserved(self):
        raw = b'5\tsend_started\tctx\tMsgReadIndex\t1\t2\n7\tsend_started\tctx\tMsgReadIndex\t1\t2\n'
        _, _, events = decode(raw, 0)
        self.assertEqual(events[b'ctx'][(b'send_started', b'MsgReadIndex', b'1', b'2')], [5,7])

    def test_signed_step_inversions_are_preserved(self):
        self.assertEqual(stats([-3, 10, 5]), dict(n=3, sum_ns=12, negative=1, p50_ns=5, p99_ns=10))
        self.assertEqual(stats([]), dict(n=0, sum_ns=0, negative=0, p50_ns=None, p99_ns=None))


if __name__ == '__main__':
    unittest.main(verbosity=2)
