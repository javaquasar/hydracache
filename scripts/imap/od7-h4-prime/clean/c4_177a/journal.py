"""Exclusive local journal for the 12 §177 C4 positions."""

from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import stat
from uuid import uuid4

from c4_177.matrix import digest, json_bytes, roster

if os.name == "nt":
    import msvcrt
else:
    import fcntl


EXPORT_FILES = {"evidence.tar.gz", "export-receipt.json"}
ATTEMPT_ENTRIES = {"reservation.json", "response.json", "confirmation.json", "export"}
JOURNAL_ENTRIES = {"registry.json", "ledger.jsonl", "lock", "refusals"}


class JournalError(ValueError):
    """Local issuance was refused."""


def _require(condition, reason):
    if not condition:
        raise JournalError(reason)


def _json_object(value, description):
    _require(type(value) is dict, f"{description} must be a JSON object")
    try:
        encoded = json_bytes(value)
        # Reject Python objects that only serialize after an implicit conversion.
        _require(json.loads(encoded) == value, f"{description} is not JSON data")
    except (ValueError, TypeError, RecursionError) as error:
        raise JournalError(f"invalid {description}: {error}") from error
    return encoded


def _safe_info(path):
    info = path.lstat()
    reparse = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    _require(not (stat.S_ISLNK(info.st_mode) or reparse), f"link or reparse point: {path}")
    return info


def _directory(path):
    _require(stat.S_ISDIR(_safe_info(path).st_mode), f"expected directory: {path}")


def _regular(path):
    info = _safe_info(path)
    _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, f"foreign or non-regular file: {path}")
    return info


def _read(path):
    _regular(path)
    return path.read_bytes()


def _sync_directory(path):
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _flush(file):
    file.flush()
    os.fsync(file.fileno())


def _exclusive(path, raw):
    with path.open("xb") as file:
        file.write(raw)
        _flush(file)
    _sync_directory(path.parent)
    _require(_read(path) == raw, f"write verification failed: {path}")


def _root_directory(root):
    for folder in (*reversed(root.parents), root):
        try:
            _directory(folder)
        except FileNotFoundError:
            folder.mkdir(exist_ok=True)
            _directory(folder)
            _sync_directory(folder.parent)


@contextmanager
def _locked(root):
    path = root / "lock"
    try:
        _regular(path)
    except FileNotFoundError:
        pass
    with path.open("a+b") as lock:
        _require(os.path.samestat(_regular(path), os.fstat(lock.fileno())),
                 "journal lock was replaced")
        try:
            if os.name == "nt":
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise JournalError("journal is already locked by another advance") from error
        yield


def _refusal(root, stage, attempt_id, error):
    folder = root / "refusals"
    folder.mkdir(exist_ok=True)
    _directory(folder)
    record = dict(stage=stage, attempt_id=attempt_id, error_type=type(error).__name__, reason=str(error))
    _exclusive(folder / f"{uuid4().hex}.json", json_bytes(record))


def _requests(requests, through):
    rows = roster()
    _require(type(through) is int and 0 <= through <= len(rows), "invalid through position")
    _require(type(requests) is list and len(requests) == len(rows), "requires all 12 ordered requests")
    registry = []
    keys = set()
    for row, req in zip(rows, requests, strict=True):
        encoded = _json_object(req, "request")
        _require(req.get("attempt_id") == row.attempt_id, "unexpected, duplicate, or reordered attempt")
        key = req.get("key")
        _require(type(key) is str and key.strip() and key not in keys, "empty or reused key")
        _require(req.get("local_only") is True and req.get("stand_authorized") is False,
                 "issuance requires local-only authorization flags")
        keys.add(key)
        registry.append(dict(row=asdict(row), request=json.loads(encoded), request_sha256=digest(encoded)))
    return registry


def _export(folder):
    root = folder / "export"
    _require(root.exists() or root.is_symlink(), f"incomplete export: missing {root}")
    _directory(root)
    missing = EXPORT_FILES.difference(child.name for child in root.iterdir())
    _require(not missing, f"incomplete export: missing {', '.join(sorted(missing))}")
    for name in sorted(EXPORT_FILES):
        _require(_regular(root / name).st_size > 0, f"incomplete export: empty {name}")
    entries = []

    def visit(directory):
        for path in sorted(directory.iterdir()):
            relative = path.relative_to(root).as_posix()
            info = _safe_info(path)
            if stat.S_ISDIR(info.st_mode):
                entries.append(dict(path=relative, kind="directory"))
                visit(path)
            else:
                _regular(path)
                with path.open("rb") as file:
                    sha256 = hashlib.file_digest(file, "sha256").hexdigest()
                entries.append(dict(path=relative, kind="file", bytes=info.st_size, sha256=sha256))

    visit(root)
    return entries


def _record(path):
    raw = _read(path)
    value = json.loads(raw)
    _require(_json_object(value, path.name) == raw, f"non-canonical record: {path}")
    return value, raw


def _identity(response, reservation):
    _require(all(response.get(field) == reservation[field] for field in ("attempt_id", "key")),
             "response identity differs from reservation")
    _require(response.get("request_sha256", reservation["request_sha256"]) == reservation["request_sha256"],
             "response request digest differs from reservation")


def _entries(folder, expected):
    _directory(folder)
    actual = {child.name for child in folder.iterdir()}
    _require(actual == expected, f"unexpected or incomplete journal entries in {folder}: "
             f"missing {sorted(expected - actual)}, extra {sorted(actual - expected)}")


def _inspect(folder, reservation, confirmed):
    _directory(folder)
    manifest = _export(folder)
    expected = ATTEMPT_ENTRIES if confirmed else ATTEMPT_ENTRIES - {"confirmation.json"}
    _entries(folder, expected)
    raw_reservation = _read(folder / "reservation.json")
    _require(raw_reservation == json_bytes(reservation), f"reservation contents differ: {folder.name}")
    response, raw_response = _record(folder / "response.json")
    _identity(response, reservation)
    return response, dict(
        reservation_sha256=digest(raw_reservation),
        response_sha256=digest(raw_response),
        export_sha256=digest(json_bytes(manifest)),
    )


def _validated(request, folder, response, validate):
    metrics = validate(deepcopy(request), folder, deepcopy(response))
    encoded = _json_object(metrics, "validation metrics")
    _require(metrics.get("passed") is True, "export validation did not pass")
    return json.loads(encoded)


class _Ledger:
    def __init__(self, root, registry):
        self.root = root
        self.registry = registry
        self.registry_bytes = json_bytes(dict(schema=1, local_only=True, stand_authorized=False, positions=registry))
        self.registry_sha256 = digest(self.registry_bytes)
        self.path = root / "ledger.jsonl"
        self.raw = b""
        present = {child.name for child in root.iterdir()}
        if not present.intersection({"registry.json", "ledger.jsonl"}):
            _require(present <= {"lock", "refusals"}, "unanchored attempt artifacts")
            _exclusive(root / "registry.json", self.registry_bytes)
            _exclusive(self.path, b"")
        _require(_read(root / "registry.json") == self.registry_bytes, "registry or request changed")
        self.raw = _read(self.path)

    def reservation(self, position, previous):
        item = self.registry[position]
        request = item["request"]
        return dict(
            ordinal=position, attempt_id=request["attempt_id"], key=request["key"],
            request_sha256=item["request_sha256"], registry_sha256=self.registry_sha256,
            previous_confirmation_sha256=previous,
        )

    def check(self):
        _require(_read(self.root / "registry.json") == self.registry_bytes, "registry changed")
        _require(_read(self.path) == self.raw, "ledger changed during advance")

    def append(self, kind, value):
        self.check()
        raw = _event(kind, value)
        with self.path.open("ab") as file:
            file.write(raw)
            _flush(file)
        self.raw += raw
        _require(_read(self.path) == self.raw, "ledger append was incomplete")


def _event(kind, value):
    return json.dumps(dict(event=kind, record_sha256=digest(json_bytes(value))),
                      sort_keys=True, separators=(",", ":")).encode() + b"\n"


def _confirmation(reservation, fingerprints, metrics):
    return dict(**reservation, **fingerprints, metrics=metrics)


def _resume(ledger, through, validate):
    lines = ledger.raw.splitlines(keepends=True)
    count, pending = divmod(len(lines), 2)
    _require(count + pending <= len(ledger.registry), "ledger exceeds registered positions")
    folders = {item["row"]["attempt_id"] for item in ledger.registry[:count + pending]}
    _entries(ledger.root, JOURNAL_ENTRIES | folders)
    confirmations = []
    previous = None
    for position in range(count):
        reservation = ledger.reservation(position, previous)
        folder = ledger.root / reservation["attempt_id"]
        _require(lines[2 * position] == _event("reserved", reservation), f"reservation chain differs: {folder.name}")
        response, fingerprints = _inspect(folder, reservation, confirmed=True)
        recorded, raw = _record(folder / "confirmation.json")
        _require(lines[2 * position + 1] == _event("confirmed", recorded), f"confirmation chain differs: {folder.name}")
        _require(json_bytes(_confirmation(reservation, fingerprints, recorded.get("metrics"))) == raw,
                 f"confirmed evidence changed: {folder.name}")
        metrics = _validated(ledger.registry[position]["request"], folder, response, validate)
        _require(json_bytes(_confirmation(reservation, fingerprints, metrics)) == raw,
                 f"confirmed validation metrics changed: {folder.name}")
        _require(_inspect(folder, reservation, confirmed=True)[1] == fingerprints
                 and _read(folder / "confirmation.json") == raw, f"evidence changed during validation: {folder.name}")
        confirmations.append(recorded)
        previous = digest(raw)
    if pending:
        reservation = ledger.reservation(count, previous)
        folder = ledger.root / reservation["attempt_id"]
        _require(lines[-1] == _event("reserved", reservation), f"partial or damaged reservation: {folder.name}")
        _directory(folder)
        if {"response.json", "export"}.intersection(child.name for child in folder.iterdir()):
            try:
                _export(folder)
            except (JournalError, OSError) as error:
                raise JournalError(f"unresolved reservation with incomplete or invalid export: {error}") from error
        raise JournalError(f"unresolved reservation for {folder.name}; key remains reserved")
    _require(through >= count, "cannot move through position backwards")
    return confirmations, previous


def advance(root: Path, requests: list[dict], through: int, transmit, validate) -> list[dict]:
    """Verify the confirmed prefix, then issue up to the requested position count.

    Transmit receives a fresh attempt folder containing its durable reservation.
    Validate receives the same folder and must return a JSON object with passed=True.
    """
    root = Path(os.path.abspath(root))
    stage = "open"
    attempt_id = None
    safe_root = False
    try:
        _root_directory(root)
        safe_root = True
        stage = "lock"
        with _locked(root):
            stage = "register"
            refusals = root / "refusals"
            refusals.mkdir(exist_ok=True)
            _directory(refusals)
            ledger = _Ledger(root, _requests(requests, through))
            stage = "resume"
            confirmations, previous = _resume(ledger, through, validate)
            ledger.check()
            _entries(root, JOURNAL_ENTRIES | {item["attempt_id"] for item in confirmations})
            for position in range(len(confirmations), through):
                reservation = ledger.reservation(position, previous)
                attempt_id = reservation["attempt_id"]
                folder = root / attempt_id
                request = ledger.registry[position]["request"]
                stage = "reserve"
                folder.mkdir()
                _sync_directory(root)
                _exclusive(folder / "reservation.json", json_bytes(reservation))
                ledger.append("reserved", reservation)
                _require(_read(folder / "reservation.json") == json_bytes(reservation), "reservation changed before transport")
                stage = "transport"
                response = transmit(deepcopy(request), folder)
                _require(response is not None, "uncertain response; key remains reserved")
                stage = "response"
                _directory(folder)
                _exclusive(folder / "response.json", _json_object(response, "transport response"))
                stage = "export"
                response, fingerprints = _inspect(folder, reservation, confirmed=False)
                stage = "validate"
                metrics = _validated(request, folder, response, validate)
                _require(_inspect(folder, reservation, confirmed=False)[1] == fingerprints,
                         "evidence changed during validation")
                _entries(root, JOURNAL_ENTRIES | {item["attempt_id"] for item in confirmations} | {attempt_id})
                ledger.check()
                stage = "confirm"
                confirmation = _confirmation(reservation, fingerprints, metrics)
                raw = json_bytes(confirmation)
                _exclusive(folder / "confirmation.json", raw)
                ledger.append("confirmed", confirmation)
                confirmations.append(confirmation)
                previous = digest(raw)
            return confirmations
    except Exception as error:
        reason = f"{stage}: {error}"
        if safe_root:
            try:
                _directory(root)
                _refusal(root, stage, attempt_id, error)
            except (JournalError, OSError) as write_error:
                reason += f"; refusal could not be saved: {write_error}"
        raise JournalError(reason) from error
