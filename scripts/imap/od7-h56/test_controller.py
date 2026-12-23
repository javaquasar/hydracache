"""Independent negative inputs for the private fixture clock and roster."""
from pathlib import Path
import tempfile
import sys
import unittest
HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE))
import tcp_meta as tc
import compose


class Timing(unittest.TestCase):
    def packet(self, info, src=21111):
        return tc.metadata(f"1771886410.123456789 IP 127.0.0.1.{src} > 127.0.0.1.54321: Flags {info}\n".encode(),{21111})

    def test_syn_payload_ack(self):
        for text,expected in [
            ("[S], seq 4294967295, win 6127, options [mss 65495], length 0",(4294967295,-1,0,"S")),
            ("[S.], seq 5522, ack 0, win 512, length 0",(5522,0,0,"S.")),
            ("[P.], seq 234:671, ack 643, win 510, length 437",(234,643,437,"P.")),
            ("[.], ack 572, win 512, length 0",(-1,572,0,"."))]:
            self.assertEqual(self.packet(text),(1771886410123456789,21111,54321,*expected))

    def test_unrelated_or_incomplete_cannot_enter_evidence(self):
        self.assertIsNone(self.packet("[.], ack 90, win 10, length 0",21002))
        self.assertIsNone(self.packet("[.], win 10, length 0"))
        self.assertIsNone(self.packet("[P.], ack 21, win 10, length 8"))
        self.assertIsNone(self.packet("[.], ack 4294967296, win 10, length 0"))
        self.assertIsNone(tc.metadata(b"invalid",{21111}))

    def test_adjacent_clock_brackets(self):
        q=[(150,108,109),(250,206,207),(350,307,309)]
        self.assertEqual(tc.tcp_interval(189,q,[r[0] for r in q]),(145,148))
        for t in (149,350,410):
            with self.assertRaises(ValueError):
                tc.tcp_interval(t,q,[r[0] for r in q])

    def test_discontinuous_brackets_rejected(self):
        with self.assertRaises(ValueError):
            tc.tcp_interval(177,[(150,102,103),(250,99999,100000)],[150,250])

    def test_new_roster_not_a_release_route(self):
        with self.assertRaises(ValueError):
            compose.roster(b"{}")
        self.assertNotEqual(compose.PROTOCOL, compose.base.PROTOCOL_SHA)


if __name__=="__main__":
    unittest.main()
