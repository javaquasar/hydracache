"""FirstRead V3 side channel and export. Only the V2 supervisor owns children."""
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import socket
import stat
import struct

from rv7_v2_export import Observation, Phase, RESERVE, check_comparison, inventory, required_paths
from read_grid import need, read, unique, uint
from i5_common import LEVELS, LOADS, MIN_SAMPLES, PARTITIONS, same_fields

SNAPSHOTS = ("idle-before", "idle-after", "native-before", "native-after")
LADDER = tuple(f"saturation-{w}" for w in LEVELS)


@dataclass
class StreamPhase:
    label: str
    first: int
    last: int = 0
    issued: list = field(default_factory=list)
    terminal: dict = field(default_factory=dict)
    closed: int = 0
    drained: int = 0
    count: int = MIN_SAMPLES

    def event(self, row, at):
        kind = row["event"]
        need(row["phase"] == self.label and not self.drained, "wrong or drained phase")
        if kind == "preload_end":
            need(not self.last and uint(row["confirmed"], "preload count") == PARTITIONS,
                 "missing or repeated preload")
            self.last = at
            return
        need(self.last, "operation before preload completed")
        if kind == "issued":
            need(not self.closed and len(self.issued) < self.count
                 and uint(row["id"], "issued ID") == len(self.issued), "unexpected GET admission")
            self.issued.append(at)
        elif kind == "terminal":
            ident = uint(row["id"], "terminal ID")
            need(ident < len(self.issued) and ident not in self.terminal
                 and row["outcome"] == "ok", "missing, duplicate or failed GET")
            self.terminal[ident] = at
        elif kind == "closed":
            need(not self.closed and len(self.issued) == self.count, "invalid admission close")
            self.closed = at
        elif kind == "drained":
            need(self.closed and uint(row["active"], "active") == 0
                 and len(self.terminal) == len(self.issued), "incomplete drain")
            self.drained = at
        else:
            raise ValueError("unrecognized issue event")

    def reconcile(self, source, timer_cpu):
        # The live channel was captured before opening any phase.json.
        raw = read(source / f"i5-native/128-{self.label}/phase.json")["measurement"]
        clock = raw["clock"]
        base = clock["start_mono_ns"]
        width = clock["bridge_after_ns"] - clock["bridge_before_ns"]
        need(0 <= width <= 1_000_000, "invalid clock bridge")
        if self.label in LOADS[1:]:
            same_fields(raw["timer"]["thread"], {"affinity": [timer_cpu], "affinity_after": [timer_cpu]},
                        "R8 placement")
        for row, issued in zip(raw["ledger"]["attempts"], self.issued, strict=True):
            ident = row["id"]
            need(base + row["released_ns"] - width <= issued
                 <= base + row["primary"]["start_ns"] + width
                 and base + row["done_ns"] - width <= self.terminal[ident],
                 "out-of-band GET time mismatch")
        need(self.closed + width >= base + raw["dispatch"]["window_end_ns"]
             and self.drained + width >= base + raw["ledger"]["elapsed_ns"], "early close or drain")
        return Phase(self.label, self.first, self.last, tuple(range(len(self.issued))))


class FirstReadStream:
    """One authenticated connection, one ordered schedule, no replay from phase files."""

    schedules = tuple(LADDER[:n] + LOADS for n in range(2, len(LADDER) + 1))

    def __init__(self, run_id, registration, pids, grid, *, comparison=None):
        self.comparison = comparison
        self.run_id = run_id
        self.registration = registration
        self.pids = tuple(pids)
        self.members = tuple(m["node_id"] for m in grid["members"])
        need(grid["registration_id"] == run_id and grid["registration_sha256"] == registration
             and tuple(m["pid"] for m in grid["members"]) == self.pids
             and len(set(self.pids)) == 3, "different member set")
        self.last = 0
        self.status = []
        self.phases = []
        self.complete = False

    def event(self, row):
        at = uint(row["at_ns"], "event time")
        kind = row["event"]
        need(at > 0 and at >= self.last and not self.complete, "late or reversed event")
        if not self.last:
            same_fields(row, dict(event="identity", run_id=self.run_id,
                                  registration_sha256=self.registration,
                                  member_pids=list(self.pids)), "FirstRead identity")
        elif kind == "status":
            index, slot = divmod(len(self.status), 3)
            need(index < 4 and (index != 3 or self.finished_reads()), "premature status")
            same_fields(row, dict(label=SNAPSHOTS[index], slot=slot, member=self.members[slot],
                                  pid=self.pids[slot]), "unbound status")
            same_fields(row["row"], dict(at_ns=at, quorum=True), "status barrier")
            self.status.append(row["row"])
        elif kind == "complete":
            need(len(self.status) == 12 and self.finished_reads(), "incomplete FirstRead")
            self.complete = True
        else:
            need(len(self.status) == 9, "issue outside native window")
            if kind == "preload_start":
                need(not self.phases or self.phases[-1].drained, "overlapping phases")
                labels = tuple(p.label for p in self.phases) + (row["phase"],)
                need(any(s[:len(labels)] == labels for s in self.schedules),
                     "unexpected ladder or cell order")
                from rv7_p3 import count_for
                self.phases.append(StreamPhase(row["phase"], at, count=count_for(row["phase"], self.comparison)))
            else:
                need(self.phases, "missing preload")
                self.phases[-1].event(row, at)
        self.last = at

    def finished_reads(self):
        return bool(self.phases and self.phases[-1].label == LOADS[-1] and self.phases[-1].drained)

    def observation(self, source, timer_cpu, reserve, foreign, manifest):
        need(self.complete, "no complete event")
        for index, name in enumerate(SNAPSHOTS):
            same_fields(read(source / f"{name}.json"),
                        {"status": self.status[3 * index:3 * index + 3]}, "status differs from stream")
        phases = tuple(p.reconcile(source, timer_cpu) for p in self.phases)
        final = self.phases[-1]
        return Observation(self.run_id, self.registration, self.pids, phases,
                           final.closed, final.drained, len(final.issued) - len(final.terminal),
                           foreign, reserve, manifest)


def receive(channel, pid, stream, raw, barrier, check):
    """The owner keeps the raw prefix even if the worker vanishes mid-record."""
    peer, uid, _ = struct.unpack("3i", channel.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    need(peer == pid and uid == os.getuid(), "wrong measurement peer")
    pending = b""
    channel.settimeout(1)
    while True:
        check()
        try:
            block = channel.recv(65536)
        except socket.timeout:
            continue
        if not block:
            check()  # A deadline or revocation may have arrived during recv().
            need(not pending and stream.complete, "truncated measurement stream")
            raw.flush()
            os.fsync(raw.fileno())
            return
        need(raw.write(block) == len(block), "short side channel write")
        lines = (pending + block).split(b"\n")
        pending = lines.pop()
        need(len(pending) <= 65536, "oversize measurement event")
        for line in lines:
            need(len(line) <= 65536, "oversize measurement event")
            event = json.loads(line, object_pairs_hook=unique)
            stream.event(event)
            if event["event"] in ("identity", "preload_end", "drained", "complete") or (
                    event["event"] == "status" and event["label"] == "native-before"
                    and event["slot"] == 2):
                barrier(event)
                channel.sendall(b"OK\n")


def write_new(path, value):
    with path.open("x", encoding="utf-8", newline="\n") as out:
        json.dump(value, out, allow_nan=False, separators=(",", ":"))
        out.write("\n")
        out.flush()
        os.fsync(out.fileno())


def public_files(root, labels, *, comparison=None):
    """Exclude the entire private tree. Reject any unclassified public output."""
    names = required_paths(labels, comparison=comparison)
    found = set()
    directories = set()
    for path in root.iterdir():
        if path.name == "private":
            continue
        need(not path.is_symlink(), "linked raw entry")
        if path.is_dir():
            need(path.name in {"commands", "results", "listeners", "i5-native"}, "extra directory")
            directories.add(path.name)
            for item in path.rglob("*"):
                need(not item.is_symlink(), "linked public input")
                relative = item.relative_to(root).as_posix()
                if item.is_dir():
                    directories.add(relative)
                else:
                    found.add(relative)
        else:
            found.add(path.name)
    need(names == found, "incomplete or unexpected raw output")
    if comparison is not None:
        expected = {p.as_posix() for name in names for p in Path(name).parents if p != Path(".")}
        need(directories == expected, "unexpected comparison directories")
    return sorted(names)


def original_inventory(root, labels, *, comparison=None):
    rows = []
    for name in public_files(root, labels, comparison=comparison):
        path = root / name
        meta = path.lstat()
        need(stat.S_ISREG(meta.st_mode) and meta.st_nlink == 1, "invalid input file")
        with path.open("rb") as src:
            need(os.path.samestat(meta, os.fstat(src.fileno())), "changed original")
            rows.append((name, meta.st_size, hashlib.file_digest(src, "sha256").hexdigest()))
    if comparison is not None:
        check_comparison(root, read(root / "grid.json"), comparison)
    return tuple(rows)


def copy_public(source, dest, names, guard):
    dest.mkdir(mode=0o700)
    for name in names:
        guard()
        original = source / name
        info = original.lstat()
        need(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "shared or nonregular raw file")
        target = dest / name
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with original.open("rb") as src, target.open("xb") as out:
            need(os.path.samestat(info, os.fstat(src.fileno())), "swapped public input")
            while block := src.read(1024 * 1024):
                need(os.statvfs(dest).f_bavail * os.statvfs(dest).f_frsize >= RESERVE + len(block),
                     "insufficient copy reserve")
                need(out.write(block) == len(block), "short evidence write")
            out.flush()
            os.fsync(out.fileno())
    # Directory entries must survive a successful return, including nested phases.
    for folder in [*reversed(sorted(p for p in dest.rglob("*") if p.is_dir())), dest, dest.parent]:
        fd = os.open(folder, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def publish(root, owner_dir, export, stream, guard, *, comparison=None):
    need(stream.complete, "cannot export an incomplete stream")
    labels = [phase.label for phase in stream.phases]
    manifest = original_inventory(root, labels, comparison=comparison)
    names = [name for name, _, _ in manifest]
    write_new(owner_dir / "public-manifest.json", manifest)
    source = owner_dir / "public"
    copy_public(root, source, names, guard)
    need(inventory(source) == manifest, "incomplete public inventory")
    copy_public(source, export, names, guard)
    need(original_inventory(root, labels, comparison=comparison) == manifest, "source changed during copy")
    guard()
    return source, manifest
