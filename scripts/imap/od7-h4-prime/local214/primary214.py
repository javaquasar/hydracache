"""Write-once diagnostic records, independent of generators and workload launchers."""
from pathlib import Path
import json
from functools import wraps
import re

from group214 import (MODES, RESERVE, canonical, ctl, digest, exact, file_hash, need,
                      read_pin, uint, verify_group)
import read_grid as grid
from observations213 import _command_scope

LOCKED = dict(measurement_allowed=False, publishable=False, release_eligible=False)
ERRORS = (ValueError, KeyError, TypeError, IndexError, AttributeError, OSError, OverflowError)
KINDS = ("journal", "get_phase", "r9", "terminal", "refusal")


def guarded(method):
    """The first invalid input latches a failure, even if a caller catches it."""
    @wraps(method)
    def record(self, *args, **kwargs):
        need(not self.closed and not self.stopped, "no_advance_after_stop")
        try:
            need(self.group["scope"] != "local_connection_only", "connection_only_scope")
            return method(self, *args, **kwargs)
        except ERRORS as error:
            reason = str(error)
            if not re.fullmatch("[a-z_0-9]{1,96}", reason):
                reason = "invalid_" + method.__name__
            try:
                self._append(dict(kind="refusal", operation=method.__name__,
                                  status="stopped", refusals=[reason], **LOCKED))
            finally:
                self.stopped = True
            raise
    return record


def context_pin(binding_sha256, references):
    """Pin only pre-existing inputs. The hash of the later phase is verified separately."""
    data = {"binding_sha256": binding_sha256, "references": references}
    return digest(json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode())


def checked_get(group, context, references, raw_phase, raw_sha256):
    from get214 import phase_receipt
    from d1_211 import decode
    need(group["mode"] == "P" and group["scope"] != "saved_archive" and
         all(context[k] == group[k] for k in ("machine_id_sha256", "boot_id_sha256",
                                              "registration_sha256")), "foreign_get_group")
    need(context["executable_sha256"] == group["builds"]["e_sha256"], "foreign_sdk")
    exact([context["valid_from_unix_ms"], context["expires_unix_ms"]],
          group["registration_unix_ms"], "foreign_registration_interval")
    exact(context["connections"], group["connections"], "connections_changed")
    need(context_pin(context["binding_sha256"], references) == group["get_context_sha256"],
         "changed_get_registration")
    exact(references[context["key"]], context["d1_reference"], "foreign_d1")
    raw = decode(raw_phase)
    row = phase_receipt(raw, context=context, raw_phase=raw_phase, raw_sha256=raw_sha256)
    if row["status"] == "complete":
        low, high = group["monotonic_to_unix_offset_bounds_ns"]
        for sample in raw["clock"].values():
            low = max(low, sample["unix_ns"] - sample["mono_after_ns"])
            high = min(high, sample["unix_ns"] - sample["mono_before_ns"])
        need(low <= high and raw["ladder_origin_ns"] >= group["clock"]["mono_after_ns"]
             and raw["connections_before"]["observed_mono_ns"] >=
             group["connection_receipt"]["snapshot_mono_ns"], "wrong_group_clock")
    return dict(row, context=context, references=references,
                primary_utf8=raw_phase.decode("utf8"), source_pin=raw_sha256)


def journal_rows(raw, expected_sha256):
    """Read the counted Rust writes. Failure rows stay in the immutable input."""
    need(digest(raw) == expected_sha256, "journal_hash")
    rows = raw.decode("ascii").splitlines()
    durations, refusal, last = [], None, None
    for i, line in enumerate(rows):
        cols = line.split(",")
        if (len(cols) != 7 or not all(re.fullmatch(r"0|[1-9][0-9]*", cols[k])
                                      for k in (0, 1, 2, 4, 5))):
            refusal = "malformed_or_missing_offset"
            break
        ordinal, offset, written, start, end = [int(cols[k]) for k in (0, 1, 2, 4, 5)]
        if ordinal != i or offset != i*4096 or i >= 10_000:
            refusal = "journal_discontinuity"
        elif written != 4096:
            refusal = "short_write"
        elif cols[3] != "true" or cols[6]:
            refusal = "sync_or_clock_failure"
        elif not (0 <= start < end < 2**64 and (last is None or start >= last)):
            refusal = "journal_clock"
        if refusal:
            break
        if not durations:
            first = start
        durations.append(end-start)
        last = end
    if not refusal and len(durations) != 10_000:
        refusal = "journal_incomplete"
    return dict(raw_sha256=expected_sha256, recorded_rows=len(rows), confirmed=len(durations),
                first_ns=first if durations else None, last_ns=last, refusal=refusal,
                observed_rank_ns=None if refusal else sorted(durations)[9899])


def journal_receipt(raw, sha256, *, before, after, plan):
    observed = journal_rows(raw, sha256)
    reasons = [observed["refusal"]] if observed["refusal"] else []
    try:
        for field in ("boot_id_sha256", "machine_id_sha256", "directory_sha256", "mount_sha256"):
            grid.fingerprint(plan[field], field)
        need(plan["filesystem"] == "ext4" and re.fullmatch(r"[0-9]+:[0-9]+", plan["device"]),
             "journal_volume")
        for snap in (before, after):
            exact(snap["identity"], plan, "journal_identity")
            need(snap["separate_probe"] is True and uint(snap["inode"], "inode") > 0
                 and uint(snap["result_bytes_free"], "reserve") >= RESERVE, "journal_scope")
        need(before["inode"] == after["inode"] and uint(before["size"], "size") == 0
             and uint(after["size"], "size") == 40_960_000 and after["cleaned"] is True,
             "journal_extent")
        need(uint(before["free_bytes"], "reserve") >= RESERVE + 40_960_000
             and uint(after["free_bytes"], "reserve") >= RESERVE, "journal_reserve")
        need(uint(before["mono_ns"], "before") <= observed["first_ns"]
             <= observed["last_ns"] <= uint(after["mono_ns"], "after"), "journal_time")
    except ERRORS:
        reasons.append("journal_observation_mismatch")
    return dict(kind="journal", status="stopped" if reasons else "complete", refusals=reasons,
                method="sync_data", raw=observed, before=before, after=after,
                journal_p99_ns=None if reasons else observed["observed_rank_ns"], **LOCKED)


def bind_journal(path, group, row):
    """The CSV clock is elapsed since a registered monotonic anchor, or absolute with origin 0."""
    plan = row["plan"]
    environment = read_pin(path/"environment-214.json", group["environment_sha256"])
    volume = environment["inventory"]["volumes"]["journal"]
    need(all(plan[k] == group[k] for k in ("boot_id_sha256", "machine_id_sha256"))
         and plan["filesystem"] == volume["filesystem"] and plan["device"] == volume["volume"]
         and plan["directory_sha256"] == volume["directory_sha256"], "wrong_journal_volume")
    origin = uint(plan["clock_origin_mono_ns"], "origin")
    start = origin + uint(row["before"]["mono_ns"], "probe_start")
    end = origin + uint(row["after"]["mono_ns"], "probe_end")
    low, high = group["monotonic_to_unix_offset_bounds_ns"]
    valid, expires = group["registration_unix_ms"]
    need(group["clock"]["mono_after_ns"] <= start < end and start + low >= valid*1_000_000
         and end + high < expires*1_000_000, "journal_outside_group")
    return end


def r9_receipt(passport, sequence, command, published, results, previous_end=0):
    """Validate each worker separately to retain the other slots after one failure."""
    registration = passport["registration_sha256"]
    grid.fingerprint(registration, "registration")
    need(passport["mode"] == "P" and type(sequence) is int and 0 <= sequence < 24, "inactive_group")
    start = _command_scope(command, registration, sequence, registered=True)
    need(command["loaded"] == (sequence >= 3)
         and 0 < uint(published, "publication") < start and published >= previous_end,
         "command_order")
    if sequence == 0:
        need(passport["r11"]["end_ns"] <= published, "command_before_map")
        pin = passport["opening_command_sha256"]
        need((pin is None and passport["scope"] == "saved_archive") or
             pin == digest(canonical(command)), "opening_command_changed")
    need(set(results) <= {"0", "1", "2"}, "unknown_slot")
    errors, finishes, ids, wires = [], {}, [], []
    for i, member in enumerate(passport["members"]):
        slot = str(i)
        if slot not in results:
            errors.append("missing_slot_" + slot)
            continue
        identity = dict(pid=member["pid"], registration_sha256=registration, slot=i)
        try:
            end, reason, rows = grid.phase_receipt(results[slot], identity, sequence, command, published)
        except ERRORS:
            errors.append("invalid_slot_" + slot)
            continue
        finishes[slot] = end
        ids.extend(row[0] for row in rows)
        wires.extend(rows)
        if reason is not None:
            errors.append("slot_" + slot + "_" + reason)
    expected = grid.COUNTS[sequence % 3]
    if sorted(ids) != list(range(expected)) or len(finishes) != 3:
        errors.append("stage_incomplete")
    if not errors and sequence % 3 == 2:
        try:
            grid.measurement(command, wires)
        except ERRORS:
            errors.append("measurement_invalid")
    if passport["scope"] != "saved_archive":
        lo, hi = passport["monotonic_to_unix_offset_bounds_ns"]
        valid, expiry = passport["registration_unix_ms"]
        if published + lo < valid*1_000_000 or max(start, *finishes.values(), published) + hi >= expiry*1_000_000:
            errors.append("worker_expiry")
    return dict(kind="r9", sequence=sequence, command=command, published_before_ns=published,
                results=results, finishes_ns=finishes, confirmed_ids=sorted(ids),
                status="stopped" if errors else "complete", refusals=errors, **LOCKED)


def terminal(*, issued, confirmed, outstanding, exit_codes, graceful, drained, data_present, witnessed):
    errors = []
    if not (uint(issued, "issued") == uint(confirmed, "confirmed")
            and uint(outstanding, "outstanding") == 0 and drained is True):
        errors.append("drain_or_confirmations_missing")
    if not (graceful is True and len(exit_codes) == 3
            and all(type(n) is int and n == 0 for n in exit_codes)):
        errors.append("shutdown_unproven")
    if data_present is not True:
        errors.append("no_loaded_shutdown_proof")
    if not witnessed or witnessed != issued:
        errors.append("no_matching_get_ledger")
    return dict(kind="terminal", status="stopped" if errors else "complete", refusals=errors,
                issued=issued, confirmed=confirmed, outstanding=outstanding, drained=drained,
                graceful=graceful, data_present=data_present, exit_codes=exit_codes, **LOCKED)


class Book:
    """One namespace for one passport. Each saved prefix remains independently readable."""
    def __init__(self, path, passport_sha256):
        self.path = Path(path)
        self.pin = passport_sha256
        self.group = verify_group(self.path/"passport.json", self.pin)
        self.data = self.path/"primary"
        self.data.mkdir(exist_ok=False)
        self.previous = self.pin
        self.count = self.r9_next = self.r9_end = 0
        self.witnessed = 0
        self.journal_end = None
        self.closed = self.stopped = False

    def _append(self, record):
        kind = record["kind"]
        need(not self.closed and kind in KINDS and (not self.stopped or kind == "terminal"),
             "no_advance_after_stop")
        exact(verify_group(self.path/"passport.json", self.pin), self.group, "changed_passport")
        need(record["status"] in ("complete", "stopped") and
             (record["status"] == "stopped") == bool(record["refusals"]), "record_status")
        packet = dict(schema="od7.primary.v1", ordinal=self.count, previous_sha256=self.previous,
                      passport_sha256=self.pin, mode=self.group["mode"],
                      registration_sha256=self.group["registration_sha256"],
                      record=record, **LOCKED)
        name = self.data/f"{self.count:06d}.json"
        ctl.publish(name, packet)
        self.previous = digest(canonical(packet))
        exact(read_pin(name, self.previous), packet, "readback")
        self.count += 1
        self.stopped |= record["status"] == "stopped"
        return self.previous

    @guarded
    def r9(self, command, published, results):
        row = r9_receipt(self.group, self.r9_next, command, published, results, self.r9_end)
        self._append(row)
        self.r9_next += 1
        self.r9_end = max(row["finishes_ns"].values(), default=published)
        return row

    @guarded
    def journal(self, raw, sha256, **kwargs):
        need(self.count == 0, "journal_order")
        plan = kwargs["plan"]
        need(all(plan[k] == self.group[k] for k in ("boot_id_sha256", "machine_id_sha256")),
             "foreign_journal_group")
        row = journal_receipt(raw, sha256, **kwargs)
        record = dict(row, samples_csv=raw.decode("ascii"), plan=plan)
        self.journal_end = bind_journal(self.path, self.group, record)
        self._append(record)
        return row

    @guarded
    def get(self, *, context, references, raw_phase, raw_sha256):
        row = checked_get(self.group, context, references, raw_phase, raw_sha256)
        if row["status"] == "complete":
            need(self.journal_end is not None and context["ladder_origin_ns"] >= self.journal_end,
                 "journal_before_ladder_unproven")
        self._append(row)
        if row["status"] == "complete":
            self.witnessed += len(row["evidence"]["attempts"])
        return row

    def finish(self, **facts):
        self._append(terminal(**facts, witnessed=self.witnessed))
        self.closed = True
        proof = dict(schema="od7.prefix.v1", passport_sha256=self.pin,
                     records=self.count, last_sha256=self.previous,
                     status="stopped", **LOCKED)
        ctl.publish(self.data/"index.json", proof)
        return digest(canonical(proof))


def collect_shutdown(book, state, root=None):
    """Reap the disposable empty prefix. A partial reply set can never become complete."""
    trial = state.get("preflight")
    if book.group["scope"] == "local_connection_only":
        need(state.get("connection_only") is True and trial is None, "connection_only_scope")
        need(root is None or not any((root/"probe/commands").glob("*")), "unexpected_connection_command")
        command = None
    elif trial:
        command = trial["command"]
        published = trial["published_before_ns"]
        results = {str(r["slot"]): r for r in trial["receipts"]}
        need(len(results) == len(trial["receipts"]), "duplicate_slot")
    elif root is not None and (root/"probe/commands/0.json").is_file():
        command = grid.read(root/"probe/commands/0.json")
        published = book.group["publication_lower_bound_ns"]
        results = {}
        for i in range(3):
            q = root/f"probe/results/0-{i}.json"
            if q.is_file():
                try:
                    results[str(i)] = grid.read(q)
                except ERRORS:
                    # Preserve the digest of the malformed file. Other slots remain verifiable.
                    results[str(i)] = {"unreadable_sha256": file_hash(q)}
    else:
        command = None
    if command is not None:
        book.r9(command, published, results)
    issued = state["issued_gets"]
    need(issued == 0, "disposable_scope_changed")
    return book.finish(issued=issued, confirmed=0, outstanding=0,
                       drained=state.get("teardown") == "disposable_empty_after_drain",
                       data_present=False, exit_codes=state.get("exit_codes", []),
                       graceful=state.get("graceful_departure_proved", False))


class FixtureCallbacks:
    """Supply prepare and finish to uap211.run_mode. Keep its original JSON namespace."""
    def __init__(self, gate, *, close_receipt=None):
        self.gate = gate
        self.book = None
        self.close_receipt = close_receipt

    def prepare(self, directory, state, root, command, before):
        self.book = None
        folder = directory/"receipts-214"
        folder.mkdir(exist_ok=False)
        try:
            return self.gate(folder, state, root, command, before)
        finally:
            path = folder/"passport.json"
            if path.exists():
                self.book = Book(folder, file_hash(path))

    def finish(self, directory, state, root):
        book, self.book = self.book, None
        if book is None or book.path != directory/"receipts-214":
            ctl.publish(directory/"receipts-214-failure.json", dict(
                status="stopped", reason="missing_startup_passport", **LOCKED))
            return
        pin = collect_shutdown(book, state, root)
        replay(book.path, pin)
        return pin

    def close_connection(self, state, root):
        need(state.get("connection_only") is True and callable(self.close_receipt), "connection_only_scope")
        return self.close_receipt(state, root)


def replay(path, index_sha256):
    path = Path(path)
    folder = path/"primary"
    index = read_pin(folder/"index.json", index_sha256)
    previous = pin = index["passport_sha256"]
    group = verify_group(path/"passport.json", pin)
    count = uint(index["records"], "count")
    need(index["schema"] == "od7.prefix.v1" and index["status"] == "stopped"
         and all(index[k] is False for k in LOCKED) and 0 < count <= 1000, "index")
    names = {f"{i:06d}.json" for i in range(count)} | {"index.json"}
    need(not folder.is_symlink() and {p.name for p in folder.iterdir()} == names
         and all(p.is_file() and not p.is_symlink() for p in folder.iterdir()), "changed_namespace")
    stopped = False
    rows = []
    sequence = last_end = witnessed = 0
    journal_end = None
    for i in range(count):
        name = folder/f"{i:06d}.json"
        current = file_hash(name)
        packet = read_pin(name, current)
        row = packet["record"]
        kind = row["kind"]
        if group["scope"] == "local_connection_only":
            need(kind in ("terminal", "refusal"), "connection_only_scope")
        need(packet["schema"] == "od7.primary.v1" and uint(packet["ordinal"], "ordinal") == i
             and packet["passport_sha256"] == pin and packet["previous_sha256"] == previous
             and packet["mode"] == group["mode"]
             and packet["registration_sha256"] == group["registration_sha256"]
             and all(packet[k] is False for k in LOCKED)
             and (kind == "terminal") == (i == count-1) and (not stopped or kind == "terminal"),
             "prefix")
        if kind == "r9":
            expected = r9_receipt(group, sequence, row["command"], row["published_before_ns"],
                                  row["results"], last_end)
            last_end = max(expected["finishes_ns"].values(), default=last_end)
            sequence += 1
        elif kind == "terminal":
            expected = terminal(witnessed=witnessed, **{k: row[k] for k in ("issued", "confirmed", "outstanding",
                                 "exit_codes", "graceful", "drained", "data_present")})
        elif kind == "journal":
            need(i == 0, "journal_order")
            journal_end = bind_journal(path, group, row)
            body = row["samples_csv"]
            plan = row["plan"]
            need(all(plan[k] == group[k] for k in ("boot_id_sha256", "machine_id_sha256")),
                 "foreign_journal_group")
            expected = dict(journal_receipt(body.encode("ascii"), row["raw"]["raw_sha256"],
                            before=row["before"], after=row["after"], plan=plan), samples_csv=body, plan=plan)
        elif kind == "get_phase":
            expected = checked_get(group, row["context"], row["references"],
                                   row["primary_utf8"].encode(), row["source_pin"])
            if expected["status"] == "complete":
                need(journal_end is not None and row["context"]["ladder_origin_ns"] >= journal_end,
                     "journal_before_ladder_unproven")
                witnessed += len(expected["evidence"]["attempts"])
        elif kind == "refusal":
            need(row["operation"] in ("get", "r9", "journal") and len(row["refusals"]) == 1
                 and re.fullmatch("[a-z_0-9]{1,96}", row["refusals"][0]), "invalid_refusal")
            expected = dict(kind="refusal", operation=row["operation"], status="stopped",
                            refusals=row["refusals"], **LOCKED)
        else:
            raise ValueError("unrecognized_kind")
        exact(row, expected, "recomputed_record_mismatch")
        stopped |= row["status"] == "stopped"
        rows.append(row)
        previous = current
    need(index["last_sha256"] == previous, "tail")
    return rows
