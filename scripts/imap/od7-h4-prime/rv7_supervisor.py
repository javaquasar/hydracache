"""V2 process owner for a separately admitted disposable synthetic V3 group.

This module has no command-line entry point. Its caller owns fixture setup and
the independent observation supplied to finish(). Keep the Supervisor alive
after a Q4 result so its members and process descriptors remain available for
operator review.
"""

from dataclasses import dataclass
from functools import wraps
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import re
import signal
import subprocess
from threading import Lock

from rv7_v2_export import manifest_digest, recheck, verify


Q4 = "q4_departure_unproved"
FORCED_END = "forced end of a disposable group"
SHA256 = re.compile(r"[0-9a-f]{64}")
TERMINATION_TIMEOUT = 5


@dataclass
class _Member:
    process: subprocess.Popen
    pidfd: io.FileIO | None = None


def _file_state(*roots):
    records = {}
    for root in roots:
        root = Path(root)
        for item in (root, *root.rglob("*")):
            meta = item.lstat()
            records[item] = (meta.st_dev, meta.st_ino, meta.st_mode, meta.st_nlink,
                             meta.st_size, meta.st_mtime_ns, meta.st_ctime_ns)
    return records


def _serialized(operation):
    @wraps(operation)
    def call(owner, *args, **kwargs):
        with owner._lock:
            return operation(owner, *args, **kwargs)
    return call


class Supervisor:
    def __init__(self, *, run_id, registration_sha256, disposable_synthetic, journal):
        self._run_id = run_id
        self._registration = registration_sha256
        self._disposable = disposable_synthetic
        self._journal_path = Path(journal).absolute()
        self._journal = None
        self._journal_hash = sha256()
        self._journal_bytes = 0
        self._members = []
        self._measurement = None
        self._state = "new"
        self._report = None
        self._termination = []
        self._lock = Lock()

    @property
    def member_pids(self):
        return tuple(member.process.pid for member in self._members)

    def _require_journal(self):
        open_stat = os.fstat(self._journal.fileno())
        path_stat = self._journal_path.stat(follow_symlinks=False)
        if not os.path.samestat(open_stat, path_stat):
            raise OSError("supervisor journal was replaced")
        self._journal.seek(0)
        previous = self._journal.read(self._journal_bytes + 1)
        if len(previous) != self._journal_bytes or sha256(previous).digest() != self._journal_hash.digest():
            raise OSError("supervisor journal contents changed")

    def _record(self, event, **fields):
        self._require_journal()
        record = {
            "event": event,
            "run_id": self._run_id,
            "registration_sha256": self._registration,
            "member_pids": self.member_pids,
            **fields,
        }
        line = (json.dumps(record, allow_nan=False) + "\n").encode("utf-8")
        if self._journal.write(line) != len(line):
            raise OSError("short supervisor journal write")
        self._journal_hash.update(line)
        self._journal_bytes += len(line)
        os.fsync(self._journal.fileno())

    def _close_journal(self):
        if self._journal is not None:
            journal, self._journal = self._journal, None
            journal.close()

    def _q4(self, reason):
        self._state = "finished"
        self._report = {
            "outcome": Q4, "reason": str(reason), "member_pids": self.member_pids,
            "termination": self._termination,
        }
        if self._journal is not None:
            try:
                try:
                    self._record("q4", reason=str(reason), termination=self._termination)
                finally:
                    self._close_journal()
            except OSError as error:
                self._report["journal_error"] = str(error)
        return False

    @_serialized
    def start_members(self, member_commands):
        """Start three member subprocesses in slot order and retain their pidfds."""
        if self._state == "finished":
            return False
        if self._state != "new":
            return self._q4("member start attempted twice")
        try:
            if type(self._run_id) is not str or not self._run_id.strip():
                raise ValueError("missing run ID")
            if type(self._registration) is not str or not SHA256.fullmatch(self._registration):
                raise ValueError("invalid registration SHA-256")
            self._journal = self._journal_path.open("x+b", buffering=0)
            if self._disposable is not True:
                return self._q4("group lacks disposable synthetic admission")
            if not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
                return self._q4("Linux pidfds are required")
            # Flush the directory entry before starting any children.
            parent_fd = os.open(self._journal_path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(parent_fd)
            finally:
                os.close(parent_fd)
            commands = tuple(member_commands)
            if len(commands) != 3:
                return self._q4("exactly three member commands are required")
            self._record("supervisor_started", disposable_synthetic=True)
            for slot, argv in enumerate(commands):
                member = _Member(self._spawn(argv))
                self._members.append(member)
                descriptor = os.pidfd_open(member.process.pid)
                try:
                    member.pidfd = io.FileIO(descriptor, "rb", closefd=True)
                except BaseException:
                    os.close(descriptor)
                    raise
                self._record("member_started", slot=slot, pid=member.process.pid)
            self._state = "members_started"
            return True
        except (OSError, ValueError, TypeError) as error:
            return self._q4(f"member start failed: {error}")
        except KeyboardInterrupt:
            return self._q4("member start was interrupted")

    @staticmethod
    def _spawn(argv):
        if isinstance(argv, (str, bytes)) or not argv:
            raise ValueError("a nonempty argument vector is required")
        return subprocess.Popen(argv, stdin=subprocess.DEVNULL, start_new_session=True)

    def _require_live_members(self):
        if len(self._members) != 3 or any(
            m.pidfd is None or m.pidfd.closed or m.process.poll() is not None for m in self._members
        ):
            raise ValueError("registered member set is incomplete or a member exited")

    @_serialized
    def run_measurement(self, argv, *, observe=None):
        """Wait for a separate measurer. Its exit status alone cannot authorize stop."""
        if self._state == "finished":
            return False
        if self._state != "members_started":
            return self._q4("measurement requires one complete member start")
        try:
            self._require_live_members()
            self._record("measurement_launch_authorized")
            self._measurement = self._spawn(argv)
            self._record("measurement_started", pid=self._measurement.pid)
            if observe is not None:
                # The child may only start issuance after this owner accepts its channel.
                observe(self._measurement)
            try:
                _, wait_status = os.waitpid(self._measurement.pid, 0)
            except ChildProcessError:
                return self._q4("measurement exit status unavailable")
            status = os.waitstatus_to_exitcode(wait_status)
            self._measurement.returncode = status
            self._record("measurement_exited", pid=self._measurement.pid, returncode=status)
            if status != 0:
                return self._q4(f"measurement exited with status {status}")
            self._state = "measurement_complete"
            return True
        except Exception as error:
            return self._q4(f"measurement supervision failed: {error}")
        except KeyboardInterrupt:
            return self._q4("measurement supervision was interrupted")

    def _verified_export(self, source, exported, witness, *, comparison=None):
        context = {} if comparison is None else {"comparison": comparison}
        receipt = verify(source, exported, run_id=self._run_id,
                         registration_sha256=self._registration, member_pids=self.member_pids,
                         witness=witness, **context)
        if (receipt["run_id"] != self._run_id or receipt["registration_sha256"] != self._registration
                or receipt["member_pids"] != self.member_pids
                or receipt["release_eligible"] is not False
                or type(receipt["files"]) is not int or receipt["files"] <= 0
                or len(receipt["manifest"]) != receipt["files"]
                or manifest_digest(receipt["manifest"]) != receipt["manifest_sha256"]
                or type(receipt["issued"]) is not int or receipt["issued"] <= 0
                or type(receipt["terminal"]) is not int or receipt["terminal"] != receipt["issued"]
                or type(receipt["active"]) is not int or receipt["active"] != 0
                or not SHA256.fullmatch(receipt["manifest_sha256"])):
            raise ValueError("incomplete or mismatched independent V2 receipt")
        if comparison is not None:
            from rv7_p3 import LOADS, count_for
            expected = sum(count_for(label, comparison) for label in LOADS)
            if (json.dumps(receipt.get("comparison"), sort_keys=True, allow_nan=False)
                    != json.dumps(comparison, sort_keys=True, allow_nan=False)
                    or receipt["issued"] != expected or receipt["files"] != 46):
                raise ValueError("unbound fixed comparison receipt")
        elif "comparison" in receipt:
            raise ValueError("unexpected fixed comparison receipt")
        return receipt

    def _end_members(self, between_signals=None, *, check_revocation=None):
        for slot, member in enumerate(self._members):
            if slot and between_signals is not None:
                between_signals()
                if any(m.pidfd.closed or m.process.poll() is not None for m in self._members[slot:]):
                    raise ValueError("remaining member lost during termination")
            self._require_journal()
            result = {
                "slot": slot, "pid": member.process.pid, "signal": "SIGKILL",
                "signal_sent": False, "returncode": None,
            }
            # A stop can arrive while the evidence trees or journal are being read.
            if check_revocation is not None:
                check_revocation()
            self._termination.append(result)
            signal.pidfd_send_signal(member.pidfd.fileno(), signal.SIGKILL)
            result["signal_sent"] = True
            result["returncode"] = member.process.wait(timeout=TERMINATION_TIMEOUT)
            self._record("member_termination", **result)
            if result["returncode"] != -signal.SIGKILL:
                raise ValueError(f"member {slot} exited without confirmed forced termination")

    @_serialized
    def finish(self, source, exported, witness, *, before_signal=None, guard=None,
               between_signals=None, check_revocation=None):
        """Attempt independent verification and V2 termination once for this group."""
        if self._state == "finished":
            return self._report
        if self._state != "measurement_complete":
            self._q4("no successful measurement exit")
            return self._report
        try:
            self._require_live_members()
            receipt = self._verified_export(source, exported, witness)
            if "comparison" in receipt and not all(
                map(callable, (before_signal, guard, between_signals, check_revocation))
            ):
                raise ValueError("missing fixed stop checks")
            self._require_live_members()
            self._record("termination_authorized", receipt=receipt)
            if before_signal is not None:
                before_signal()
            # Reopen both trees after every potentially slow callback and journal flush.
            sealed = _file_state(source, exported)
            recheck(source, exported, receipt["manifest"])
            if guard is not None:
                guard()
            self._require_live_members()
            if sealed != _file_state(source, exported):
                raise ValueError("evidence changed before termination")
            def revalidate():
                # Waiting for the preceding child's exit may have taken seconds.
                between_signals()
                if sealed != _file_state(source, exported):
                    raise ValueError("evidence changed during termination")

            self._end_members(revalidate if between_signals is not None else None,
                              check_revocation=check_revocation)
            for member in self._members:
                member.pidfd.close()
            self._record("forced_end", outcome=FORCED_END, termination=self._termination)
            self._close_journal()
        except Exception as error:
            self._q4(f"V2 failed: {type(error).__name__}: {error}")
        except KeyboardInterrupt:
            self._q4("V2 was interrupted")
        else:
            self._state = "finished"
            self._report = {
                "outcome": FORCED_END, "reason": None, "member_pids": self.member_pids,
                "termination": self._termination,
            }
        return self._report
