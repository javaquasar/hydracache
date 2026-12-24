"""Single-owner P3 diagnostic series. No CLI, remote admission or process cleanup.

The caller supplies an independent registration and retains its simulator
on Q4. Fresh empty roots and a local Linux filesystem are
required. Neither journal is an external witness against rollback of both.
"""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat

import rv7_p3 as fixed
import rv7_v3 as v3
from read_grid import need, read
from rv7_p3_receipt import verify_position
from rv7_p3_space import check_journal_room, require_space
from rv7_supervisor import FORCED_END


def _bytes(data):
    return (fixed._canonical(data) + "\n").encode()


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _identity(path):
    need(path.is_absolute() and path.resolve(strict=True) == path and path.is_dir(),
         "need a canonical directory")
    info = path.stat()
    return [str(path), info.st_dev, info.st_ino]


def _builds(daemon, test):
    for path in (daemon, test):
        need(path.is_absolute() and path.resolve(strict=True) == path and
             path.is_file() and path.stat().st_size, "invalid binary path")
    need(not daemon.samefile(test), "one binary for both roles")
    return {key: v3.digest(path) for key, path in zip(fixed.BINARIES, (daemon, test))}


def registration(series_id, work, export, daemon, test, *, simulated):
    """Pin these bytes outside both roots BEFORE opening the series."""
    need(type(simulated) is bool and re.fullmatch("[a-f0-9]{32}", series_id), "series identity")
    need(not work.is_relative_to(export) and not export.is_relative_to(work)
         and not work.samefile(export), "overlapping series roots")
    return dict(schema_version=1, scope="disposable-p3-series", release_eligible=False,
                simulated=simulated, series_id=series_id, work=_identity(work),
                export=_identity(export), daemon=str(daemon), test=str(test),
                builds=_builds(daemon, test), order=list(fixed.ORDER), plans=dict(fixed.PLANS),
                source=fixed.SOURCE, seed=fixed.SEED, counts=dict(fixed.COUNTS),
                denominator_ns=fixed.DEN, samples=fixed.MIN_SAMPLES, payload_bytes=128)


def _sync(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _new(path, data):
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    _sync(path.parent)


def _file(path):
    info = path.lstat()
    need(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "invalid ledger file")
    return path.read_bytes()


def _check_markers(directory):
    for stop in (directory / "run/stop", directory / "run/private/s2/stop"):
        need(not stop.exists() and not stop.is_symlink(), "V2 stop marker")


def _seal(directory, destination):
    """Bind the owner journals and every public byte, excluding run/private."""
    digest = hashlib.sha256()
    _check_markers(directory)

    def visit(path, key, device):
        info = path.lstat()
        need(info.st_dev == device, "redirected position")
        if stat.S_ISDIR(info.st_mode):
            digest.update(_bytes([key, "directory"]))
            for child in sorted(path.iterdir()):
                if child != directory / "run/private":
                    visit(child, key + "/" + child.name, device)
        else:
            need(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "linked position data")
            digest.update(_bytes([key, info.st_size, v3.digest(path)]))

    for root, name in ((directory, "work"), (destination, "export")):
        need(root.is_dir(), "missing position evidence")
        visit(root, name, root.parent.stat().st_dev)
    return digest.hexdigest()


def _summary(rows):
    report = fixed.compare_prefix([(profile, result["cells"]) for profile, result in rows])
    count = len(rows)
    report["aa_checks"] = min(count, 16) // 2 * len(fixed.LOADS)
    if count == len(fixed.ORDER):
        ratios = report["p3_over_sequential"]
        report["c1_within_guard"] = all(20 * p <= 21 * s for p, s in
                                       (pair["inflight_1"] for pair in ratios))
        report["paced"] = {}
        for label in fixed.COUNTS:
            starts = [rows[i][1]["early_starts"][label] for i in (17, 18)]
            pairs = [pair[label] for pair in ratios]
            direction = "inconclusive"
            if all(starts):
                if all(p < s for p, s in pairs):
                    direction = "lower"
                elif all(p > s for p, s in pairs):
                    direction = "higher"
            report["paced"][label] = dict(early_starts=starts, direction=direction)
    return report


class Series:
    """One explicit dispatch per call. No automatic retries or skipped cells."""

    def __init__(self, record, expected_sha256):
        need(_sha(_bytes(record)) == expected_sha256, "series registration digest")
        self._record = _bytes(record)
        self.work, self.export = (Path(record[key][0]) for key in ("work", "export"))
        self.daemon, self.test = (Path(record[key]) for key in ("daemon", "test"))

    @contextmanager
    def _locked(self):
        import fcntl
        handles = []
        try:
            for path in (self.work, self.export):
                fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
                handles.append(fd)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.record = json.loads(self._record)
            actual = registration(self.record["series_id"], self.work, self.export,
                                  self.daemon, self.test, simulated=self.record["simulated"])
            need(_bytes(actual) == self._record, "changed series inputs or binary")
            self.previous = _sha(self._record)
            self.index = 0
            yield
        finally:
            for fd in handles:
                os.close(fd)

    def _paths(self, position):
        return self.work / f"p{position:02}", self.export / f"p{position:02}"

    def _append(self, kind, position, **fields):
        check_journal_room(self.work, self.export)
        raw = _bytes(dict(kind=kind, position=position, previous=self.previous, **fields))
        digest = _sha(raw)
        _new(self.work / f"{self.index:02}.json", raw)
        _new(self.export / f"{self.index:02}.sha256", (digest + "\n").encode())
        self.index += 1
        self.previous = digest

    def create(self):
        with self._locked():
            need(not any(self.work.iterdir()) and not any(self.export.iterdir()), "nonempty roots")
            capacity = require_space(self.work, self.export, len(fixed.ORDER))
            self._append("registered", 0, registration=self.record, capacity=capacity)
            return capacity

    def _check_profile(self, profile):
        need(_bytes(profile) == _bytes(fixed.registration(profile, self.position)), "wrong position")
        need(all(profile[key] == value for key, value in self.record["builds"].items()),
             "unregistered build")
        for prior, _ in self.rows:
            need(profile["run_id"] != prior["run_id"] and
                 profile["registration_sha256"] != prior["registration_sha256"], "reused identity")

    def _replay(self):
        self.previous = _sha(self._record)
        self.index = 0
        self.rows = []
        self.position = 0
        self.phase = None
        self.profile = None
        self.reason = None
        while True:
            path = self.work / f"{self.index:02}.json"
            if not path.exists():
                break
            raw = _file(path)
            row = read(path)
            digest = _sha(raw)
            need(_bytes(row) == raw and row["previous"] == self.previous and
                 _file(self.export / f"{self.index:02}.sha256") == (digest + "\n").encode(),
                 "ledger or mirror changed")
            kind = row["kind"]
            need(type(row["position"]) is int and row["position"] == self.position and
                 self.position <= len(fixed.ORDER), "ledger position")
            if self.phase is None:
                need(kind == "registered" and _bytes(row["registration"]) == self._record,
                     "wrong series")
                self.position = 1
            elif self.phase in ("registered", "accepted"):
                need(kind == "reserved", "reservation missing")
            elif kind == "stopped" and self.phase in ("reserved", "bound", "returned"):
                self.reason = row["reason"]
            elif self.phase == "reserved":
                need(kind == "bound", "profile missing")
                self.profile = row["profile"]
                self._check_profile(self.profile)
            elif self.phase == "bound":
                need(kind == "returned", "missing V2 return")
                self.seal = row["seal"]
            elif self.phase == "returned":
                need(kind == "accepted", "acceptance missing")
                need(_seal(*self._paths(self.position)) == self.seal, "changed position evidence")
                self.rows.append((self.profile, row["result"]))
                self.position += 1
            else:
                raise ValueError("record after stop")
            self.phase = kind
            self.previous = digest
            self.index += 1
        need(self.index, "unregistered roots")
        for root, suffix in ((self.work, "json"), (self.export, "sha256")):
            expected = {f"{i:02}.{suffix}" for i in range(self.index)}
            expected.update(f"p{i:02}" for i in range(1, self.position))
            names = {path.name for path in root.iterdir()}
            if self.phase not in ("registered", "accepted"):
                names.discard(f"p{self.position:02}")
            need(names == expected, "gap, missing seal or stray position")
        if self.phase == "returned":
            need(self.seal == _seal(*self._paths(self.position)), "changed V2 return")
        return _summary(self.rows)

    def _confirm(self):
        previous = self.previous
        need(_identity(self.work) == self.record["work"] and
             _identity(self.export) == self.record["export"], "series root changed")
        self._replay()
        need(previous == self.previous, "series changed during dispatch")

    def status(self):
        with self._locked():
            report = self._replay()
            ready = self.phase in ("registered", "accepted") and self.position <= len(fixed.ORDER)
            return dict(report, phase=self.phase, reason=self.reason,
                        next_position=self.position if ready else None,
                        recoverable=self.phase == "returned", simulated=self.record["simulated"])

    def _accept(self):
        paths = self._paths(self.position)
        result = verify_position(*paths, self.profile)
        need(result["simulated"] is self.record["simulated"], "wrong observation domain")
        self._confirm()
        need(_builds(self.daemon, self.test) == self.record["builds"], "changed binary")
        self.rows.append((self.profile, result))
        report = _summary(self.rows)
        self._append("accepted", self.position, result=result)
        return report

    def _stop(self, error):
        self._confirm()
        self._append("stopped", self.position, reason=str(error)[:512] or type(error).__name__)

    def recover(self):
        """Only finish verification of a recorded successful V2 return. Never relaunch."""
        with self._locked():
            self._replay()
            need(self.phase == "returned", "no completed V2 return to recover")
            try:
                return self._accept()
            except Exception as error:
                self._stop(error)
                raise

    def run(self, position, simulator):
        """One local simulation. The adapter supplies a fresh profile and retained V2 files."""
        with self._locked():
            need(self.record["simulated"] is True, "live dispatch not admitted")
            self._replay()
            need(self.phase in ("registered", "accepted") and type(position) is int
                 and position == self.position <= len(fixed.ORDER), "position not issuable")
            remaining = len(fixed.ORDER) + 1 - position
            space = require_space(self.work, self.export, remaining)
            directory, destination = self._paths(position)
            self._append("reserved", position, capacity=space)
            try:
                profile = simulator.prepare(directory, position)
                self._confirm()
                self.profile = json.loads(_bytes(profile))
                self._check_profile(self.profile)
                need(_builds(self.daemon, self.test) == self.record["builds"], "changed binary")
                need(directory.is_dir() and directory.resolve() == directory and
                     directory.stat().st_dev == self.work.stat().st_dev and
                     not destination.exists() and not destination.is_symlink(), "position path changed")
                _check_markers(directory)
                current = require_space(self.work, self.export, remaining)
                self._append("bound", position, profile=self.profile, capacity=current)
                outcome = simulator.execute(directory, destination, profile)
                self._confirm()
                need(outcome["outcome"] == FORCED_END, "V2 refused, retain owner and evidence")
                self._append("returned", position, seal=_seal(directory, destination))
                return self._accept()
            except Exception as error:
                self._stop(error)
                raise
