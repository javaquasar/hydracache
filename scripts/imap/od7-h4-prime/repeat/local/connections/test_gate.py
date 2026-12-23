"""Controller must preserve a cap refusal but never continue on a changed session."""
from copy import deepcopy
from pathlib import Path
import unittest
from unittest.mock import patch

from driver import completed_proof


class Proof(unittest.TestCase):
    def setUp(self):
        lanes = [dict(slot=i%3, lane=i//3, socket_inode=1000+i, connection_generation=75001+i)
                 for i in range(6)]
        self.spec = dict(connections_per_slot=2, reference_sha256="plan")
        self.verdict = dict(attempted_blocks=1, passed=False)
        self.docs = {"connections.json":dict(**self.spec, lanes=lanes, passed=True),
                     "connections-final.json":dict(**self.spec, lanes=deepcopy(lanes), passed=True),
                     "block-000.json":dict(measurement=dict(phase=dict(first_failure_id=1200,
                      peak_active=1024, attempts=[dict(issue=dict(kind="in_flight_limit"))])))}
        for phase in ("warmup","measurement"):
            self.docs["connections-block-000-"+phase+".json"] = dict(**self.spec, passed=True,
                before=deepcopy(lanes), after=deepcopy(lanes))
            counts = [174,170,169,173,170,168] if phase == "warmup" else [2063,2041,2041,2062,2040,2041]
            self.docs["quickack-block-000-"+phase+".json"] = dict(lane_census_passed=True,
                lanes=[dict(x, expected_values=n, observed_values=n if phase=="warmup" else 200, passed=True)
                       for x,n in zip(lanes,counts)])

    def verify(self):
        with patch("driver.read", side_effect=lambda path:self.docs[path.name]):
            completed_proof(Path("evidence"),self.spec,self.verdict)

    def test_partial_values_follow_successes(self):
        self.verify()

    def test_refuse_socket_switch(self):
        self.docs["connections-final.json"]["lanes"][0]["socket_inode"] = 42
        with self.assertRaises(ValueError):
            self.verify()

    def test_refuse_bad_lane_total(self):
        self.docs["quickack-block-000-measurement.json"]["lanes"][3]["observed_values"] = 2
        with self.assertRaises(ValueError):
            self.verify()

    def test_refuse_unexplained_early_end(self):
        self.docs["block-000.json"]["measurement"]["phase"]["peak_active"] = 1023
        with self.assertRaises(ValueError):
            self.verify()
