"""Deterministic §188 controls with full sample counts and known percentiles."""

import argparse
import gzip
import json
from hashlib import sha256
from pathlib import Path

from i5_cells import CANONICAL, FRACTIONS
from i5_common import (
    ACTIVE_LIMIT, LOADS, MIN_SAMPLES, PARTITIONS, RESERVE, SECOND, SIZES, json_bytes,
)
from i5_native import keys_for, plan_slots, profile_for
from i5_pair import WARMUP, WINDOW

N = MIN_SAMPLES
LABELS = tuple(f"{size}-{load}" for size in SIZES for load in LOADS)
MARGINS = dict(zip(LABELS, (1, 0, -1, -1, 0, 1)))
BIND_FIELDS = ("registration_id", "roster_sha256", "build_sha256", "host_id", "network_us")
MEMBERS = [dict(node_id=f"node-{index}", generation=20 + index) for index in range(3)]
PLACEMENT = dict(members=MEMBERS, leader=dict(node_id="node-0", term=9, epoch=10),
                 primary=[index % 3 for index in range(PARTITIONS)])


def mark(name):
    return sha256(f"od7-i5-synthetic:{name}".encode()).hexdigest()


def registration():
    backup = [(primary + 1) % 3 for primary in PLACEMENT["primary"]]
    ports = list(range(18000, 18012))
    roster = json.dumps(dict(placement=PLACEMENT, backup=backup, ports=ports), sort_keys=True,
                        separators=(",", ":"), ensure_ascii=False).encode()
    return dict(schema_version=1, registration_id=mark("registration"), build_sha256=mark("build"),
                host_id=mark("host"), roster_sha256=sha256(roster).hexdigest(),
                scope="synthetic", network_us=200, route="owner", operation="get", seed=75007,
                platform="linux", candidate="E", max_read_wait_ms=500,
                samples_per_cell=N, key_distribution="uniform_partitions", release_eligible=False,
                topology=dict(members=3, replication_factor=2, write_quorum=2, routing="server_side_proxy"),
                placement=PLACEMENT, r11=dict(backup=backup, ports=ports),
                s2=dict(evidence_sha256=mark("s2"), connections=[
                    dict(slot=i, sdk_generation=75001 + i, socket_witness=True, **member)
                    for i, member in enumerate(MEMBERS)]),
                controls=dict(adr_0024=True, hc2_ordering=True, mutation_barriers=True))


def _attempts(slots, start, duration, count, level, target, rate):
    rows, releases, reaps, events = [], [], [], []
    previous_done = 0
    for slot in slots:
        ident = slot["id"]
        if rate is not None:
            planned = round(ident * SECOND / rate)
        elif level == 1 or target is not None:
            planned = previous_done
        else:
            planned = ident * duration // count
        reply_latency = (duration // count - 5) if target is None else (
            target + (-10 if ident < 9899 else 0 if ident == 9899 else 20))
        done = planned + reply_latency + 5
        row = dict(id=ident, scheduled_ns=planned, released_ns=planned + 20,
                   permit_ns=planned + 25, owner_slot=slot["owner"], endpoint_slot=slot["endpoint"],
                   primary=dict(start_ns=planned + 30, reply_ns=done - 5, issue=None),
                   done_ns=done, issue=None, restore=None)
        release = dict(id=ident, decision_ns=planned, wake_kind="closed", wake_ns=None)
        if rate is not None:
            release.update(decision_ns=max(0, planned - 10), wake_kind="slept",
                           wake_ns=planned + 3, producer_release_ns=planned + 4,
                           ticket_receive_ns=planned + 10, deadline_mono_ns=start + planned,
                           decision_mono_ns=start + planned - 10, wake_mono_ns=start + planned + 3,
                           producer_release_mono_ns=start + planned + 4)
        reap = dict(id=ident, reaped_ns=done)
        events.extend(((row["released_ns"], 1, release), (done, 0, reap)))
        rows.append(row)
        releases.append(release)
        reaps.append(reap)
        previous_done = done
    depth, peak = 0, 0
    for sequence, (_, release, event) in enumerate(sorted(events, key=lambda ev: ev[:2])):
        event["sequence"] = sequence
        depth += 1 if release else -1
        peak = max(peak, depth)
    reaps.sort(key=lambda event: event["sequence"])
    return rows, releases, reaps, peak


def phase_artifacts(reg, size, label, origin, *, rate=None, target=None, level=1, duration=None, count=N):
    profile = profile_for(reg, size)
    plan = dict(family="read", route="owner", payload_bytes=size, seed=reg["seed"], phase=label,
                placement=reg["placement"], keys=keys_for(size, label),
                slots=list(plan_slots(reg["placement"]["primary"], count)))
    plan_hash = sha256(json_bytes(plan)).hexdigest()
    rows, releases, reaps, peak = _attempts(plan["slots"], origin, duration, count, level, target, rate)
    elapsed = duration if duration is not None else max(row["done_ns"] for row in rows) + 10
    window = rows[-1]["released_ns"] + 1
    lead = 0 if rate is None else 20_000_000
    timer = None if rate is None else dict(
        ticket_capacity=100, producer_terminal="completed", error=None,
        thread=dict(tid=197, affinity=[8], entered_mono_ns=origin - lead + 100,
                    stopped_mono_ns=origin + window),
    )
    measurement = dict(clock=dict(start_mono_ns=origin, bridge_before_ns=origin - lead - 1,
                                  bridge_after_ns=origin - lead + 1, start_lead_ns=lead),
                       timer=timer, stop_reason=None,
                       ledger=dict(planned=count, elapsed_ns=elapsed, first_failure_id=None,
                                   attempts=rows, peak_active=peak),
                       dispatch=dict(releases=releases, reaps=reaps, window_end_ns=window,
                                     active_at_window_end=sum(row["done_ns"] > window for row in rows)))
    phase = dict(schema_version=1, profile=profile, plan_sha256=plan_hash,
                 mode="closed" if rate is None else "linux_absolute",
                 offered_ops_per_sec=rate, in_flight_limit=level, measurement=measurement)
    return dict(plan=plan, phase=phase, admission=dict(profile=profile, plan_sha256=plan_hash,
                placement=reg["placement"], preload_operations=PARTITIONS),
                **{"placement-after": reg["placement"]})


def _d1(size):
    return 80_000 if size == 128 else 120_000


def _r9(binding, label, index):
    window_start = (100 + 100 * index) * SECOND
    p99 = 200_000 if label == "idle" else 620_000 + index
    return dict(registration_id=binding["registration_id"], build_sha256=binding["build_sha256"],
                roster_sha256=binding["roster_sha256"], network_us=200, profile=label,
                run=index + 1, state="idle" if label == "idle" else "under_load",
                n=10002, rank=9902, p50_ns=185_000, p99_ns=p99,
                by_direction_ns=[p99 - 3, p99 - 2, p99 - 1, p99, p99 + 1, p99 + 2],
                complete=True, member_rtt_qualified=False, scope="local_control",
                evidence_sha256=mark(label), window_start_ns=window_start,
                window_end_ns=window_start + WINDOW, probe_first_ns=window_start + 2_500_000_000,
                probe_last_ns=window_start + 27_503_000_000)


def _background(binding, label, r9, rate=None):
    def run(start, probes):
        out = []
        end = start + WINDOW
        now = start - WARMUP
        ident = 0
        while now < end:
            done = now + (SECOND // 1000 if rate is None else 10_000)
            out.append([ident, now, now + 1, now + 2, done, "ok"])
            ident += 1
            now = done if rate is None else start - WARMUP + round(ident * SECOND / rate)
        return dict(window=[start, end], probe=probes, attempts=out)
    return dict(**binding, profile=label, r9_run=r9["run"], r9_evidence_sha256=r9["evidence_sha256"],
                state_integrity=True, evidence_sha256=mark(f"pair-{label}"),
                control=run(r9["window_start_ns"] - 40 * SECOND, False),
                with_probe=run(r9["window_start_ns"], True))


def items():
    reg = registration()
    binding = {key: reg[key] for key in BIND_FIELDS}
    yield "registration.json", reg
    yield "i5-native/diagnostic.json", dict(schema_version=1, run_id=reg["registration_id"],
        emulated_rtt_us=200, output_kind="i5_diagnostic", release_eligible=False, failure=None)
    yield "journal.json", dict(**binding, journal="persistent", tmpfs=False,
        flush="per_certified_mutation", mounted_during_all_windows=True,
        reserve_observed_all_windows=True, filesystem="ext4", free_min_bytes=RESERVE,
        journal_dir="/synthetic/journal", device_id="synthetic-volume", evidence_sha256=mark("journal"),
        fsync=dict(probe_version=1, dir="/synthetic/journal", device_id="synthetic-volume", complete=True,
                   samples=N, payload_bytes=4096, method="sequential_write_then_File::sync_data",
                   separate_probe_file=True, p99_ns=290_000, evidence_sha256=mark("fsync")))
    yield "write-128-saturation.json", dict(**binding, operation="write", payload_bytes=128,
        route="owner", fresh=True, complete=True, completed=N, elapsed_ns=10 * SECOND,
        evidence_sha256=mark("write-saturation"))
    yield "r9/idle.json", _r9(binding, "idle", 0)
    canon = _r9(binding, CANONICAL, 1)
    yield f"r9/{CANONICAL}.json", canon
    yield f"background/{CANONICAL}.json", _background(binding, CANONICAL, canon, 500)
    for size_index, size in enumerate(SIZES):
        winner = 1000 if size == 128 else 500
        durations = (20 * SECOND, 10 * SECOND, 10 * SECOND) if size == 128 else (
                     21 * SECOND, 20 * SECOND, 20 * SECOND)
        origin = (1300 + size_index * 1000) * SECOND
        for index, (workers, duration) in enumerate(zip((1, 2, 4), durations)):
            label = f"saturation-{workers}"
            prefix = f"i5-native/{size}-{label}"
            phase = phase_artifacts(reg, size, label, origin, level=workers, duration=duration)
            for name, value in phase.items():
                yield f"{prefix}/{name}.json", value
            elapsed = index * 30 * SECOND
            yield f"{prefix}/level.json", dict(workers=workers, started_ns=elapsed,
                ended_ns=elapsed + duration + 1, service_elapsed_ns=duration, planned=N, released=N,
                admitted=N, completed=N, failures=0, peak_active=phase["phase"]["measurement"]["ledger"][
                    "peak_active"], ops_per_sec=N * SECOND / duration,
                decision="below_gain" if workers == 4 else "continue")
            origin += 30 * SECOND
        yield f"i5-native/{size}-saturation.json", dict(profile=profile_for(reg, size),
                                                        ops_per_sec=winner, workers=2)
        for offset, load in enumerate(LOADS):
            key = f"{size}-{load}"
            rate = int(winner * FRACTIONS[load]) if load != "inflight_1" else None
            target = _d1(size) + 2 * 200_000 + 300_000 - MARGINS[key]
            phase = phase_artifacts(reg, size, load, origin, rate=rate, target=target,
                                    level=ACTIVE_LIMIT if rate is not None else 1)
            for name, value in phase.items():
                yield f"i5-native/{key}/{name}.json", value
            origin += 40 * SECOND
            d1 = _d1(size)
            yield f"d1/{key}.json", dict(**binding, payload_bytes=size, load=load, operation="get",
                backend="LocalClientDataBackend", dispatch="static", method_release="0.74", paired=True,
                durations_ns=[d1 - 100] * 9899 + [d1] + [d1 + 100] * 100, p99_ns=d1,
                evidence_sha256=mark(f"d1-{key}"))
            profile = f"read-{key}"
            loaded = _r9(binding, profile, size_index * 3 + offset + 2)
            yield f"r9/{profile}.json", loaded
            yield f"background/{profile}.json", _background(binding, profile, loaded, rate)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--negative", action="store_true", help="omit an R9 window and duplicate a GET ID")
    args = parser.parse_args()
    args.directory.mkdir(parents=True, exist_ok=False)
    for name, value in items():
        if args.negative:
            if name == "r9/read-4096-util_80.json":
                continue
            if name == "i5-native/128-util_80/phase.json":
                value["measurement"]["ledger"]["attempts"][99]["id"] = 98
        file = args.directory / (name + ".gz")
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(gzip.compress(json_bytes(value), compresslevel=3, mtime=0))


if __name__ == "__main__":
    main()
