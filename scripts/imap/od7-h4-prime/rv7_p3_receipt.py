"""Verify the retained evidence of one completed fixed V2 position offline."""

from collections import Counter
import json
from pathlib import Path
import stat

from rv7_p3 import count_for, is_scout, FixedStream, _canonical, check_cells, registration
from rv7_firstread import original_inventory
import rv7_observer as counters
from rv7_supervisor import FORCED_END
from rv7_v2_export import check_bounds, check_issues, inventory, manifest_digest, required_paths
from rv7_v3 import REACTORS, TIMER, allow_preload, idle_window, netns
from i5_common import LOADS, RESERVE, same_fields
from i5_native import plan_slots
from read_grid import PORTS, need, read, uint, unique


STARTED_EARLY = "started_followers_before_head_ready_total"
MAX_MONITOR_GAP_NS = 3_000_000_000


def _exact(value, expected, message):
    need(_canonical(value) == _canonical(expected), message)


def _plain_directory(path):
    need(path.is_dir() and ".." not in path.parts and all(
        not p.is_symlink() and not getattr(p, "is_junction", lambda: False)()
        for p in (path, *path.parents)), "redirected or missing position directory")


def _plain_file(path):
    info = path.lstat()
    need(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, f"invalid evidence file {path.name}")
    return path


def _json(directory, name):
    return read(_plain_file(directory / name))


def _reject_constant(value):
    raise ValueError(f"invalid JSON number {value}")


def _journal(directory, name, limit=None):
    with _plain_file(directory / name).open("rb") as source:
        while raw := source.readline(limit + 2 if limit else -1):
            need(raw.endswith(b"\n") and (limit is None or len(raw) <= limit + 1),
                 f"incomplete or oversized row in {name}")
            row = json.loads(raw, object_pairs_hook=unique, parse_constant=_reject_constant)
            need(type(row) is dict, f"invalid row in {name}")
            yield row


def _ended(directory, profile, pids):
    rows = list(_journal(directory, "owner.jsonl"))
    need(len(rows) == 12 and rows[-1]["event"] == "forced_end", "missing full V2 forced end")
    worker = uint(rows[5]["pid"], "measurement PID")
    need(0 < worker < 2**32 and worker not in pids, "foreign measurement identity")
    identity = {key: profile[key] for key in ("run_id", "registration_sha256")}

    def record(event, member_pids=pids, **fields):
        return dict(event=event, **identity, member_pids=member_pids, **fields)

    exits = [dict(slot=slot, pid=pid, signal="SIGKILL", signal_sent=True, returncode=-9)
             for slot, pid in enumerate(pids)]
    receipt = rows[7].get("receipt")
    need(type(receipt) is dict, "missing V2 owner journal receipt")
    _exact(rows, [
        record("supervisor_started", [], disposable_synthetic=True),
        *(record("member_started", pids[:slot + 1], slot=slot, pid=pid)
          for slot, pid in enumerate(pids)),
        record("measurement_launch_authorized"),
        record("measurement_started", pid=worker),
        record("measurement_exited", pid=worker, returncode=0),
        record("termination_authorized", receipt=receipt),
        *(record("member_termination", **outcome) for outcome in exits),
        record("forced_end", outcome=FORCED_END, termination=exits),
    ], "invalid V2 owner journal sequence or identity")
    return receipt


def _manifest(directory, original, source, destination, profile):
    roots = (original, source, destination)
    for root in roots:
        _plain_directory(root)
    for i, left in enumerate(roots):
        for right in roots[i + 1:]:
            need(not left.samefile(right) and not left.is_relative_to(right)
                 and not right.is_relative_to(left), "independent evidence trees required")
    paths = required_paths(LOADS, comparison=profile)
    for folder in {Path(name).parent for name in paths}:
        _plain_directory(original / folder)
    manifest = original_inventory(original, LOADS, comparison=profile)
    originals = [(original / name).lstat() for name, _, _ in manifest]
    identities = {(info.st_dev, info.st_ino) for info in originals}
    need(len(identities) == len(manifest), "shared original file identity")
    need(len(manifest) == 46 and inventory(source, seen=identities) == manifest
         and inventory(destination, seen=identities) == manifest, "independent copies differ")
    _exact(_json(directory, "public-manifest.json"), manifest, "public manifest mismatch")
    return manifest


def _placement(directory, grid, pids, simulated):
    before = _json(directory, "placement-before.json")
    _exact(_json(directory, "placement.json"), before, "reactor placement changed")
    if simulated:
        _exact(before, [], "unexpected simulated placement")
    else:
        need(type(before) is list and len(before) == 3, "missing reactor placement")
        for lane, pid, cpu in zip(before, pids, REACTORS, strict=True):
            need(type(lane) is list and len(lane) == 4, "invalid reactor placement")
            _exact(lane[:2], [pid, cpu], "wrong reactor PID or CPU")
            need(all(uint(x, "reactor task identity") > 0 for x in lane[2:]), "invalid reactor task identity")
        need(len({lane[2] for lane in before}) == 3, "duplicate reactor thread")
    inodes = set()
    for member in grid["members"]:
        server = member["connection_socket"]
        client = member["connection_client_socket"]
        same_fields(member, {"hc2_connections": 1}, "HC/2 member")
        need(server in member["sockets"] and server["local"] == member["hc2_addr"]
             and server["state"] == client["state"] == "01" and client["local"] == server["remote"]
             and client["remote"] == server["local"], "unbound HC/2 endpoints")
        for row in (client, *member["sockets"]):
            inode = uint(row["inode"], "socket inode")
            need(inode > 0 and inode not in inodes, "shared socket identity")
            inodes.add(inode)


def _stream(directory, grid, profile, pids):
    stream = FixedStream(profile["run_id"], profile["registration_sha256"], pids, grid, comparison=profile)
    barriers = []
    for event in _journal(directory, "events.jsonl", limit=65536):
        stream.event(event)
        kind = event["event"]
        if kind in ("identity", "preload_end", "drained", "complete") or (
                kind == "status" and event["label"] == "native-before" and event["slot"] == 2):
            barriers.append(event)
    need(stream.complete and tuple(phase.label for phase in stream.phases) == LOADS,
         "incomplete fixed event stream")
    return stream, barriers


def _barriers(directory, grid, mode, events, simulated, comparison=None):
    records = _json(directory, "barriers.json")
    need(type(records) is list and len(records) == len(events) == 9, "incomplete owner barriers")
    records += [_json(directory, name) for name in ("disconnected.json", "final-counters.json")]
    primary = [owner["primary"] for owner in grid["owners"]]
    puts_by_slot = Counter(primary)
    puts = tuple(puts_by_slot[slot] for slot in range(3))
    seen = [{}, {}, {}]
    totals = [0, 0, 0]
    starts = dict.fromkeys(LOADS[1:], 0)
    previous_end = 0
    bounds = []
    for index, record in enumerate(records):
        event = events[index] if index < len(events) else {"event": "disconnected"}
        kind = event["event"]
        closing = kind == "disconnected"
        expected = {"event": kind}
        delta = (0, 0, 0)
        if kind == "status":
            expected.update(label="native-before", slot=2)
        if kind in ("preload_end", "drained"):
            label = event["phase"]
            expected["phase"] = label
            if kind == "preload_end":
                delta = puts
            else:
                counts = Counter(row["owner"] for row in plan_slots(primary, count_for(label, comparison)))
                delta = tuple(counts[i] for i in range(3))
        totals = [total + count for total, count in zip(totals, delta, strict=True)]
        if not closing:
            sdk = [dict(zip(counters.SDK_FIELDS, (total, total, 0, 0, 0, 0))) for total in totals]
            _exact(event["sdk"], sdk, "worker SDK counters disagree with the fixed plans")
            expected["sdk"] = sdk
        same_fields(record, expected, "owner barrier")
        need(record.keys() == expected.keys() | {"samples"}, "unexpected owner barrier fields")
        samples = record["samples"]
        need(type(samples) is list and samples and (closing or len(samples) == 1),
             "missing or repeated barrier samples")
        first = uint(samples[0]["started_mono_ns"], "counter sample start")
        prior_closed = {0, 1, 2} if index == len(records) - 1 else set()
        for sample_index, sample in enumerate(samples):
            need(not sample_index or len(prior_closed) < 3, "samples after full disconnect")
            start = uint(sample["started_mono_ns"], "counter sample start")
            end = uint(sample["finished_mono_ns"], "counter sample end")
            need(previous_end <= start <= end and start > 0, "counter samples overlap or regress")
            previous_end = end
            slots = sample["slots"]
            need(type(slots) is list and len(slots) == 3, "missing counter slots")
            closed = set()
            for slot, (row, total) in enumerate(zip(slots, totals, strict=True)):
                same_fields(row, {"slot": slot}, "counter slot")
                _exact(row["imap"], dict(zip(counters.IMAP_FIELDS, (total, 0, 0, 0))),
                       "wrong IMap totals or foreign operation")
                clients = row["clients"]
                if closing and clients["hc2"] == counters.CLOSED:
                    closed.add(slot)
                state = counters.CLOSED if slot in closed else counters.OPEN
                expected_clients = {"hc2": state, "total": state}
                if "resp" in clients:
                    expected_clients["resp"] = dict.fromkeys(counters.CLIENT_FIELDS, 0)
                _exact(clients, expected_clients, "wrong connections or active invocations")
                p3 = row["p3"]
                reasons = p3[counters.P3_REASON_FIELD]
                need(p3.keys() == set(counters.P3_FIELDS) | {counters.P3_REASON_FIELD}
                     and reasons.keys() == set(counters.P3_REASONS), "missing or extra P3 counters")
                counters._counters(p3, counters.P3_FIELDS, "P3")
                counters._counters(reasons, counters.P3_REASONS, "P3 reasons")
                eligible = kind == "drained" and mode == "p3" and label in starts
                counters._check_p3(p3, seen[slot], mode, delta[slot] if eligible else 0, slot,
                                   sliding=is_scout(comparison))
                if eligible:
                    starts[label] += p3[STARTED_EARLY] - seen[slot][STARTED_EARLY]
                seen[slot] = p3
            need(prior_closed <= closed, "invalid disconnect progression")
            prior_closed = closed
        if closing:
            need(len(prior_closed) == 3, "measurement connections have not closed")
        elif not simulated:
            # The worker starts recv_timeout after send. Its wait origin is not in this log.
            need(event["at_ns"] <= first, "counter sample precedes worker event")
        bounds.append((first, previous_end))
    return starts, bounds


def _watch(directory, source, idle_network, network, simulated, bounds, cells, isolated=None):
    samples = []
    free_samples = []
    setup = None if simulated else _json(directory, "network-setup.json")
    prior = None if simulated else setup["initial"]
    for row in _journal(directory, "watch.jsonl"):
        free = row["free"]
        need(type(free) is list and len(free) == 3 and
             all(uint(size, "watch reserve") >= RESERVE for size in free), "watch reserve below 64 MiB")
        sample = row["network"]
        begin = uint(sample["begin_ns"], "watch sample start")
        end = uint(sample["end_ns"], "watch sample end")
        need(0 < begin < end and uint(sample["drops"], "network drops") == 0,
             "invalid watch sample or network drops")
        if isolated is not None:
            _exact(sample, dict(begin_ns=begin, end_ns=end, private_inode=isolated["namespace"],
                                effective_delay_ns=0, drops=0, bytes=0, packets=0),
                   "invalid isolated sample")
        elif simulated:
            _exact(sample, dict(begin_ns=begin, end_ns=end, private_inode=1,
                                psched="000003e8 00000040 000f4240 3b9aca00",
                                effective_delay_ns=100000, drops=0, bytes=0, packets=0),
                   "invalid simulated network sample")
        else:
            netns._check_sample(sample, setup["private_inode"], PORTS[:3],
                                netns._psched(setup["initial"]["psched"]))
        if prior is not None:
            need(prior["end_ns"] <= begin and end - prior["end_ns"] < MAX_MONITOR_GAP_NS
                 and sample["effective_delay_ns"] == prior["effective_delay_ns"]
                 and all(sample[k] >= prior[k] for k in netns.COUNTERS), "watch gap or network drift")
        prior = sample
        samples.append(sample)
        free_samples.append(min(free))
    need(samples and samples[0]["end_ns"] <= bounds[0][0], "watch began after the first barrier")
    final = bounds[-1][1]
    need(any(0 <= final - s["end_ns"] < MAX_MONITOR_GAP_NS for s in samples),
         "watch does not cover the final counter check")
    if not simulated:
        idle = [idle_window(source)]
        windows = idle + [(row["clock_start_ns"], row["clock_start_ns"] + row["drained_elapsed_ns"])
                          for row in cells.values()]
        for proof, ranges, before in ((idle_network, idle, bounds[1][0]), (network, windows, bounds[-1][0])):
            size = uint(proof["samples"], "network proof prefix")
            need(0 < size <= len(samples) and samples[size - 1]["end_ns"] <= before,
                 "network proof has a foreign watch prefix")
            _exact(proof, netns.verify(setup, samples[:size], ranges, PORTS[:3]), "network proof mismatch")
        need(idle_network["samples"] <= network["samples"], "network proofs are out of order")
    return min(free for sample, free in zip(samples, free_samples, strict=True)
               if sample["end_ns"] <= bounds[-2][1])


def verify_position(directory, destination, profile):
    """Recompute a completed position from retained files and the independent profile."""
    try:
        return _verify_position(Path(directory).absolute(), Path(destination).absolute(), profile)
    except (AttributeError, IndexError, KeyError, TypeError) as error:
        raise ValueError(f"malformed V2 position evidence: {error}") from error


def _verify_position(directory, destination, profile):
    _plain_directory(directory)
    _exact(profile, registration(profile, profile["position"], scout=is_scout(profile)), "invalid registered comparison")
    _exact(_json(directory, "owner-comparison.json"), profile, "owner comparison mismatch")
    original, source = directory / "run", directory / "public"
    _plain_directory(source)
    grid = _json(source, "grid.json")
    pids = [uint(member["pid"], "member PID") for member in grid["members"]]
    need(len(pids) == len(set(pids)) == 3 and all(0 < pid < 2**32 for pid in pids), "invalid member set")
    receipt = _ended(directory, profile, pids)
    for marker in (original / "stop", original / "private/s2/stop"):
        need(not marker.exists() and not marker.is_symlink(), "V2 stop marker exists")
    reserve = uint(receipt["reserve_min_bytes"], "receipt reserve")
    need(reserve >= RESERVE, "receipt reserve below 64 MiB")
    manifest = _manifest(directory, original, source, destination, profile)
    idle = allow_preload(source, profile["registration_sha256"])
    _exact(_json(directory, "idle.json"), idle, "idle receipt mismatch")
    idle_network = _json(directory, "idle-network.json")
    network = _json(directory, "network.json")
    simulated = network.get("simulated") is True
    isolated = None
    if simulated:
        expected = {"simulated": True}
        if network.get("isolated") is True:
            expected["isolated"] = True
            isolated = _json(directory, "isolation.json")
            need(type(isolated) is dict, "missing isolated receipt")
        _exact(network, dict(expected, windows=4), "invalid simulated network receipt")
        _exact(idle_network, dict(expected, windows=1), "invalid simulated idle network receipt")
        setup = directory / "network-setup.json"
        need(not setup.exists() and not setup.is_symlink(), "unexpected simulated network setup")
    if isolated is None:
        need(not (directory / "isolation.json").exists(), "unexpected isolated receipt")
    _placement(directory, grid, pids, simulated and isolated is None)
    if isolated is not None:
        from rv7_p3_adapter import verify_observations
        worker = list(_journal(directory, "owner.jsonl"))[5]["pid"]
        verify_observations(isolated, profile, grid, worker, _json(directory, "placement.json"))
    stream, events = _stream(directory, grid, profile, pids)
    early_starts, bounds = _barriers(directory, grid, profile["mode"], events, simulated, profile)
    witness = stream.observation(source, TIMER, reserve, 0, manifest)
    issued = check_issues(source, witness, *check_bounds(source, grid), comparison=profile)
    need(issued == sum(count_for(label, profile) for label in LOADS) and witness.active == 0, "incomplete V2 issue or drain")
    digest = manifest_digest(manifest)
    phases = [dict(label=p.label, first_put_ns=p.preload_start_ns, last_put_ns=p.preload_end_ns,
                   first_id=0, last_id=len(p.issued) - 1, count=len(p.issued)) for p in witness.phases]
    _exact(receipt, dict(run_id=profile["run_id"], registration_sha256=profile["registration_sha256"],
                         member_pids=pids, files=len(manifest), issued=issued, terminal=issued, active=0,
                         closed_ns=witness.closed_ns, drained_ns=witness.drained_ns, reserve_min_bytes=reserve,
                         foreign_issues=0, manifest=manifest, manifest_sha256=digest, phases=phases,
                         release_eligible=False, comparison=profile), "V2 export receipt mismatch")
    cells = check_cells(source, idle["last_bounds_ns"][1], profile)
    need(sum(c["terminal"] for c in cells.values()) == issued, "V2 terminal count differs from replay")
    need(reserve <= _watch(directory, source, idle_network, network, simulated, bounds, cells, isolated),
         "receipt reserve exceeds the observed minimum")
    return dict(cells=cells, early_starts=early_starts, manifest_sha256=digest, simulated=simulated)
