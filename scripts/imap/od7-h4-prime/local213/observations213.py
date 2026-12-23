"""Recount saved process observations. This module has no issuance path."""

from fractions import Fraction
from hashlib import file_digest, sha256
import json
from pathlib import Path
import re
import sys

PRIME = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PRIME / directory) for directory in ("local189", "local188")]

import read_grid as grid
import read_load as background
from i5_cells import FRACTIONS, INPUT_ERRORS, saturation_report
from i5_common import ACTIVE_LIMIT, Evidence, LOADS, MIN_SAMPLES, PARTITIONS, RESERVE, SECOND, SEED, SIZES
from i5_common import need, rank, same_fields, uint
from i5_native import phase_report


KEYS = tuple(f"{size}-{load}" for size in SIZES for load in LOADS)
CANONICAL = "write-on"
WINDOWS = ("idle", CANONICAL, *(f"read-{key}-on" for key in KEYS))
COMMAND_FIELDS = {"stage", "run", "loaded", "start_ns"}
ERRORS = INPUT_ERRORS + (OverflowError, RecursionError)


def _hash(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def _inventory(root):
    """Seal the reader's input namespace without reading private data or binaries."""
    need(root.is_dir(), "missing process root")
    root_names = (
        "grid.json", "role.json", "build.txt", "stop", "reserve.csv", "connect-194.jsonl",
        "private/r9-registration.json", "native-before.json", "native-after.json",
        "idle-before.json", "idle-after.json", "final.json",
    )
    paths = [root / name for name in root_names]
    paths.extend(root.glob("index-*.json"))
    dirs = [root / name for name in ("commands", "listeners", "results", "i5-native")]
    dirs.extend(root / name for name in ("write-on", *(f"write-saturation-{i}" for i in background.LEVELS)))
    dirs.extend(root / f"read-{key}-{arm}" for key in KEYS for arm in ("off", "on"))
    for path in [root, root / "private", *dirs]:
        need(not path.is_symlink() and not path.is_junction(), "linked process evidence")
    for directory in dirs:
        for path in sorted(directory.rglob("*")):
            need(not path.is_symlink() and not path.is_junction(), "linked process evidence")
            if path.name.endswith((".json", ".json.gz")):
                paths.append(path)
    for path in paths:
        need(not path.is_symlink() and not path.is_junction(), "linked process evidence")
    return {path.relative_to(root).as_posix(): _hash(path) for path in paths if path.is_file()}


def _command_scope(command, registration, sequence, *, registered):
    fields = COMMAND_FIELDS | ({"registration_sha256"} if registered else set())
    need(set(command) == fields, "wrong command schema")
    if registered:
        need(command["registration_sha256"] == registration, "foreign command registration")
    need(command["stage"] == grid.STAGES[sequence % 3]
         and uint(command["run"], "R9 run") == sequence + 1 <= 32
         and type(command["loaded"]) is bool, "wrong command stage, run or load")
    return uint(command["start_ns"], "R9 start")


def _stage(command, identities, receipts, sequence, published):
    finishes, stops, observations = {}, {}, []
    for slot, receipt in receipts.items():
        finish, stopped, rows = grid.phase_receipt(receipt, identities[slot], sequence, command, published)
        finishes[str(slot)], stops[str(slot)] = finish, stopped
        observations.extend(rows)
    observed = sorted(row[0] for row in observations)
    complete = len(finishes) == 3 and all(reason is None for reason in stops.values())
    need(not complete or observed == list(range(grid.COUNTS[sequence % 3])), "missing R9 IDs")
    return dict(finishes_ns=finishes, slot_stops=stops, confirmed_ids=observed, complete=complete), observations


def inspect_standalone_preflight(preflight, registration_sha256):
    """Verify §211's saved, registered six-direction exchange and worker finishes."""
    grid.fingerprint(registration_sha256, "registration SHA-256")
    command = preflight["command"]
    start = _command_scope(command, registration_sha256, 0, registered=True)
    published = uint(preflight["published_before_ns"], "publication")
    need(0 < published < start and command["loaded"] is False, "wrong preflight order or load")
    identities = preflight["ready"]
    receipts = preflight["receipts"]
    need(len(identities) == len(receipts) == 3, "missing preflight participants")
    need(len({uint(row["pid"], "worker PID") for row in identities}) == 3, "duplicate worker PID")
    for slot, row in enumerate(identities):
        same_fields(row, dict(slot=slot, registration_sha256=registration_sha256), "worker identity")
        need(row["pid"] > 0, "missing worker PID")
    stage, _ = _stage(command, identities, dict(enumerate(receipts)), 0, published)
    need(stage["complete"], "interrupted preflight")
    return dict(stage, published_ns=published, start_ns=start)


def _r9(evidence, registration, identities, result):
    root = evidence.root
    indices = grid.file_indices(root, r"index-(0|[1-9][0-9]*)\.json", "index-*.json")
    commands = grid.file_indices(root / "commands", r"(0|[1-9][0-9]*)\.json")
    receipts = grid.file_indices(root / "results", r"(0|[1-9][0-9]*)-([0-2])\.json",
                                ignored={f"ready-{i}.json" for i in range(3)})
    issued = indices | commands
    need(issued == set(range(len(issued))) and all(i in commands for i, _ in receipts),
         "R9 command gap or unsolicited result")
    previous_finish = 0
    registered = label = loaded = None
    for sequence in sorted(issued):
        mark = evidence.read(f"index-{sequence}.json")
        candidate = mark["label"]
        published = uint(mark["published_ns"], "R9 publication")
        last = sequence == len(issued) - 1
        need(type(candidate) is str and candidate in WINDOWS and candidate not in result["windows"]
             and max(1, previous_finish) <= published, "R9 label or publication order")
        if sequence not in commands:
            need(last, "R9 indexed command missing before further issuance")
            result["interruption"] = dict(sequence=sequence, label=candidate, reason="command_not_published")
            return
        command = evidence.read(f"commands/{sequence}.json")
        if registered is None:
            registered = "registration_sha256" in command
            result["registered_commands"] = registered
        start = _command_scope(command, registration, sequence, registered=registered)
        need(published < start, "R9 command precedes publication")
        if sequence % 3 == 0:
            label, loaded = candidate, command["loaded"]
        need(label == candidate and command["loaded"] is loaded is (label != "idle"),
             "R9 label or loaded flag changed")
        phase, observations = _stage(
            command, identities, {slot: evidence.read(f"results/{sequence}-{slot}.json")
                                  for slot in range(3) if (sequence, slot) in receipts}, sequence, published)
        phase.update(label=label, stage=command["stage"], run=command["run"], loaded=loaded,
                     published_ns=published, start_ns=start)
        result["stages"][str(sequence)] = phase
        if not phase["complete"]:
            result["interruption"] = dict(sequence=sequence, label=label, stage=command["stage"],
                                          confirmed_ids=phase["confirmed_ids"], slot_stops=phase["slot_stops"])
            need(last, "R9 issuance after interrupted phase")
            return
        previous_finish = max(phase["finishes_ns"].values())
        if sequence % 3 == 2:
            result["windows"][label] = grid.measurement(command, observations)
    result["complete"] = bool(issued) and len(issued) % 3 == 0


def _progress(evidence, label, profile):
    receipt = evidence.read(label + ".json")
    # Check the same R11 and readiness fields used by the real background reader.
    placement = profile["placement"]
    same_fields(receipt, {"placement": placement}, "R11 boundary")
    statuses = receipt["status"]
    members = sorted(row["node_id"] for row in placement["members"])
    leader = placement["leader"]
    need(len(statuses) == 3, "R11 member coverage")
    times, progress = [], []
    for slot, row in enumerate(statuses):
        same_fields(row, dict(leader=leader["node_id"], term=leader["term"], epoch=leader["epoch"],
                              quorum=True, members=members), "R11 authority")
        same_fields(row["imap"], dict(epoch=leader["epoch"], ready=True), "R11 readiness")
        need(sorted(row["voters"]) == sorted(background.fnv(name.encode()) for name in members), "R11 voters")
        commit, applied = row["commit"], row["applied"]
        if commit is None and applied is None:
            need(row.get("local") is None and "dashboard" not in row, "R11 progress witness contradicts null")
            indexes = None
        else:
            need(uint(applied, "R11 applied") <= uint(commit, "R11 commit"), "R11 applied past commit")
            indexes = [commit, applied]
        if "dashboard" in row:
            same_fields(row["dashboard"], dict(commit_index=commit, applied_index=applied), "R11 dashboard")
        elif row.get("local") is not None:
            same_fields(row["local"], dict(**placement["members"][slot], voter=True,
                                           commit_index=commit, applied_index=applied), "R11 local progress")
        times.append(uint(row["at_ns"], "R11 clock"))
        progress.append(indexes)
    need(times == sorted(times), "R11 clock order")
    return dict(first_ns=times[0], last_ns=times[-1], progress=progress)


def _connections(evidence, topology, before):
    receipts = {slot: [] for slot in range(3)}
    with (evidence.root / "connect-194.jsonl").open(encoding="utf-8") as stream:
        for line in stream:
            row = json.loads(line, object_pairs_hook=grid.unique)
            slot = uint(row["slot"], "connection slot")
            need(slot in receipts, "foreign connection slot")
            receipts[slot].append(row)
    inodes = set()
    result = []
    for slot, member in enumerate(topology["members"]):
        generation = uint(member["connection_generation"], "connection generation")
        attempts = receipts[slot]
        need(generation > 0 and attempts, "missing accepted SDK connection")
        finish = 0
        for attempt, row in enumerate(attempts, start=1):
            accepted = attempt == len(attempts)
            same_fields(row, dict(registration_sha256=topology["registration_sha256"], slot=slot,
                                  pid=member["pid"], connection_generation=generation,
                                  attempt=attempt, accepted=accepted), "SDK connection identity")
            start = uint(row["start_mono_ns"], "connection start")
            end = uint(row["finish_mono_ns"], "connection finish")
            need(0 < start and finish <= start <= end <= before, "SDK connection clock")
            need(row["error_code"] is None if accepted else type(row["error_code"]) is str,
                 "SDK connection outcome")
            finish = end
        server, client = (member[key] for key in ("connection_socket", "connection_client_socket"))
        need(server in member["sockets"] and server["local"] == member["hc2_addr"]
             and server["local"] == client["remote"] and server["remote"] == client["local"]
             and server["state"] == client["state"] == "01" and member["hc2_connections"] == 1,
             "unbound HC/2 socket pair")
        for socket in (server, client):
            inode = uint(socket["inode"], "connection inode")
            need(inode > 0 and inode not in inodes, "duplicate HC/2 socket")
            inodes.add(inode)
        result.append(dict(slot=slot, connection_generation=generation, accepted_mono_ns=finish))
    return result


def _preload(evidence, name):
    path = f"i5-native/{name}"
    _, plan_hash = evidence.read(f"{path}/plan.json", with_hash=True)
    same_fields(evidence.read(f"{path}/preload.json"),
                dict(attempted=PARTITIONS, planned=PARTITIONS, confirmed=list(range(PARTITIONS)),
                     plan_sha256=plan_hash, failure=None, release_eligible=False), "GET preload")


def _get(evidence, profile, load, rate, after):
    size = profile["payload_bytes"]
    key = f"{size}-{load}"
    path = f"i5-native/{key}"
    offered = rate * FRACTIONS[load] if load in FRACTIONS else None
    get = phase_report(evidence, profile, load, MIN_SAMPLES, ACTIVE_LIMIT if offered else 1, offered)
    _preload(evidence, key)
    summary = evidence.read(f"{path}/summary.json")
    same_fields(summary, dict(sample_count=get["successful"], p99_ns=get["p99_ns"],
                              peak_active=get["peak_active"], r8_linux_absolute=bool(offered),
                              completed_in_drain=get["completed_in_drain"],
                              completed_in_release_window=get["completed_in_release_window"],
                              max_release_lag_ns=get["release_lag_max_ns"]), "GET summary")
    phase = evidence.read(f"{path}/phase.json")
    value = sha256(SEED.to_bytes(8, "big") + bytes(size - 8)).hexdigest()
    rows = phase["measurement"]["ledger"]["attempts"]
    need(all(row.get("observed_value_sha256") == value for row in rows), "GET value witness")
    start = get["clock_start_ns"]
    drained = start + get["drained_elapsed_ns"]
    need(after <= start < drained, "GET started before prior drain")
    timer = phase["measurement"]["timer"]
    cpu = None
    if timer is not None:
        thread = timer["thread"]
        same_clock = phase["measurement"]["clock"]
        need(same_clock["bridge_before_ns"] <= thread["entered_mono_ns"] <= start
             <= thread["stopped_mono_ns"] <= drained, "R8 lifetime outside GET")
        cpu = thread["affinity"][0]
    stored = f"{path}/phase.json"
    pin = evidence.files.get(stored) or evidence.files[stored + ".gz"]
    return dict(get=get, drain_ns=drained, get_phase_sha256=pin, get_plan_sha256=phase["plan_sha256"],
                timer_cpu=cpu, missed_period_permits=_late_permits(rows, phase["offered_ops_per_sec"]))


def _late_permits(rows, rate):
    if rate is None:
        return 0
    return sum(row["permit_ns"] >= round(Fraction.from_float((row["id"] + 1) / rate) * SECOND)
               for row in rows)


def _background(evidence, result, label, topology, family, rate, *, control_rate=None):
    windows = result["r9"]["windows"]
    interrupted = result["r9"]["interruption"]
    size = 128 if family == "write" else int(label.split("-")[1])
    stopped = (interrupted is not None and interrupted.get("label") == label
               and interrupted.get("stage") == "measurement" and (evidence.root / "stop").is_file())
    phase = background._observations(evidence, label, background._profile(topology, size), family,
                                     ACTIVE_LIMIT if rate is not None else 1, rate, interrupted=stopped)
    span = None
    invalid_overlap = False
    target = rate if rate is not None else control_rate
    if stopped:
        report = background._partial_window(label, phase, target)
    else:
        if label in windows:
            try:
                span, _ = background._r9_span(windows, label, phase.origin)
                invalid_overlap = span[1] - span[0] < 15 * SECOND
                if invalid_overlap:
                    span = None
            except ValueError:
                invalid_overlap = True
        report = background._window(phase.rows, target, span, closed=rate is None)
    if not stopped and rate is not None:
        background._accounting(evidence, label, phase.rows, report)
    report.update(start_ns=phase.origin, drain_ns=phase.origin + phase.elapsed,
                  observed_rows=len(phase.rows), span=report.get("span"))
    if invalid_overlap:
        report["problems"].append("background_r9_overlap")
    if rate is not None:
        report["missed_period_permits"] = _late_permits(phase.rows, rate)
        if report["missed_period_permits"]:
            report["problems"].append("r8_release_missed")
    if label in windows and windows[label]["start_ns"] != phase.origin + background.WARMUP:
        report["problems"].append("full_window_offset")
    if not stopped:
        profile = background._profile(topology, size)
        try:
            before = _progress(evidence, label + "/before", profile)
            after = _progress(evidence, label + "/after", profile)
        except ERRORS:
            report["problems"].append("background_progress_unobserved")
        else:
            report["boundaries"] = dict(before=before, after=after)
            if family == "read":
                if None in before["progress"] or None in after["progress"]:
                    report["problems"].append("background_progress_unobserved")
                elif before["progress"] != after["progress"]:
                    report["problems"].append("read_progress_changed")
            if label in windows:
                stage = result["r9"]["stages"][str(windows[label]["run"] - 1)]
                if max(stage["finishes_ns"].values()) > after["first_ns"]:
                    report["problems"].append("r9_drain_after_r11_boundary")
    if family == "read" and not stopped:
        values = [row["primary"]["reply_ns"] - row["scheduled_ns"] for row in phase.rows
                  if background.WARMUP <= row["scheduled_ns"] < background.CLOSE]
        sample_rank, p99 = rank(values) if values else (None, None)
        report["get"] = dict(successful=len(values), rank=sample_rank, p99_ns=p99)
        if len(values) < MIN_SAMPLES:
            report["problems"].append("get_sample_floor")
    return report


def _write_ladder(evidence, topology):
    rate = background._write_saturation(evidence, topology)
    levels = []
    for workers in background.LEVELS:
        level = evidence.read(f"write-saturation-{workers}/level.json")
        levels.append(level)
        if level["decision"] != "continue":
            break
    return rate, dict(started_ns=levels[0]["started_ns"], ended_ns=levels[-1]["ended_ns"],
                      workers=[level["workers"] for level in levels])


def _origin_bounds(rungs):
    """Intersect possible origins. Rung times are relative to one ladder start."""
    lower, upper = 0, None
    for rung in rungs:
        lower = max(lower, rung["drained_mono_ns"] - rung["ladder_elapsed_end_ns"])
        bound = rung["started_mono_ns"] - rung["ladder_elapsed_start_ns"]
        upper = bound if upper is None else min(upper, bound)
    if upper is not None and lower <= upper:
        return [lower, upper]
    return None


def _order_is_212(result):
    """Compare actual collected intervals with the §212 controller barriers."""
    windows, stages = (result["r9"][key] for key in ("windows", "stages"))
    loads = result["background"]

    def r9_interval(label):
        if label not in windows:
            return None
        last_run = windows[label]["run"]
        first = stages[str(last_run - 3)]["published_ns"]
        last = max(stages[str(last_run - 1)]["finishes_ns"].values())
        if label in loads:
            load = loads[label]
            first = min(first, load["start_ns"])
            last = max(last, load["drain_ns"], load.get("boundaries", {}).get("after", {}).get("last_ns", 0))
        elif label == "idle":
            last = max(last, result["boundaries"].get("idle-after", {}).get("last_ns", 0))
        return first, last

    order = []
    for size in ("128", "4096", "write-128"):
        ladder = result["ladders"].get(size)
        if ladder:
            order.append((ladder["started_ns"], ladder["ended_ns"]))
    order.extend((r9_interval("idle"), r9_interval(CANONICAL)))
    for key in KEYS:
        cell = result["cells"].get(key)
        if cell:
            order.append((cell["get"]["clock_start_ns"], cell["drain_ns"]))
        control = loads.get(f"read-{key}-off")
        if control:
            if not key.endswith("-inflight_1"):
                return False
            order.append((control["start_ns"], control["drain_ns"]))
        order.append(r9_interval(f"read-{key}-on"))
    intervals = [interval for interval in order if interval is not None]
    return all(left[1] <= right[0] for left, right in zip(intervals, intervals[1:]))


def inspect_observations(process_root, *, executable_sha256=None, registration_sha256=None):
    """Recount the §189 layout and keep verified observations even for a stopped group."""
    root = Path(process_root)
    evidence = Evidence(root)
    r9 = dict(windows={}, stages={}, interruption=None, complete=False, registered_commands=None)
    result = dict(status="stopped", reason=None, stops=[], release_eligible=False, publishable=False,
                  registration_sha256=None, executable_sha256=None, grid=None, observed_monotonic_ns=None,
                  r9=r9, cells={}, ladders={}, background={}, boundaries={}, connections=[], files={})
    stamps = []

    def stop(code, **fields):
        if result["reason"] is None:
            result["reason"] = code
        result["stops"].append(dict(code=code, **fields))

    def read_section(code, operation):
        try:
            return operation()
        except ERRORS as error:
            detail = str(error)
            fields = {"detail": detail} if re.fullmatch(r"[a-zA-Z0-9_ -]{1,120}", detail) else {}
            stop(code, error=type(error).__name__, **fields)
            return None

    def identify():
        registration, identities = grid.grid_identity(root)
        topology = evidence.read("grid.json")
        executable = topology["build_sha256"]
        need(executable_sha256 in (None, executable) and registration_sha256 in (None, registration),
             "foreign process build or registration")
        return topology, registration, identities

    def boundary(label, profile):
        row = read_section("r11_" + label.replace("/", "_"), lambda: _progress(evidence, label, profile))
        if row is not None:
            result["boundaries"][label] = row
            stamps.extend((row["first_ns"], row["last_ns"]))
            if None in row["progress"]:
                stop("r11_progress_unobserved", boundary=label)
        return row

    def inspect_bound_sources(topology, registration, identities):
        result.update(
            registration_sha256=registration, executable_sha256=topology["build_sha256"],
            grid={**{key: topology[key] for key in (
                "schema_version", "registration_sha256", "build_sha256", "leader_slot", "term", "epoch",
                "quorum_ok", "map_sha256", "not_before_unix_ms", "expires_unix_ms")},
                "members": [{key: member[key] for key in ("slot", "pid", "generation", "tls_leaf_sha256",
                                                           "hc2_connections")} for member in topology["members"]]},
        )
        read_section("r9_invalid", lambda: _r9(evidence, registration, identities, r9))
        for stage in r9["stages"].values():
            stamps.extend([stage["published_ns"], *stage["finishes_ns"].values()])
        if r9["registered_commands"] is False:
            stop("r9_historical_unregistered_commands")
            stop("historical_order_not_212")
        if r9["interruption"]:
            stop("r9_interrupted", sequence=r9["interruption"]["sequence"])
        if not r9["complete"] or tuple(r9["windows"]) != WINDOWS:
            stop("r9_windows_incomplete_or_out_of_order")

        profile = background._profile(topology, 128)
        idle = r9["windows"].get("idle")
        if idle:
            if idle["p50_ns"] < 200 * 900:
                stop("r9_idle_floor")
            first = boundary("idle-before", profile)
            last = boundary("idle-after", profile)
            preflight = r9["stages"].get(str(idle["run"] - 3))
            measurement = r9["stages"][str(idle["run"] - 1)]
            if first and last and preflight:
                if (first["last_ns"] > preflight["published_ns"]
                        or max(measurement["finishes_ns"].values()) > last["first_ns"]):
                    stop("idle_r9_boundary_order")
                if None not in first["progress"] and None not in last["progress"] and first["progress"] != last["progress"]:
                    stop("idle_progress_changed")
        else:
            stop("missing_idle")

        first_observed = min(stamps, default=None)
        if first_observed is None or any("connection_generation" not in row for row in topology["members"]):
            stop("connection_generation_unobserved")
        else:
            connections = read_section("connection_receipt_invalid",
                                       lambda: _connections(evidence, topology, first_observed))
            if connections is not None:
                result["connections"] = connections
                for member, connection in zip(result["grid"]["members"], connections, strict=True):
                    member["connection_generation"] = connection["connection_generation"]

        rates = {}
        native_before = boundary("native-before", profile)
        previous = native_before["last_ns"] if native_before else 0
        for size in SIZES:
            profile = background._profile(topology, size)
            ladder = read_section(f"read_ladder_{size}", lambda: saturation_report(evidence, profile, MIN_SAMPLES))
            if ladder is None:
                continue
            rate, summary = ladder
            rates[size] = rate
            result["ladders"][str(size)] = summary
            ladder_end = 0 if r9["registered_commands"] else previous
            for rung in summary["rungs"]:
                name = f"{size}-saturation-{rung['workers']}"
                read_section("get_ladder_preload_" + name, lambda: _preload(evidence, name))
                path = f"i5-native/{name}"
                level = evidence.read(f"{path}/level.json")
                elapsed_start, elapsed_end = level["started_ns"], level["ended_ns"]
                clock = evidence.read(f"{path}/phase.json")["measurement"]["clock"]
                start = clock["start_mono_ns"]
                end = start + rung["elapsed_ns"]
                rung.update(started_mono_ns=start, drained_mono_ns=end,
                            ladder_elapsed_start_ns=elapsed_start, ladder_elapsed_end_ns=elapsed_end)
                summary.setdefault("started_ns", start)
                summary["ended_ns"] = end
                if ladder_end > start:
                    stop("read_ladder_before_previous_drain", size=size)
                ladder_end = end
                stamps.extend((start, end))
            bounds = _origin_bounds(summary["rungs"])
            if bounds is None:
                stop("read_ladder_level_clock_unanchored", size=size)
            else:
                summary["level_origin_bounds_ns"] = bounds
            previous = max(previous, ladder_end)
            if idle and ladder_end > r9["stages"][str(idle["run"] - 3)]["published_ns"]:
                stop("read_ladder_not_before_idle", size=size)
            for load in LOADS:
                key = f"{size}-{load}"
                cell = read_section("native_get_" + key, lambda: _get(evidence, profile, load, rate, previous))
                if cell is None:
                    break
                result["cells"][key] = cell
                begin, previous = cell["get"]["clock_start_ns"], cell["drain_ns"]
                stamps.extend((begin, previous))
                # The fixed-count native producer has no standalone warmup or
                # scored-window receipt. Its raw GET rank remains diagnostic.
                if cell["get"]["release_window_ns"] < background.DURATION:
                    stop("native_get_release_window_short", key=key)
                else:
                    stop("native_get_scored_window_unobserved", key=key)
                if cell["missed_period_permits"]:
                    stop("native_get_r8_release_missed", key=key)
                for stage in r9["stages"].values():
                    finish = max(stage["finishes_ns"].values(), default=None)
                    if stage["complete"] and begin < finish and stage["start_ns"] < previous:
                        stop("native_get_overlaps_r9", key=key, run=stage["run"])
        native_after = boundary("native-after", profile)
        if native_after and previous > native_after["first_ns"]:
            stop("native_after_before_drain")
        if tuple(result["cells"]) != KEYS:
            stop("native_get_keys_incomplete")

        write_ladder = read_section("canonical_write_ladder", lambda: _write_ladder(evidence, topology))
        if write_ladder is not None:
            write_rate, write_summary = write_ladder
            result["ladders"]["write-128"] = write_summary
            stamps.extend((write_summary["started_ns"], write_summary["ended_ns"]))
            write = read_section("canonical_write_background",
                                 lambda: _background(evidence, result, CANONICAL, topology, "write", write_rate / 2))
            if write is not None:
                result["background"][CANONICAL] = write
                stamps.extend((write["start_ns"], write["drain_ns"]))
                if write["problems"]:
                    stop("canonical_write_controls")
        prior_background = 0 if r9["registered_commands"] else (native_after["last_ns"] if native_after else previous)
        for key in KEYS:
            size, load = key.split("-", 1)
            if int(size) not in rates:
                continue
            rate = float(rates[int(size)]) * background.FRACTIONS[load] if load in FRACTIONS else None
            off_label, on_label = f"read-{key}-off", f"read-{key}-on"
            reference = None
            if rate is None or (root / off_label).is_dir():
                off = read_section("background_" + off_label,
                                   lambda: _background(evidence, result, off_label, topology, "read", rate))
                if off is not None:
                    result["background"][off_label] = off
                    stamps.extend((off["start_ns"], off["drain_ns"]))
                    if off["start_ns"] < prior_background or off["problems"]:
                        stop("background_off_controls", key=key)
                    prior_background = off["drain_ns"]
                    reference = off["full"]["actual_ops_per_sec"] if rate is None else None
            on = read_section("background_" + on_label, lambda: _background(
                evidence, result, on_label, topology, "read", rate, control_rate=reference))
            if on is None:
                continue
            result["background"][on_label] = on
            stamps.extend((on["start_ns"], on["drain_ns"]))
            if on["start_ns"] < prior_background or on["problems"]:
                stop("background_on_controls", key=key)
            prior_background = on["drain_ns"]
            if on_label not in r9["windows"]:
                stop("missing_loaded_r9", key=key)

        if not _order_is_212(result):
            stop("clock_order_not_212")
        for load in result["background"].values():
            for edge in load.get("boundaries", {}).values():
                stamps.extend((edge["first_ns"], edge["last_ns"]))
        prior_stamp = max(stamps, default=0)
        final = boundary("final", profile)
        if final and prior_stamp > final["first_ns"]:
            stop("final_boundary_before_drain")

        def reserve():
            rows = [tuple(map(int, row.split(","))) for row in (root / "reserve.csv").read_text().splitlines()]
            need(rows and all(len(row) == 2 and row[1] >= RESERVE for row in rows), "disk reserve")
            need(all(0 < b[0] - a[0] < 3 * SECOND for a, b in zip(rows, rows[1:])), "disk sampling gap")
            need(stamps and rows[0][0] <= min(stamps) and max(stamps) <= rows[-1][0] + 2 * SECOND,
                 "disk sampling does not bracket receipt clocks")
            return min(row[1] for row in rows)

        result["minimum_free_bytes"] = read_section("disk_reserve_unverified", reserve)

    initial = read_section("process_inventory_invalid", lambda: _inventory(root))
    if initial is not None:
        identity = read_section("grid_identity_invalid", identify)
        if identity is not None:
            read_section("process_receipt_invalid", lambda: inspect_bound_sources(*identity))
        if "stop" in initial:
            stop("process_stop_marker")
        # A receipt is trusted only if both inventories and every reader hash agree.
        final_inventory = read_section("process_inventory_changed", lambda: _inventory(root))
        if final_inventory != initial or any(initial.get(name) != pin for name, pin in evidence.files.items()):
            result.update(grid=None, registration_sha256=None, executable_sha256=None,
                          r9=dict(windows={}, stages={}, interruption=None, complete=False,
                                  registered_commands=None),
                          cells={}, ladders={}, background={}, boundaries={}, connections=[])
            stamps.clear()
            stop("process_receipts_changed")
        else:
            result["files"] = initial
    if stamps:
        result["observed_monotonic_ns"] = [min(stamps), max(stamps)]
    if not result["stops"]:
        result["status"] = "complete"
    return result
