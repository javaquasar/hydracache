"""Independent reader fixtures with complete and interrupted R9 windows."""

import copy
import json
from pathlib import Path
import struct
import tempfile
import unittest

import read_grid as grid


def write(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")


def fnv64(raw):
    value = 0xcbf29ce484222325
    for byte in raw:
        value = ((value ^ byte) * 0x100000001b3) % 2**64
    return value


def pair(partition):
    scores = [fnv64(f"partition-{partition}".encode() + b"\xff" + node.encode()) for node in grid.NODES]
    primary, backup, _ = sorted(range(3), key=scores.__getitem__, reverse=True)
    return dict(primary=primary, backup=backup)


def seed_grid(root):
    for directory in ("listeners", "results", "commands", "private"):
        (root / directory).mkdir()
    reg_members = [dict(node_id=node, generation=1, address=grid.addr(grid.PORTS[slot]), tls_name="localhost",
                        leaf_sha256=[slot + 1] * 32) for slot, node in enumerate(grid.NODES)]
    registration = dict(id="local-test-189", not_before_unix_ms=10, expires_unix_ms=900010,
                        build_sha256=[0xaa] * 32, members=reg_members)
    write(root / "private" / "r9-registration.json", registration)
    (root / "build.txt").write_text(f"{'aa' * 32}  /tmp/hydracache-server\n", encoding="utf-8")
    sha = grid.digest(grid.canonical(registration))
    roster = dict(ports=grid.PORTS, identities=grid.NODES)
    owners = [pair(partition) for partition in range(271)]
    identities = []
    members = []
    for slot, member in enumerate(reg_members):
        identity = dict(pid=100 + slot, slot=slot, registration_sha256=sha)
        identities.append(identity)
        for folder in ("listeners", "results"):
            write(root / folder / f"ready-{slot}.json", identity)
        cluster, admin, hc2 = [grid.addr(grid.PORTS[offset + slot]) for offset in (0, 6, 9)]
        sockets = [dict(inode=slot * 10 + offset, local=local, remote="0.0.0.0:0", state="0A")
                   for offset, local in enumerate((cluster, admin, hc2), start=1)]
        sockets.append(dict(inode=slot * 10 + 4, local=hc2, remote="127.0.0.1:1233", state="01"))
        page = dict(sequence=1, ages_ms=[2] * 5,
                    primary=[part for part, row in enumerate(owners) if row["primary"] == slot],
                    backup=[part for part, row in enumerate(owners) if row["backup"] == slot])
        members.append(dict(slot=slot, pid=identity["pid"], generation=1, node_id=member["node_id"],
                            role="member", reachable=True, quickack_variant="E", tls_name="localhost",
                            cluster_addr=cluster, admin_addr=admin, hc2_addr=hc2, hc2_connections=1,
                            tls_leaf_sha256=bytes(member["leaf_sha256"]).hex(), s2_listener=identity,
                            owner_page=page, sockets=sockets))
    write(root / "grid.json", dict(schema_version=1, term=1, epoch=3, leader_slot=2, quorum_ok=True,
                                  roster=roster, owners=owners, members=members, map_sha256=grid.MAP_SHA,
                                  registration_id=registration["id"], build_sha256="aa" * 32,
                                  registration_sha256=sha, not_before_unix_ms=10, expires_unix_ms=900010))
    return identities


def seed_phase(root, identities, sequence, label, stopped=False):
    phase = sequence % 3
    start = 10_000_000_000 + sequence * 31_000_000_000
    command = dict(run=sequence + 1, stage=grid.STAGES[phase], loaded=label != "idle", start_ns=start)
    write(root / "commands" / f"{sequence}.json", command)
    write(root / f"index-{sequence}.json", dict(label=label, published_ns=start - 2_000_000))
    for slot, identity in enumerate(identities):
        rows = []
        count = 42 if stopped else grid.COUNTS[phase]
        for number in range(count):
            source, target = grid.EDGES[number % 6]
            if source != slot:
                continue
            planned = grid.FIRST + grid.STEP * number if phase == 2 else 0
            sent = planned + 2000 if phase == 2 else len(rows) * 1_000_000
            body = struct.pack(">8sQQBBBB36x", b"OD7RTTv1", command["run"], number,
                               source, target, command["loaded"], 0)
            reply = body[:27] + b"\x01" + body[28:]
            rows.append({"id": number, "from": source, "to": target, "planned_ns": planned,
                         "sent_ns": sent, "received_ns": sent + 5000 + number,
                         "request": list(body), "response": list(reply), "issue": None})
        series = dict(stage=command["stage"], run=command["run"], loaded=command["loaded"], samples=rows,
                      stopped="disabled" if stopped else None)
        finish = grid.WINDOW + 1000 if phase == 2 and not stopped else max(row["received_ns"] for row in rows) + 1000
        write(root / "results" / f"{sequence}-{slot}.json", dict(identity, sequence=sequence, start_ns=start,
                                                                bridge_before_ns=start - 1000000,
                                                                bridge_after_ns=start - 999900,
                                                                series=series, finish_ns=start + finish))


class GridReaderTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix=".test-grid189-", dir=Path(__file__).resolve().parent)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.identities = seed_grid(self.root)
        for sequence in range(3):
            seed_phase(self.root, self.identities, sequence, "idle")

    def test_complete_recomputes_absolute_times_and_registered_ranks(self):
        result = grid.read_grid(self.root)
        self.assertTrue(result["complete"])
        idle = result["windows"]["idle"]
        self.assertEqual((idle["rank"], idle["p99_ns"]), (9902, 14901))
        self.assertEqual(idle["direction_counts"], [1667] * 6)
        self.assertEqual(idle["by_direction_ns"], list(range(14900, 14906)))
        self.assertEqual(idle["first_ns"], 72_000_000_000 + grid.FIRST + 2000)
        self.assertEqual(idle["last_ns"], 72_000_000_000 + grid.FIRST + grid.STEP * 10001 + 17001)

    def test_standalone_commands_require_one_consistent_registered_digest(self):
        registration, _ = grid.grid_identity(self.root)
        paths = [self.root / f"commands/{i}.json" for i in range(3)]
        for path in paths:
            write(path, dict(grid.read(path), registration_sha256=registration))
        self.assertTrue(grid.read_grid(self.root)["complete"])
        write(paths[1], dict(grid.read(paths[1]), registration_sha256="bad"))
        with self.assertRaisesRegex(ValueError, "foreign R9 command"):
            grid.read_grid(self.root)
        old = grid.read(paths[0])
        del old["registration_sha256"]
        write(paths[0], old)
        with self.assertRaisesRegex(ValueError, "command schema"):
            grid.read_grid(self.root)

    def test_stopped_final_phase_keeps_completed_window_and_confirmed_ids(self):
        for sequence in range(3, 6):
            seed_phase(self.root, self.identities, sequence, "write-on", stopped=sequence == 5)
        with self.assertRaisesRegex(ValueError, "stopped phase"):
            grid.read_grid(self.root)
        result = grid.read_grid(self.root, partial=True)
        self.assertFalse(result["complete"])
        self.assertEqual(set(result["windows"]), {"idle"})
        self.assertEqual(result["interruption"]["confirmed_ids"], list(range(42)))
        (self.root / "results" / "5-2.json").unlink()
        self.assertNotIn(2, grid.read_grid(self.root, partial=True)["interruption"]["slot_stops"])
        seed_phase(self.root, self.identities, 6, "read-on")
        with self.assertRaisesRegex(ValueError, "after a stopped phase"):
            grid.read_grid(self.root, partial=True)

    def test_substitutions_in_grid_receipts_bodies_and_barriers_are_refused(self):
        changes = [
            ("grid.json", lambda obj: obj.update(leader_slot=1), "S2 authority"),
            ("grid.json", lambda obj: obj["owners"][0].update(primary=2), "pinned owner map"),
            ("grid.json", lambda obj: obj["members"][0].update(tls_leaf_sha256="22" * 32), "registration digest"),
            ("results/ready-0.json", lambda obj: obj.update(pid=104), "worker ready identity"),
            ("listeners/ready-1.json", lambda obj: obj.update(slot=2), "listener receipt identity"),
            ("index-1.json", lambda obj: obj.update(published_ns=10_000_000_001), "ahead of the barrier"),
            ("results/0-1.json", lambda obj: obj.update(bridge_after_ns=obj["start_ns"] + 2), "clock bridge"),
            ("results/0-1.json", lambda obj: obj["series"]["samples"][0].update(id=5), "probe ID"),
            ("results/2-2.json", lambda obj: obj["series"]["samples"][0]["response"].__setitem__(27, 0), "response"),
        ]
        for name, substitute, error in changes:
            with self.subTest(name=name, error=error):
                path = self.root / name
                original = grid.read(path)
                changed = copy.deepcopy(original)
                substitute(changed)
                write(path, changed)
                try:
                    with self.assertRaisesRegex(ValueError, error):
                        grid.read_grid(self.root)
                finally:
                    write(path, original)


if __name__ == "__main__":
    unittest.main()
