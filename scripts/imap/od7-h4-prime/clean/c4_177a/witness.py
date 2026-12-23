"""Supplemental §177a model checks. Operates on existing loopback files, read-only."""

import argparse
from itertools import permutations
import json
from pathlib import Path

from c4_177 import matrix
from c4_177.check_block import check_s2

MIB = 1 << 20
FLOOR = 64 * MIB
ONE_WAY_NS = 99_968
PHASES = ("warmup", "measurement")
LAYOUT = dict(reactors=[1, 2, 3], reserved_pacer=4, background=[0, 5, 6, 7])
DEFAULT_COMPONENTS = dict(journal=256 * MIB, export=1536 * MIB, scratch=512 * MIB,
                          drain=64 * MIB)
need = matrix.need


def read(path):
    raw = path.read_bytes()
    return json.loads(raw), matrix.digest(raw)


def natural(value, minimum=0):
    return type(value) is int and value >= minimum


def same(actual, expected, reason):
    need(matrix.json_bytes(actual) == matrix.json_bytes(expected), reason)


def source_windows(row, source):
    need(row in matrix.roster(), "unknown C4 position")
    source = Path(source)
    need(source.name == row.attempt_id, "source path belongs to another position")
    phases = []
    baseline = None
    for i, arm in enumerate(row.order):
        block = source / "evidence" / f"block-{i:03d}"
        local, _ = read(block / "local.json")
        need(local["local_loopback"] is True and local["network"] == "loopback"
             and local["grid_verified"] is local["netem"] is local["qualification"] is False
             and (local["position"], local["block_index"], local["order"], local["policy"],
                  local["payload_bytes"], local["map_sha256"]) ==
             (row.attempt_id, i, row.order, row.policy, row.payload_bytes, matrix.MAP),
             "source does not match local C4 position")
        admission, admission_sha = read(block / "s2-admission.json")
        final, final_sha = read(block / "s2-final.json")
        processes = check_s2(admission)
        need(admission == final, "S2 identity changed inside block")
        if baseline is None:
            baseline = admission
        need(admission == baseline, "S2 identity changed between blocks")
        members = admission["Ok"]["roster"]["members"]
        for phase in PHASES:
            raw, phase_sha = read(block / f"{phase}.json")
            count = row.warmup_operations if phase == "warmup" else row.operations_per_block
            need(raw["passed"] is True and raw["phase"]["planned"] == count
                 and len(raw["phase"]["attempts"]) == count, "incomplete source phase")
            start = raw["clock"]["start_mono_ns"]
            window = raw["window_end_ns"]
            elapsed = raw["phase"]["elapsed_ns"]
            need(natural(start, 1) and natural(window, 2) and natural(elapsed, window)
                 and (not phases or phases[-1]["drained_ns"] <= start), "invalid source phase bounds")
            phases.append(dict(block=i, arm=arm, phase=phase, start_ns=start,
                               end_ns=start + window, drained_ns=start + elapsed, count=count,
                               sha256=phase_sha, admission_sha256=admission_sha, final_sha256=final_sha))
    identity = dict(attempt_id=row.attempt_id, map_sha256=matrix.MAP, s2_pins=matrix.verify_s2(),
                    s2_nonce=baseline["Ok"]["roster"]["id"], processes=processes, members=members,
                    phases=phases)
    return identity, phases


def budget(components, volumes):
    need(set(components) == set(DEFAULT_COMPONENTS) and
         all(natural(components[k], v) for k, v in DEFAULT_COMPONENTS.items()),
         "invalid space components")
    need(set(volumes) == set(components) and all(isinstance(v, str) and v for v in volumes.values()),
         "missing volume assignment")
    required = {volume: FLOOR for volume in sorted(set(volumes.values()))}
    for component, size in components.items():
        required[volumes[component]] += size
    return dict(components=components, volumes=volumes, floors_bytes=FLOOR,
                required_by_volume=required, required_bytes=max(required.values()))


def storage_intervals(phases):
    yield "pre_issue", phases[0]["start_ns"] - 1, phases[0]["start_ns"]
    for index, phase in enumerate(phases):
        label = f"{phase['block']}:{phase['phase']}"
        yield label, phase["start_ns"], phase["drained_ns"]
        if index + 1 < len(phases):
            yield f"{label}:transition", phase["drained_ns"], phases[index + 1]["start_ns"]


def direction_config():
    return [dict(source=a, destination=b, delay_ns=ONE_WAY_NS) for a, b in permutations(range(3), 2)]


def phase_placement(phase, identity):
    # Role attestations are simulated for testing. S2 process incarnations come from the source.
    members = identity["members"]
    return dict(block=phase["block"], phase=phase["phase"],
                sample_start_ns=phase["start_ns"], sample_end_ns=phase["drained_ns"],
                reactor_threads=[dict(pid=m["pid"], process_start_ticks=m["start"], cpus=[cpu])
                                 for m, cpu in zip(members, LAYOUT["reactors"])],
                idle_reserved_cpus=[LAYOUT["reserved_pacer"]], background_cpus=LAYOUT["background"][:])


def make_model(row, source: Path):
    identity, phases = source_windows(row, source)
    footprint = budget(dict(DEFAULT_COMPONENTS), dict.fromkeys(DEFAULT_COMPONENTS, "model-shared-volume"))
    namespace = dict(kind="private_netns", private_inode=2, host_inode=1, interfaces=["lo"],
                     host_qdisc_unchanged=True)
    directions = direction_config()
    windows = []
    for phase in phases:
        if phase["phase"] != "measurement":
            continue
        base = 100 * phase["block"]
        windows.append(dict(block=phase["block"], private_inode=namespace["private_inode"],
                            before_ns=phase["start_ns"] + 1, after_ns=phase["end_ns"] - 1,
                            before=dict(packets=base, bytes=97 * base, drops=0),
                            after=dict(packets=base + 10, bytes=97 * (base + 10), drops=0),
                            directions=directions))
    observed = [dict(interval=label, start_ns=start, end_ns=end, volume=volume, free_bytes=required)
                for label, start, end in storage_intervals(phases)
                for volume, required in footprint["required_by_volume"].items()]
    return dict(schema=1, model_only=True, source_scope="local_loopback", qualification=False,
                stand_issue_allowed=False, identity=identity,
                placement=[phase_placement(phase, identity) for phase in phases],
                network=dict(namespace=namespace, directions=directions, effective_rtt_ns=2 * ONE_WAY_NS,
                             windows=windows, r9_measurement=False),
                storage=dict(budget=footprint, observed=observed))


def check_network(network, phases):
    namespace = network["namespace"]
    need(namespace["kind"] == "private_netns" and namespace["interfaces"] == ["lo"]
         and namespace["host_qdisc_unchanged"] is True and natural(namespace["private_inode"], 1)
         and natural(namespace["host_inode"], 1) and namespace["host_inode"] != namespace["private_inode"],
         "private network namespace missing or invalid")
    expected = direction_config()
    same(network["directions"], expected, "six directed netem delays required")
    need(type(network["effective_rtt_ns"]) is int and network["effective_rtt_ns"] == 2 * ONE_WAY_NS
         and network["r9_measurement"] is False,
         "wrong effective nominal RTT or fabricated R9 measurement")
    windows = network["windows"]
    measurements = [p for p in phases if p["phase"] == "measurement"]
    need(len(windows) == len(measurements), "measurement window lacks active traffic witness")
    previous = dict(packets=0, bytes=0)
    for window, phase in zip(windows, measurements):
        lo, hi = window["before_ns"], window["after_ns"]
        need(type(window["block"]) is int and window["block"] == phase["block"]
             and type(window["private_inode"]) is int and window["private_inode"] == namespace["private_inode"]
             and natural(lo) and natural(hi) and phase["start_ns"] <= lo < hi <= phase["end_ns"],
             "traffic counters must be compared inside the same measurement window")
        same(window["directions"], expected, "directed filters changed in measurement window")
        a, b = window["before"], window["after"]
        need(all(natural(a[key]) and natural(b[key]) and previous[key] <= a[key] < b[key]
                 for key in previous) and natural(a["drops"]) and natural(b["drops"])
             and a["drops"] == b["drops"] == 0, "no packet/byte advancement or traffic counter loss")
        previous = {key: b[key] for key in previous}


def check_storage(storage, phases):
    footprint = storage["budget"]
    same(footprint, budget(footprint["components"], footprint["volumes"]), "incorrect grouped volume budget")
    required = footprint["required_by_volume"]
    intervals = [(label, start, end, volume) for label, start, end in storage_intervals(phases)
                 for volume in required]
    observed = storage["observed"]
    need(len(observed) == len(intervals), "space coverage gap before issue or during drain")
    for record, (label, start, end, volume) in zip(observed, intervals):
        need((record["interval"], record["start_ns"], record["end_ns"], record["volume"]) ==
             (label, start, end, volume), "space coverage gap before issue or during drain")
        need(natural(record["free_bytes"], required[volume]),
             f"{label}: space below forecast, drain reserve and 64 MiB floor")


def verify(row, source: Path, model: dict):
    try:
        need(type(model["schema"]) is int and model["schema"] == 1 and model["model_only"] is True
             and model["source_scope"] == "local_loopback" and model["qualification"] is False
             and model["stand_issue_allowed"] is False, "supplemental witness must remain model only")
        identity, phases = source_windows(row, source)
        same(model["identity"], identity, "source or S2 identity differs")
        same(model["placement"], [phase_placement(p, identity) for p in phases],
             "CPU placement, incarnation or interval differs")
        check_network(model["network"], phases)
        check_storage(model["storage"], phases)
    except (OSError, KeyError, TypeError, IndexError) as error:
        raise ValueError(f"incomplete supplemental witness: {error}") from error
    return dict(passed=True, model_only=True, qualification=False, stand_issue_allowed=False,
                source_scope="local_loopback", attempt_id=row.attempt_id, s2_identity=True,
                r9_measurement=False, placement_intervals=len(phases), network_windows=len(row.order),
                space_intervals=len(model["storage"]["observed"]))


def calibration_inventory(root, row):
    source = root / row.attempt_id
    _, phases = source_windows(row, source)
    confirmed, digest = read(source / "confirmed.json")
    sums, reserve, closed = (source / n for n in ("SHA256SUMS", "reserved.json", "evidence/closed.json"))
    need(confirmed["attempt"] == row.attempt_id and natural(confirmed["exit_code"])
         and confirmed["exit_code"] == 0 and
         all(confirmed[key] == matrix.digest(path.read_bytes())
             for key, path in (("evidence", sums), ("reservation", reserve), ("closed", closed))),
         "source calibration is not confirmed")
    files = [p for p in source.rglob("*") if p.is_file()]
    manifest = [matrix.digest(p.read_bytes()) + "  " + p.relative_to(source).as_posix()
                for p in files if p not in (sums, reserve, source / "confirmed.json")]
    need(sorted(manifest) == sorted(sums.read_text(encoding="utf-8").splitlines()),
         "short calibration evidence inventory or SHA-256 differs")
    inventory = {p.relative_to(source).as_posix(): p.stat().st_size for p in sorted(files)}
    journal_bytes = sum(size for name, size in inventory.items()
                        if name.startswith("s2/") or "/" not in name)
    capture_bytes = sum(size for name, size in inventory.items() if name.startswith("evidence/"))
    need(journal_bytes > 0 and capture_bytes > 0 and journal_bytes + capture_bytes == sum(inventory.values()),
         "unclassified calibration files")
    return dict(attempt_id=row.attempt_id, confirmed_sha256=digest, inventory_bytes=inventory,
                journal_bytes=journal_bytes, capture_bytes=capture_bytes,
                measured_gets=len(row.order) * row.operations_per_block,
                all_gets=sum(p["count"] for p in phases),
                active_elapsed_ns=sum(p["drained_ns"] - p["start_ns"] for p in phases),
                span_ns=phases[-1]["drained_ns"] - phases[0]["start_ns"],
                total_drain_ns=sum(p["drained_ns"] - p["end_ns"] for p in phases),
                max_phase_drain_ns=max(p["drained_ns"] - p["end_ns"] for p in phases))


def round_mib(size):
    return ((size + MIB - 1) // MIB) * MIB


def forecast(root, volumes=None):
    """Project from exactly four archived short runs. Temporary bytes are an allowance."""
    rows = matrix.roster()
    short = [calibration_inventory(Path(root), row) for row in rows[:4]]
    full = rows[4:]
    short_gets, short_all = short[0]["measured_gets"], short[0]["all_gets"]
    full_gets = len(full[0].order) * full[0].operations_per_block
    full_all = len(full[0].order) * (full[0].operations_per_block + full[0].warmup_operations)
    factor, remainder = divmod(full_gets, short_gets)
    need(remainder == 0 and factor * short_all >= full_all, "projection does not cover workload growth")
    journal = factor * max(s["journal_bytes"] for s in short)
    capture = factor * max(s["capture_bytes"] for s in short)
    components = dict(
        journal=max(DEFAULT_COMPONENTS["journal"], round_mib(4 * journal)),
        export=max(DEFAULT_COMPONENTS["export"], round_mib(6 * (capture + journal))),
        scratch=max(DEFAULT_COMPONENTS["scratch"], round_mib(2 * (capture + journal))),
        drain=max(DEFAULT_COMPONENTS["drain"], round_mib(2 * capture)),
    )
    if volumes is None:
        volumes = dict.fromkeys(components, "shared")
    per_position = budget(components, volumes)
    # Keep every position's primary evidence, including failures. Only one
    # position can use the staging and drain allowance at a time.
    series = components | {k: len(full) * components[k] for k in ("journal", "export")}
    return dict(scope="projection_from_local_loopback_archive", stand_admission=False,
                allocated_peak_measured=False, short_attempts=short, full_positions=len(full),
                factor=factor, short_measured_gets=short_gets, full_measured_gets=full_gets,
                short_all_gets=short_all, full_all_gets=full_all,
                projected_full_span_ns=factor * max(s["span_ns"] for s in short),
                projected_full_active_elapsed_ns=factor * max(s["active_elapsed_ns"] for s in short),
                projected_max_phase_drain_ns=factor * max(s["max_phase_drain_ns"] for s in short),
                projected_total_drain_ns=factor * max(s["total_drain_ns"] for s in short),
                assumptions=dict(journal="4 projected copies, with a 256 MiB minimum",
                                 export="6 projected uncompressed captures with journals, minimum 1536 MiB",
                                 scratch="2 projected uncompressed captures with journals, minimum 512 MiB",
                                 drain="2 projected uncompressed captures, minimum 64 MiB",
                                 floors="64 MiB of protected free space once per volume",
                                 retained="8 full positions retained, including any failed capture",
                                 basis="maximum across four archived short positions, times 24"),
                per_position=per_position, retained_series=budget(series, volumes))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="directory containing all four short positions")
    parser.add_argument("result", type=Path, help="new file outside the source directory")
    args = parser.parse_args()
    source, result = args.source.resolve(), args.result.resolve()
    need(result != source and source not in result.parents, "output overlaps source evidence")
    matrix.save(result, forecast(source))


if __name__ == "__main__":
    main()
