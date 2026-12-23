"""Join the local harness and its own process group before treating any output as sealed."""
import ctypes
import os
import signal
import subprocess
import time


def adopt_children():
    # Allow this one-job Linux runner to reap the fixture's processes after an early parent exit.
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
        raise OSError(ctypes.get_errno(), "cannot adopt local fixture children")


def members_alive(proc):
    if proc.pid <= 1 or proc.pid == os.getpgrp():
        raise ValueError("not a private process group")
    if proc.poll() is None:
        return True
    while True:
        try:
            if os.waitpid(-proc.pid, os.WNOHANG)[0] == 0:
                break
        except ChildProcessError:
            break
    try:
        os.killpg(proc.pid, 0)
        return True
    except ProcessLookupError:
        return False


def join_group(proc, request_stop, grace=40, terminate=10, final=5):
    """Only call with the single, newly isolated Popen job. Fail closed even after SIGKILL."""
    record = dict(group_empty=False, requested=False, sent=[])
    if proc.pid <= 1 or proc.pid == os.getpgrp():
        raise ValueError("not a private process group")

    def wait_empty(seconds):
        deadline = time.monotonic() + seconds
        while members_alive(proc):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(0.02, remaining))
        return True

    if members_alive(proc):
        record["requested"] = True
        try:
            request_stop()
        except OSError as exc:
            record["stop_file_error"] = exc.errno
        if not wait_empty(grace):
            for sig, timeout in ((signal.SIGTERM, terminate), (signal.SIGKILL, final)):
                try:
                    os.killpg(proc.pid, sig)
                    record["sent"].append(sig.name)
                except ProcessLookupError:
                    pass
                if wait_empty(timeout):
                    break
    record.update(group_empty=not members_alive(proc), exit_code=proc.returncode)
    return record


def require_sealed(record):
    if record.get("group_empty") is not True or type(record.get("exit_code")) is not int:
        raise RuntimeError("unconfirmed writer shutdown, leave work unsealed")
