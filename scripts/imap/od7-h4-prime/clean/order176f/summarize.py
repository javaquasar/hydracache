"""Replay the two closed S2 calibrations and publish aggregate data without contacting a stand."""
import argparse
import csv
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from order176e import stops
from order176f import independent as check

SHA = (
    "4d12536deb2d30c08f3f3f083f98edb380a9c8a05a0dc6b7a8113c225163eb8c",
    "85314745d9ffd3ef4f830317b3e66c1569befd2d904849031d95b618d574efba",
)
LABELS = ("original", "cap4")
ROLES = ("F0", "F1", "L2")
need, read, sha = check.require, check.read, check.sha


def table(folder, name, rows):
    with (folder / (name + ".csv")).open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def quantify(rows, arm, variant):
    for role in ("all", *ROLES):
        population = [r for r in rows if role in ("all", r["role"])]
        for clock in ("schedule", "sdk"):
            samples = sorted(r[clock] for r in population)
            n = len(samples)
            rank = (99*n + 99)//100
            yield dict(variant=variant, arm=arm, role=role, clock=clock, count=n, rank=rank,
                       p99_ns=samples[rank-1], at_least_1200000_ns=sum(x >= 1200000 for x in samples))


def cpu_times(file):
    doc = read(file)
    need(doc["passed"] and doc["issue"] is None, "CPU admission failed")
    def samples(key):
        phase = doc["boundaries"][key]
        return [v["Ok"] for v in [*phase["reactors"], phase["timer"]]]
    times = {}
    for i, (a, b) in enumerate(zip(samples("before"), samples("after"), strict=True)):
        need(all(a[k] == b[k] for k in ("tid", "start_ticks", "pid", "affinity"))
             and a["affinity"] == str(i+1), "CPU identity or placement differs")
        delta = b["schedstat"]["runtime_ns"] - a["schedstat"]["runtime_ns"]
        need(delta >= 0, "negative CPU delta")
        times[("F0", "F1", "L2", "timer")[i]+"_cpu_ns"] = delta
    return times


def replay(section, output):
    phase = section / "order176e-176f-cal"
    closed = [section / "tester" / (label+"-closed-01.json") for label in LABELS]
    names = (check.ORIGINAL, check.CAP4)
    need({p.stem for p in (section / "issued").iterdir()} == set(names) and
         {p.name for p in (phase / "attempts").iterdir()} == set(names), "stage size changed")
    verified, phases, ranks, positions, workload, receipts = [], [], [], [], [], []
    for i, (label, name) in enumerate(zip(LABELS, names)):
        folder = phase / "attempts" / name
        dev = section / "developer" / name
        control = read(dev / "closed.json")
        data = folder / "archive/data"
        raw = data / "evidence"
        prior = {} if not i else dict(prior_file=closed[0], prior_sha256=SHA[0])
        rec = check.attempt(phase, name, dev / "pin.json", section / "rust01/export", **prior)
        need(rec == check.accepted_report(closed[i], SHA[i]) and rec["can_advance"] and
             control["independent_report_sha256"] == SHA[i] and not control["cpu_failed_windows"],
             "independent replay differs")
        need(all(rec[k] == control[k] for k in ("p99_ns", "denominator", "elapsed_ns", "drain_ns", "s2_id")),
             "native and independent readings differ")
        verified.append(control)
        transfer = read(folder / "archive/verified-transfer.json")
        order = read(raw / "order176b.json")
        assignment = order["mapping"]["original_by_ordinal"]
        inverse = order["mapping"]["ordinal_by_original"]
        need(sorted(assignment) == list(range(1024)) and
             all(inverse[v] == j for j, v in enumerate(assignment)), "incomplete inverse")
        workload.append(order)
        moved = sum(j != x for j, x in enumerate(assignment))
        per_arm = {"A": [], "B": []}
        for window, cover in zip(rec["phases"], rec["storage_coverage"], strict=True):
            block, kind, arm = window["block"], window["phase"], window["arm"]
            part = read(raw / f"block-{block:03}.json")
            need(arm == part["arm"] and (block, kind) == (cover["block"], cover["phase"]), "phase mapping")
            attempts = sorted(part[kind]["phase"]["attempts"], key=lambda a: a["primary"]["start_ns"])
            need(len(attempts) == window["planned"] == window["complete"], "partial phase")
            previous, length, longest, late = None, 0, 0, [0, 0, 0]
            for a in attempts:
                slot = a["owner_slot"]
                length = length + 1 if slot == previous else 1
                previous = slot
                if slot in (0, 1):
                    longest = max(longest, length)
                if length >= 5:
                    late[slot] += 1
                if kind == "measurement":
                    end = a["primary"]["reply_ns"]
                    per_arm[arm].append(dict(role=ROLES[slot], schedule=end-a["scheduled_ns"],
                                             sdk=end-a["primary"]["start_ns"]))
            need(late == window["sdk_five_plus_by_owner"] and window["sdk_ties"] == 0,
                 "unexpected SDK order")
            phases.append(dict(variant=label, block=block, arm=arm, phase=kind, completed=len(attempts),
                               rate_per_s=f'{window["actual_rate_per_second"]:.6f}', peak_inflight=window["peak"],
                               drain_ns=window["drain_ns"], disk_samples=cover["samples"],
                               sdk_inversions=window["sdk_strict_inversions"], sdk_ties=window["sdk_ties"],
                               longest_follower_run=longest, fifth_or_later_follower=sum(late[:2]),
                               **cpu_times(raw / f"cpu-block-{block:03}-{kind}.json")))
        for arm, observed in per_arm.items():
            for record in quantify(observed, arm, label):
                role, clock = record["role"], record["clock"]
                need(record["count"] == rec["denominator"][arm][role] and
                     record["p99_ns"] == rec["p99_ns"][arm][role][clock], "rank check")
                ranks.append(record)
        positions.append(dict(variant=label, blocks=rec["blocks_attempted"], moved_ids_per_block=moved,
                              files=transfer["files_checked"], elapsed_ns=rec["elapsed_ns"], drain_ns=rec["drain_ns"],
                              **rec["peaks"], cpu_windows=control["cpu_windows"],
                              warnings=read(dev / "precheck.json")["witness"]["log_observations"]["warning_count"]))
        receipts.append(dict(variant=label, reference=rec["reference_sha256"], position_pin=rec["external_pin_sha256"],
                             archive=rec["archive_sha256"], export=rec["transfer_manifest_sha256"],
                             cleanup=rec["cleanup"]["receipt_sha256"], accepted=SHA[i]))
    need(workload[0]["plans"]["warmup_sha256"] == workload[1]["plans"]["warmup_sha256"]
         and all(workload[0]["mapping"][key] == workload[1]["mapping"][key]
                 for key in ("scheduled_ns", "warmup_scheduled_ns")), "warmup or schedule differs")
    expected = check.forecast(closed, SHA)
    native = stops.forecast(verified)
    need(expected == read(section / "tester/forecast-01.json") == read(section / "forecast-02.json")["forecast"]
         and native == {k: expected[k] for k in native} and all(expected["gates"].values()), "forecast mismatch")
    output.mkdir()
    table(output, "phases", phases)
    table(output, "ranks", ranks)
    table(output, "positions", positions)
    table(output, "receipts", receipts)
    check.json_write(output / "forecast.json", expected)
    print("verified", len(phases), "phases,", len(ranks), "ranks and", len(expected["gates"]), "forecast gates")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("section", type=Path)
    cli.add_argument("output", type=Path)
    replay(**vars(cli.parse_args()))
