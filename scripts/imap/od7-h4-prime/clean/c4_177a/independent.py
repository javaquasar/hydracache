"""Read-only independent audit of local §177a exports. Python 3.11+, standard library only."""

import argparse
import ast
import csv
from decimal import Decimal
import hashlib
import io
import json
from pathlib import Path
import struct
import tarfile
import zlib


SHORT_IDS = ("cal-c4-b-128-1", "cal-c4-e-128-1", "cal-c4-e-4096-1", "cal-c4-b-4096-1")
FULL_IDS = (
    "full-c4-b-128-1", "full-c4-e-128-1", "full-c4-e-4096-1", "full-c4-b-4096-1",
    "full-c4-b-4096-2", "full-c4-e-4096-2", "full-c4-e-128-2", "full-c4-b-128-2",
)
ROSTER = SHORT_IDS + FULL_IDS
MARGINS = ("before", "window_start", "window_stop", "after")
BOUNDARIES = ("before", "window_end", "after")
EXPORT_NAMES = ("evidence.tar.gz", "export-receipt.json", "model.json")


def need(condition, reason):
    if not condition:
        raise ValueError(reason)


def read(path):
    return json.loads(path.read_bytes())


def canonical(value):
    return (json.dumps(value, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def counter(value):
    need(type(value) is int and value >= 0, "invalid integer counter")
    return value


def inventory(source):
    files = {}
    for path in source.rglob("*"):
        need(not path.is_symlink() and path.resolve() == path, f"redirected file: {path}")
        if path.is_dir() or path.name == "confirmed.json" and path.parent == source:
            continue
        need(path.is_file() and path.stat().st_nlink == 1, f"invalid file: {path}")
        files[path.relative_to(source).as_posix()] = [path.stat().st_size, sha(path)]
    return files


def manifest(source):
    files = inventory(source)
    sums = source / "SHA256SUMS"
    expected = {f"{checksum}  {name}" for name, (_, checksum) in files.items()
                if name not in ("SHA256SUMS", "reserved.json")}
    lines = sums.read_text(encoding="utf-8").splitlines()
    need(len(lines) == len(expected) and set(lines) == expected, "primary SHA256SUMS differs from the raw tree")
    need((source / "result.code").read_text().strip() == "0", "native test exit was unsuccessful")
    need(b"1 passed; 0 failed" in (source / "output.log").read_bytes(), "one successful test must be recorded")
    confirmed_path = source / "confirmed.json"
    if confirmed_path.exists():
        expected = dict(attempt=source.name, exit_code=0, evidence=sha(sums),
                        reservation=sha(source / "reserved.json"), closed=sha(source / "evidence/closed.json"))
        need(read(confirmed_path) == expected, "primary confirmation differs")
    return files


def archive_files(path, expected):
    max_size = sum(size for size, _ in expected.values()) + 4096 * len(expected) + 10_240
    decoder = zlib.decompressobj(wbits=31)
    raw = decoder.decompress(path.read_bytes(), max_size + 1)
    need(decoder.eof and len(raw) <= max_size and not decoder.unused_data and not decoder.unconsumed_tail,
         "gzip checksum, length or trailer is invalid")
    observed = {}
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
        for member in archive:
            name = member.name
            need(name in expected and name not in observed and member.isfile() and not member.issparse(),
                 f"unexpected, repeated or nonregular tar member: {name}")
            need(member.size == expected[name][0], f"tar member size differs: {name}")
            with archive.extractfile(member) as stream:
                observed[name] = [member.size, hashlib.file_digest(stream, "sha256").hexdigest()]
        tail = raw[archive.offset:]
        need(len(raw) % 10_240 == 0 and len(tail) >= 1024 and not any(tail), "tar end padding differs")
    need(observed == expected, "archive members or content differ from raw source")


def binding(source, request, files, folder, expected_reservation, ledger):
    attempt = source.name
    reservation, response, confirmation = (folder / f"{name}.json"
                                            for name in ("reservation", "response", "confirmation"))
    key = request["key"]
    request_sha = digest(canonical(request))
    unsigned_request = {k: v for k, v in request.items() if k != "key"}
    need(key == digest(canonical(unsigned_request)), "request key was not derived from the canonical request")
    need(read(source / "reserved.json") == request, "primary request differs from the registry")
    native = read(source / "evidence/issue-consumed.json")
    need(native == dict(issue_sha256=request_sha, key=key, profile="P", position=attempt,
                        runtime="s2-loopback", stand_authorized=False), "native consumption differs from reservation")
    need(reservation.read_bytes() == canonical(expected_reservation), "reservation chain or contents differ")
    export = folder / "export"
    need(set(p.name for p in export.iterdir()) == set(EXPORT_NAMES), "export file set differs")
    index = [dict(kind="file", path=name, bytes=(export / name).stat().st_size, sha256=sha(export / name))
             for name in EXPORT_NAMES]
    expected_receipt = dict(
        schema=1, attempt_id=attempt, key=key, request_sha256=request_sha, native_sha256=request["native_sha256"],
        archive_sha256=index[0]["sha256"], archive_bytes=index[0]["bytes"], model_sha256=index[2]["sha256"],
        files=files, local_only=True, stand_authorized=False, qualification=False, complete=True)
    need(read(export / "export-receipt.json") == expected_receipt, "export receipt differs from source or archive")
    model = read(export / "model.json")
    need(model["model_only"] is True and model["stand_issue_allowed"] is model["qualification"] is False
         and model["identity"]["attempt_id"] == attempt, "exported model scope or position differs")
    expected_response = dict(attempt_id=attempt, key=key, request_sha256=request_sha,
                             receipt_sha256=index[1]["sha256"], status="delivered", local_only=True)
    need(read(response) == expected_response, "response is not bound to the export")
    confirmed = read(confirmation)
    metrics = confirmed["metrics"]
    need(metrics["passed"] is True, "confirmation has failed metrics")
    expected_confirmation = expected_reservation | dict(
        reservation_sha256=sha(reservation), response_sha256=sha(response),
        export_sha256=digest(canonical(index)), metrics=metrics)
    need(confirmed == expected_confirmation, "confirmation content does not bind reservation, response and export")
    expected_events = [dict(event="reserved", record_sha256=sha(reservation)),
                       dict(event="confirmed", record_sha256=sha(confirmation))]
    need(ledger == expected_events, "journal sequence differs from reservation and confirmation")
    archive_files(export / "evidence.tar.gz", files)
    return dict(key=key, request_sha256=request_sha, confirmation_sha256=sha(confirmation),
                archive_sha256=index[0]["sha256"], archive_bytes=index[0]["bytes"], files=len(files))


def inspect_cpu(raw, hz, processes, members, strict):
    attempts = raw["phase"]["attempts"]
    reaps = raw["reaps"]
    count = len(attempts)
    need(count == raw["phase"]["planned"] == len(reaps) and count >= 4
         and raw["passed"] is True and raw["phase"]["first_failure_id"] is None,
         "incomplete phase or drain")
    need(all(type(a["id"]) is int and a["id"] == i and a["issue"] is a["primary"]["issue"] is None
             for i, a in enumerate(attempts)), "missing, duplicate or failed GET")
    seen = {counter(a["id"]) for a in reaps}
    need(seen == set(range(count)), "missing or alien reap IDs")
    boundary = counter(raw["window_end_ns"])
    elapsed = counter(raw["phase"]["elapsed_ns"])
    first_reap = counter(reaps[-4]["reaped_ns"])
    need(0 < boundary <= first_reap <= elapsed, "invalid issue and drain ordering")
    clock = raw["clock"]
    early = counter(clock["bridge_before_ns"]) + counter(clock["start_lead_ns"])
    late = counter(clock["bridge_after_ns"]) + counter(clock["start_lead_ns"])
    need(early <= clock["start_mono_ns"] <= late, "start outside reported capture")
    snaps = raw["resources"]
    for snap in BOUNDARIES:
        need([entry["process"] for entry in snaps[snap]] == processes, "CPU roster differs from S2")
    records = []
    margins = []
    for process, before, window, after in zip(processes, *(snaps[key] for key in BOUNDARIES)):
        pid = process["pid"]
        clocks = [counter(s[k]) for s in (before, window, after)
                  for k in ("read_begin_mono_ns", "read_end_mono_ns")]
        need(clocks == sorted(clocks), "invalid CPU sample chronology")
        checks = dict(before=early - clocks[1], window_start=clocks[2] - late - boundary,
                      window_stop=early + first_reap - clocks[3], after=clocks[4] - late - elapsed)
        margins.append(dict(pid=pid, **checks))
        samples = [s["usage"]["Ok"] for s in (before, window, after)]
        starts = {s["start_ticks"] for s in samples}
        need(len(starts) == 1 and (pid not in members or starts == {members[pid]}), "CPU incarnation changed")
        user, system = ([counter(s[field]) for s in samples] for field in ("user_ticks", "system_ticks"))
        need(user == sorted(user) and system == sorted(system), "CPU ticks regressed")
        ticks = user[1] - user[0] + system[1] - system[0]
        drain = user[2] - user[1] + system[2] - system[1]
        records.append(dict(process=process, count=count, window_ticks=ticks, drain_ticks=drain,
                            window_cpu_ns_per_all_gets_numerator=ticks * 10**9,
                            window_cpu_ns_per_all_gets_denominator=hz * count))
    minimum = {key: min(item[key] for item in margins) for key in MARGINS}
    if strict:
        need(min(minimum.values()) >= 0, f"CPU sample crossed a conservative bound: {margins}")
    return records, minimum, margins, (late, early + boundary)


def delay_from_netlink(hex_value):
    raw = bytes.fromhex(hex_value)
    need(struct.unpack_from("<6I", raw) == (1562, 1000, 0, 0, 0, 0), "netem tick delay or base options differ")
    attributes = {}
    offset = 24
    while offset < len(raw):
        length, kind = struct.unpack_from("<HH", raw, offset)
        aligned = (length + 3) & ~3
        need(length >= 4 and offset + aligned <= len(raw) and kind not in attributes,
             "invalid raw netem attributes")
        attributes[kind] = raw[offset + 4:offset + length]
        offset += aligned
    delay = struct.unpack("<q", attributes.pop(10))[0]
    need(delay == 1562 * 64 == 99_968 and attributes.pop(11) == bytes(8), "netem delay or jitter differs")
    if 14 in attributes:
        need(len(attributes.pop(14)) == 8, "invalid netem seed")
    disabled = {1: bytes(12), 3: bytes(8), 4: bytes(8), 6: bytes(16), 9: b""}
    need(all(disabled.get(kind) == payload for kind, payload in attributes.items()),
         "netem loss, reorder or shaping options are present")
    return delay


def verify_tc(raw, windows, pids, ports):
    setup = raw["setup"]
    private = counter(raw["private_inode"])
    parent = counter(raw["parent_inode"])
    need(raw["local_only"] is True and raw["stand_authorized"] is False
         and private > 0 and parent > 0 and private != parent and setup["private_inode"] == private
         and setup["parent_inode"] == parent and setup["ports"] == ports, "wrong namespace or registration")
    expected = [[pid, private] for pid in pids]
    need(raw["processes"] == dict(before=expected, after=expected), "PID membership changed or left namespace")
    need(list(map(json.loads, setup["default_routes"])) == [[], []], "default route present")
    original, = json.loads(setup["links_before"])
    before = json.loads(setup["qdisc_before"])
    raised = json.loads(setup["qdisc_up"])
    need(original["ifname"] == "lo"
         and original["link_type"] == "loopback"
         and (len(before) == 1 and before[0]["kind"] == "noqueue"
              or before == [] and original["qdisc"] == "noop" and "UP" not in original["flags"])
         and len(raised) == 1 and raised[0]["kind"] == "noqueue", "namespace did not start with a clean qdisc")
    filters_expected = {(port, 0xffff) for port in ports} | {(port << 16, 0xffff0000) for port in ports}
    previous_end, last_packets, last_bytes = 0, 0, 0
    samples = raw["samples"]
    for sample in [setup["initial"], *samples]:
        begin, end = counter(sample["begin_ns"]), counter(sample["end_ns"])
        need(sample["private_inode"] == private and previous_end <= begin < end, "tc sample timeline or namespace differs")
        link, = json.loads(sample["link_json"])
        need(link["ifname"] == "lo" and link["link_type"] == "loopback"
             and {"LOOPBACK", "UP"} <= set(link["flags"]), "namespace has a non-loopback or inactive interface")
        need([int(word, 16) for word in sample["psched"].split()] == [1000, 64, 1000000, 1000000000],
             "unexpected packet scheduler clock")
        delay = delay_from_netlink(sample["netem_options_hex"])
        need(sample["effective_delay_ns"] == delay, "reported delay differs from raw kernel delay")
        tc = json.loads(sample["qdisc_json"], parse_float=Decimal)
        need(len(tc) == 2, "wrong scheduler count")
        schedulers = {q["handle"]: q for q in tc}
        root = schedulers["1:"]
        qdisc = schedulers["40:"]
        options = qdisc["options"]
        need(root["kind"] == "prio" and root["root"] is True and root["options"]["bands"] == 4
             and root["options"]["priomap"] == [1, 2, 2, 2, 1, 2, 0, 0, 1, 1, 1, 1, 1, 1, 1, 1]
             and qdisc["kind"] == "netem" and qdisc["parent"] == "1:4"
             and options["limit"] == 1000 and options["delay"]["delay"] in (Decimal("0.000099"), Decimal("0.000099968"))
             and options["delay"]["jitter"] == options["delay"]["correlation"] == options["gap"] == 0
             and options["ecn"] is False and set(options) == {"limit", "delay", "gap", "ecn"},
             "qdisc topology, delay presentation or options changed")
        rows = json.loads(sample["filter_json"])
        seen = []
        headers = []
        for filt in rows:
            need((filt["kind"], filt["protocol"], filt["pref"], filt["chain"]) == ("u32", "ip", 1, 0),
                 "filter metadata differs")
            opt = filt.get("options", {})
            match = opt.get("match")
            if match is None:
                headers.append(opt)
                continue
            need(opt["flowid"] == "1:4" and opt["key_ht"] == "800" and opt["bkt"] == "0"
                 and match["off"] == 20 and match.get("offmask") in ("", None)
                 and set(opt) <= {"fh", "order", "key_ht", "bkt", "flowid", "not_in_hw", "match"},
                 "classifier has unexpected options or targets the wrong direction")
            seen.append((int(match["value"], 16), int(match["mask"], 16)))
        need(headers == [{}, {"fh": "800:", "ht_divisor": 1}] and len(seen) == 6 and set(seen) == filters_expected,
             "six source/destination port filters not present")
        packets, octets = (counter(qdisc[k]) for k in ("packets", "bytes"))
        need((sample["packets"], sample["bytes"], sample["drops"]) == (packets, octets, 0)
             and root["drops"] == qdisc["drops"] == 0 and packets >= last_packets and octets >= last_bytes,
             "qdisc counters dropped, regressed or differ from the raw command")
        previous_end, last_packets, last_bytes = end, packets, octets
    measured = []
    for index, (start, end) in enumerate(windows):
        selected = [s for s in samples if start <= s["begin_ns"] < s["end_ns"] <= end]
        need(len(selected) >= 2, f"measurement {index} lacks two samples within conservative bounds")
        first, last = selected[0], selected[-1]
        delta_packets = last["packets"] - first["packets"]
        delta_bytes = last["bytes"] - first["bytes"]
        need(delta_packets > 0 and delta_bytes > 0, f"no delayed traffic deltas inside measurement {index}")
        measured.append(dict(block=index, samples=len(selected), packets=delta_packets, bytes=delta_bytes,
                             start_ns=start, end_ns=end))
    return dict(passed=True, nominal_rtt_ns=200000, effective_rtt_ns=199936,
                exact_delay_ns=99968, ports=ports, directions=len(filters_expected), samples=len(samples),
                parent_inode=parent, private_inode=private, windows=measured, drops=0, measured_r9=False)


def position(source, network):
    request = read(source / "reserved.json")
    attempt = source.name
    row = request["row"]
    need(request["attempt_id"] == row["attempt_id"] == attempt and attempt in ROSTER,
         "unexpected primary position identity")
    need(request["key"] == digest(canonical({k: v for k, v in request.items() if k != "key"})),
         "primary request key differs from content")
    archive = source / "evidence"
    local_roster = read(archive / "s2-admission.json")["Ok"]["roster"]
    members = {member["pid"]: member["start"] for member in local_roster["members"]}
    pids = [local_roster["parent"], *members]
    need(len(set(pids)) == 4, "duplicated member or generator PID")
    process_ids = [dict(pid=pid, role="generator" if index == 0 else "member",
                        slot=index-1 if index else None) for index, pid in enumerate(pids)]
    meta = read(archive / "closed.json")
    order = row["order"]
    hz = counter(meta["clock_ticks"])
    need(hz > 0 and meta["order"] == order and meta["blocks"] == len(order) and meta["passed"] is True,
         "position closure or clock differs")
    phases, windows = [], []
    for index, arm in enumerate(order):
        block = archive / f"block-{index:03d}"
        local = read(block / "local.json")
        need(local["clk_tck"] == hz and local["position"] == attempt and local["order"] == order
             and local["block_index"] == index and local["policy"] == row["policy"]
             and local["payload_bytes"] == row["payload_bytes"], "phase configuration differs")
        before_s2 = read(block / "s2-admission.json")
        need(before_s2["Ok"]["roster"] == local_roster and read(block / "s2-final.json") == before_s2,
             "phase S2 roster differs")
        for phase in ("warmup", "measurement"):
            data = read(block / f"{phase}.json")
            strict = (index, phase) in ((0, "warmup"), (len(order)-1, "measurement"))
            count = row["warmup_operations" if phase == "warmup" else "operations_per_block"]
            need(data["phase"]["planned"] == count, "GET denominator differs from requested workload")
            procs, margins, limits, window = inspect_cpu(data, hz, process_ids, members, strict)
            phases.append(dict(index=index, arm=arm, phase=phase, count=count, strict=strict,
                               margins_ns=margins, per_process_margins_ns=limits, processes=procs))
            if phase == "measurement":
                windows.append(window)
    has_tc = (archive / "netns.json").is_file()
    need(has_tc == (network == "require"), f"unexpected network evidence for required mode {network}")
    ports = read(archive / "block-000/local.json")["roster"]["ports"][:3]
    traffic = verify_tc(read(archive / "netns.json"), windows, pids, ports) if has_tc else None
    if has_tc:
        need((archive / "owners-settled.json").is_file(), "missing settled owner observation")
    return dict(attempt_id=attempt, confirmed_phases=len(phases), clk_tck=hz, phases=phases,
                key=request["key"], network=traffic, s2_id=local_roster["id"])


def compare_tables(folder, positions):
    keys = ("position", "index", "arm", "phase", "process")
    with (folder / "cpu_windows.csv").open(newline="", encoding="utf-8") as file:
        reference = {}
        for record in csv.DictReader(file):
            process = ast.literal_eval(record["process"])
            key = tuple(record[k] for k in keys[:-1]) + (process["pid"],)
            need(key not in reference, f"duplicate CPU table row: {key}")
            reference[key] = record
    with (folder / "edges.csv").open(newline="", encoding="utf-8") as file:
        by_edge = {}
        for record in csv.DictReader(file):
            key = tuple(record[k] for k in ("position", "index", "phase"))
            need(key not in by_edge, f"duplicate edge table row: {key}")
            by_edge[key] = record
    cpu_count, edges_count = len(reference), len(by_edge)
    for position in positions:
        attempt = position["attempt_id"]
        for phase in position["phases"]:
            block = str(phase["index"])
            name = phase["phase"]
            for proc in phase["processes"]:
                key = (attempt, block, phase["arm"], name, proc["process"]["pid"])
                record = reference.pop(key)
                need(ast.literal_eval(record["process"]) == proc["process"] and
                     all(proc[field] == int(record[field]) for field in proc if field != "process"),
                     f"independent CPU facts differ from table: {key}")
            if phase["strict"]:
                key = (attempt, block, name)
                record = by_edge.pop(key)
                need(phase["count"] == int(record["count"]) and
                     all(phase["margins_ns"][k] == int(record[k]) for k in MARGINS),
                     f"independent conservative CPU bounds differ from table: {key}")
    need(not reference and not by_edge, "comparison contains extra CPU or edge table rows")
    return dict(cpu_rows=cpu_count, edge_rows=edges_count)


def run_series(root, network):
    path = root / "journal/registry.json"
    registry = read(path)
    registered = registry["positions"]
    need(registry["schema"] == 1 and registry["local_only"] is True and registry["stand_authorized"] is False
         and tuple(p["row"]["attempt_id"] for p in registered) == ROSTER, "unexpected registered roster")
    events = [json.loads(line) for line in (root / "journal/ledger.jsonl").read_bytes().splitlines()]
    need(len(events) == 2 * len(ROSTER), "ledger lacks 12 complete reservations and confirmations")
    need({p.name for p in (root / "raw").iterdir()} == set(ROSTER), "raw position roster differs")
    folders = {p.name for p in (root / "journal").iterdir() if p.is_dir() and p.name != "refusals"}
    need(folders == set(ROSTER), "journal position roster differs")
    registry_sha = sha(path)
    previous = None
    positions = []
    errors = []
    for index, (attempt, item) in enumerate(zip(ROSTER, registered)):
        request = item["request"]
        folder = root / "journal" / attempt
        try:
            request_sha = digest(canonical(request))
            need(item["request_sha256"] == request_sha and request["attempt_id"] == attempt
                 and item["row"] == request["row"] and request["row"]["ordinal"] == index
                 and request["local_only"] is True and request["stand_authorized"] is False,
                 "sealed request does not match registered position")
            source = root / "raw" / attempt
            files = manifest(source)
            reservation = dict(ordinal=index, attempt_id=attempt, key=request["key"], request_sha256=request_sha,
                               registry_sha256=registry_sha, previous_confirmation_sha256=previous)
            exported = binding(source, request, files, folder, reservation, events[2*index:2*index+2])
            positions.append(position(source, network) | dict(export=exported))
        except (ValueError, KeyError, OSError, TypeError, struct.error, tarfile.TarError, zlib.error) as error:
            errors.append(dict(position=attempt, reason=str(error)))
        if (folder / "confirmation.json").is_file():
            previous = sha(folder / "confirmation.json")
    if len(positions) == len(ROSTER):
        need(len({p["key"] for p in positions}) == len(ROSTER)
             and len({p["s2_id"] for p in positions}) == len(ROSTER), "repeated dispatch key or S2 incarnation")
    return positions, errors


def summarize(positions):
    phases = [phase for p in positions for phase in p["phases"]]
    strict = [phase for phase in phases if phase["strict"]]
    return dict(positions=len(positions), phases=len(phases), pid_phases=sum(len(p["processes"]) for p in phases),
                strict_phases=len(strict), strict_comparisons=16 * len(strict),
                min_margins_ns={k: min(p["margins_ns"][k] for p in strict) for k in MARGINS} if strict else {},
                exported_files=sum(p.get("export", {}).get("files", 0) for p in positions),
                measured_netem_windows=sum(len(p["network"]["windows"]) for p in positions if p["network"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--series", type=Path, help="directory with raw/<id> and journal/<id>")
    source.add_argument("--primary", type=Path, help="one native raw position")
    parser.add_argument("--network", choices=("require", "forbid"), required=True)
    parser.add_argument("--compare", type=Path, help="optional directory with control CPU comparison CSV files")
    parser.add_argument("--output", type=Path, required=True, help="new report file outside the source tree")
    args = parser.parse_args()
    root = (args.series or args.primary).resolve()
    output = args.output.resolve()
    need(root != output and root not in output.parents, "output overlaps source evidence")
    positions, errors, tables = [], [], None
    try:
        if args.series:
            positions, errors = run_series(root, args.network)
        else:
            manifest(root)
            positions = [position(root, args.network)]
        if args.compare and not errors:
            tables = compare_tables(args.compare, positions)
    except (ValueError, KeyError, OSError, TypeError, struct.error, tarfile.TarError, zlib.error) as error:
        errors.append(dict(position=None, reason=str(error)))
    report = dict(passed=not errors, root=str(root), network_mode=args.network, errors=errors,
                  source_scope="local_only", qualification=False, tables=tables, **summarize(positions),
                  measurements=positions)
    with output.open("xb") as file:
        file.write(canonical(report))
    print(json.dumps({k: v for k, v in report.items() if k != "measurements"}, ensure_ascii=False))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
