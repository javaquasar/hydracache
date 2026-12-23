"""File-only adapter between the clean E SDK fixture and CommandGate."""
from hashlib import sha256
import json
from pathlib import Path
import time

from sdk214 import _integer, _unique, observe_sdk, require, verify_terminal, Unobserved


def _pinned(path, pin):
    require(not path.is_symlink() and path.is_file()
            and not getattr(path.parent, "is_junction", lambda: False)()
            and not path.parent.is_symlink(), "sdk_source_not_regular")
    with path.open("rb") as stream:
        raw = stream.read(1024 * 1024 + 1)
    require(len(raw) <= 1024 * 1024 and sha256(raw).hexdigest() == pin, "sdk_source_pin_changed")
    return raw


def _json(raw):
    return json.loads(raw, object_pairs_hook=_unique)


def _stop(reason):
    return dict(status="stopped", reasons=[reason], connections=[], build_profile="clean_e",
                release_eligible=False, measurement_allowed=False, publishable=False)


class SDKFileCallback:
    """Pass the object as CommandGate(connect_receipt=...). It never starts a process."""

    def __init__(self, directory, *, pins, machine_id_sha256, boot_id_sha256, clock=time.monotonic_ns):
        self.directory = Path(directory)
        self.pins = dict(pins)
        self.machine = machine_id_sha256
        self.boot = boot_id_sha256
        self.clock = clock

    def _checked(self, state, root):
        supplied = state["registration"]
        require(type(supplied) is dict and state["mode"] == "P", "sdk_registration_missing")
        registration = json.dumps(supplied, separators=(",", ":"), ensure_ascii=False,
                                  allow_nan=False).encode()
        reg_pin = sha256(registration).hexdigest()
        require(registration == _pinned(Path(root)/"registration.json", reg_pin),
                "sdk_registration_changed")
        grid = _json(_pinned(self.directory/"connect-grid.json", self.pins["grid_sha256"]))
        raw = _pinned(self.directory/"connect-194.jsonl", self.pins["connections_sha256"])
        observation = observe_sdk(
            grid, raw, build_profile="clean_e", before_mono_ns=self.clock(),
            expected_registration_sha256=reg_pin,
            expected_build_sha256=self.pins["server_sha256"],
            expected_connections_sha256=self.pins["connections_sha256"],
            expected_sdk_sha256=self.pins["e_sha256"],
            expected_boot_id_sha256=self.boot, expected_machine_id_sha256=self.machine,
            expected_members=state["roster"]["members"],
        )
        return grid, observation

    def __call__(self, state, root):
        try:
            require(not (self.directory/"connect-terminal.json").exists()
                    and not (self.directory/"connect-closed.json").exists(), "sdk_already_released")
            _, observation = self._checked(state, root)
            return observation
        except Unobserved as exc:
            return _stop(str(exc))
        except (ValueError, KeyError, TypeError, IndexError, OSError):
            return _stop("sdk_opening_files_unavailable")

    def closed(self, state, root, *, terminal_sha256, closed_sha256, helper_exit):
        """Check both receipts while the collection scope still owns the S2 group."""
        try:
            require(type(helper_exit) is int and helper_exit == 0, "sdk_helper_failed")
            grid, observed = self._checked(state, root)
            terminal = _json(_pinned(self.directory/"connect-terminal.json", terminal_sha256))
            closed = _json(_pinned(self.directory/"connect-closed.json", closed_sha256))
            reasons = verify_terminal(grid, terminal, observed)
            if reasons:
                return _stop(reasons[0])
            require(closed["registration_sha256"] == observed["registration_sha256"]
                    and closed["release_eligible"] is False
                    and type(closed["issued_gets"]) is int and closed["issued_gets"] == 0
                    and closed["slots"] == [0, 1, 2]
                    and all(type(slot) is int for slot in closed["slots"])
                    and closed["client_inodes"] == sorted(row["client_inode"] for row in observed["connections"])
                    and all(_integer(inode) for inode in closed["client_inodes"]),
                    "sdk_close_identity_changed")
            ended = closed["snapshot_mono_ns"]
            require(_integer(ended) and terminal["snapshot_mono_ns"] <= ended <= self.clock(),
                    "sdk_close_clock_invalid")
            return dict(observed, status="closed", terminal_sha256=terminal_sha256,
                        closed_sha256=closed_sha256, closed_mono_ns=ended, helper_exit=0)
        except Unobserved as exc:
            return _stop(str(exc))
        except (ValueError, KeyError, TypeError, IndexError, OSError):
            return _stop("sdk_terminal_files_unavailable")
