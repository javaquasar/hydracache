"""Read sealed P positions and rerun their metrics from §184-format files."""

import argparse
import csv
from hashlib import sha256
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "local184"))
import p_export as native

reader = native.reader
fmt = sys.modules["p_format"]
ROOT = native.ROOT
BASE = native.BASE / "section-185/p"
PRIOR = native.BASE / "section-184/p/optimized-03/build-receipt.json"
DOC = ROOT / "docs/testing/imap/0.75/od7-local-184"
REGISTRY = DOC / "tables/positions.csv"
REGISTRY_PIN = "bd5e3892a080cbe858a9fee220af63b7e7bcbd3caf5c8f33172b5ac3d3cd2176"
BUILD_PIN = "fd43384100d73a2ea31a3445ba159a3024255edae515bbc4f17851a2ffb3a531"
FIXTURE_SCOPE = "offline_shape_fixture"
SOURCE_SHA = "728854a2fdb5ff438640acaa224902afb89e4f8935e5fbb1cb306ad1c09ce525"
SOURCES = ("evidence", "diag")
exact = native.exact
need = native.need
read = native.read
write = native.write
digest = native.digest


def specs():
    need(digest(REGISTRY) == REGISTRY_PIN, "changed §184 registration")
    need(digest(PRIOR) == BUILD_PIN, "changed §184 build receipt")
    build = native.optimized(PRIOR)
    with REGISTRY.open("r", encoding="utf-8", newline="") as stream:
        entries = [row for row in csv.DictReader(stream) if row["kind"] == "P"]
    plans = read(native.REGISTRATION)["positions"][:15]
    exact(len(entries), len(plans), "P roster")
    exact(len(plans), 15, "P roster cardinality")
    for entry, plan in zip(entries, plans, strict=True):
        exact(
            [entry[field] for field in ("position", "order", "policy", "stage", "generator", "value_bytes",
                                        "warmup", "measurement", "sensors", "authority")],
            [plan["key"], plan["order"], plan["policy"], plan["stage"], plan["generator"].lower(),
             "128", str(plan["warmups_per_block"]), str(plan["samples_per_block"]), "both_on_B", "False"],
            "different P position registration",
        )
        exact([entry["build"], entry["harness"], entry["daemon"]],
              [BUILD_PIN, build["files"]["hc2-daemon-process"], build["files"]["hydracache-server"]],
              "different optimized producer registration")
    return plans, entries, build


def source_files(folder):
    """Measure bytes as retained and reject aliases and non-regular entries."""
    need(folder.is_dir() and not folder.is_symlink(), "invalid position directory")
    items = {}
    for group in SOURCES:
        for path, state in native.manifest(folder / group).items():
            items[f"{group}/{path}"] = state
    return items


def verify_primary(folder, entry, build, fixture):
    receipt = folder / "position-input.json"
    sidecar = read(receipt)
    scope = FIXTURE_SCOPE if fixture else "native"
    need(sidecar["scope"] == scope, "position provenance mismatch")
    exact([sidecar["position"], sidecar["specification"], sidecar["build"], sidecar["registration"]],
          [entry["position"], entry["specification"], BUILD_PIN, REGISTRY_PIN], "position input binding")
    exact(sidecar["files"], source_files(folder), "native primary bytes differ from input index")
    raw_run = read(folder / "evidence/run.json")
    exact(raw_run["schema_version"], 2, "native run version")
    need(not {"position", "registration_sha256", "model"} & raw_run.keys(), "normalized or modeled run")
    native.check_evidence(folder / "evidence")
    producer = read(folder / "evidence/p-producer.json")
    if fixture:
        exact(producer["origin"], FIXTURE_SCOPE, "fixture producer origin")
    else:
        need("origin" not in producer, "fixture producer cannot validate as native")
        need(all(not member["node_id"].startswith("model-slot-") for member in raw_run["members"]),
             "model member cannot validate as native")
    native.exact_build_producer(folder / "evidence", build, False)
    return sidecar, digest(receipt)


def raw_coherence(folder, row, raw):
    """Bind the byte ranges at every open and close, including non-GET rows."""
    size = [0, 0, 0]
    epoch = 0
    open_orders = []
    for index, letter in enumerate(row["order"]):
        before, after = (read(folder / f"evidence/p-storage-{index:03d}-{edge}.json")
                         for edge in ("before", "after"))
        initial = before["sample"]["logical_bytes"]["raw_per_slot"]
        need(initial == size or (index == 0 and all(n in (None, 0) for n in initial)),
             "warmup or OFF changed TSV before the gate")
        if letter == "B":
            epoch += 1
            opened = read(folder / f"diag/h4-gate-{epoch:03d}.json")
            exact(opened["prior_total_file_bytes"], size, "pre-open byte boundary")
        epoch += 1
        closed = read(folder / f"diag/h4-gate-{epoch:03d}.json")
        sizes = [item["total_file_bytes"] for item in closed["receipts"]]
        exact(after["sample"]["logical_bytes"]["raw_per_slot"], sizes, "close TSV samples disagree")
        if letter == "A":
            exact(sizes, size, "OFF TSV grew")
        open_orders.append(dict(block=index, arm=letter, before=size, after=sizes, epoch=epoch))
        size = sizes
    exact(size, raw, "unclaimed raw bytes")
    return open_orders


def measure_storage(folder, row, raw, local_free, primary):
    """Use recorded intervals and the saved local-volume reading."""
    evidence = folder / "evidence"
    records = []
    first = start_previous = 0
    for i, block in enumerate(reader.blocks(folder, row)):
        prefix = evidence / f"p-storage-{i:03d}"
        before, after = (read(prefix.with_name(prefix.name + f"-{edge}.json"))
                         for edge in ("before", "after"))
        exact([before["index"],before["boundary"],after["index"],after["boundary"]],
              [i,"before_warmup",i,"after_close"], "storage position or boundary")
        start, finish = native.sample(before), native.sample(after)
        earliest = min(frame["read_begin_mono_ns"] for frame in block["warmup"]["resources"]["before"])
        close = read(evidence / f"p-close-cpu-block-{i:03d}.json")
        latest = max(frame["read_end_mono_ns"] for frame in close["after"])
        need(start_previous <= start["begin_ns"] <= start["end_ns"] <= earliest <= latest <= finish["begin_ns"],
             "non-fresh storage observations")
        first = first or start["begin_ns"]
        start_previous = finish["end_ns"]
        original = before["native_available"]
        exact(original, dict(root=block["free_root_bytes"], evidence=block["free_evidence_bytes"]),
              "different native free space")
        free = start["free"]
        records.append(dict(index=i, **native.block_peak(start,finish,first=i==0),
            tsv_bytes=sum(finish["logical_bytes"]["raw_per_slot"]),
            tsv_missing_before=[j for j,n in enumerate(start["logical_bytes"]["raw_per_slot"]) if n is None],
            sampled_mono_ns=start["end_ns"], native_available=original,
            free=dict(local=free["evidence"]["available"],
                      temp=min(free[k]["available"] for k in ("diagnostic","trace")),
                      persistent=min(free[k]["available"] for k in ("evidence","scratch")))))
    exact(records[-1]["tsv_bytes"], sum(raw), "final raw size differs from terminal TSV")
    final = read(evidence/"p-storage-final.json")
    terminal = native.sample(final)
    need(final["boundary"]=="after_native_export" and terminal["begin_ns"]>=start_previous,
         "invalid final export volume observation")
    current = terminal["logical_bytes"]
    exact(current["raw_per_slot"], raw, "final raw sizes differ by slot")
    payload = sum(note["bytes"] for note in primary.values())
    records[-1]["raw"] = max(records[-1]["raw"], payload)
    records[-1]["temp"] = max(records[-1]["temp"], current["diagnostic"]+sum(raw))
    records[-1]["persistent"] = max(records[-1]["persistent"], current["evidence"]+current["scratch"])
    need(type(local_free) is int and local_free >= native.FLOOR, "local free observation absent")
    now = terminal["free"]
    free = dict(local=local_free, temp=min(now[k]["available"] for k in ("diagnostic","trace")),
                persistent=min(now[k]["available"] for k in ("evidence","scratch")))
    peak = {key:max(s[key] for s in records) for key in ("raw","temp","persistent")}
    return dict(model=False, position=row["key"], calibration=row["cell"], per_block=records,
                observed_peak=peak if row["stage"]=="P-short" else None,
                fresh_free=free, clock="CLOCK_MONOTONIC", captured_before=first, final_observation=final)


def restore_space(folder, row, raw, sidecar):
    """Verify the preserved forecast input without asserting current disk space."""
    persisted = read(folder / "p-space.json")
    restored = measure_storage(folder, row, raw, sidecar["local_free_at_export"], sidecar["files"])
    exact(persisted, restored, "stored space summary differs from native observations")
    return restored


def read_one(folder, row, entry, build, fixture, short=None, *, write_summaries=False):
    sidecar, index_pin = verify_primary(folder, entry, build, fixture)
    raw = native.streams(folder / "diag")
    orders = raw_coherence(folder, row, raw)
    if write_summaries:
        need(fixture, "derived write only allowed for a format fixture")
        storage = measure_storage(folder, row, raw, sidecar["local_free_at_export"], sidecar["files"])
        write(folder / "p-space.json", storage)
        binding = dict(source_kind="native", scope=FIXTURE_SCOPE if fixture else "native", position=row["key"],
                       registration_sha256=digest(native.REGISTRATION), optimized_build_sha256=BUILD_PIN,
                       run_sha256=digest(folder / "evidence/run.json"),
                       space_sha256=digest(folder / "p-space.json"),
                       producer_sha256=digest(folder / "evidence/p-producer.json"))
        write(folder / "p-binding.json", binding)
    else:
        restore_space(folder, row, raw, sidecar)
    binding = read(folder / "p-binding.json")
    exact(binding, dict(source_kind="native", scope=FIXTURE_SCOPE if fixture else "native", position=row["key"],
                        registration_sha256=digest(native.REGISTRATION), optimized_build_sha256=BUILD_PIN,
                        run_sha256=digest(folder / "evidence/run.json"),
                        space_sha256=digest(folder / "p-space.json"),
                        producer_sha256=digest(folder / "evidence/p-producer.json")), "published binding differs")
    result, phases, _ = reader.read_position(folder, row, short, include_details=True)
    expected = dict(native.status_doc(row["key"], False), raw_bytes_by_slot=raw, passed=True,
                    decision=result["decision"])
    if write_summaries:
        write(folder / "receipt.json", expected)
        files = native.manifest(folder)
        write(folder / "manifest.json", dict(version=1, position=row["key"], files=files))
    else:
        manifest = native.manifest(folder)
        manifest.pop("manifest.json")
        exact(read(folder / "manifest.json"), dict(version=1, position=row["key"], files=manifest),
              "published position file index differs")
        exact(read(folder / "receipt.json"), expected, "published terminal summary differs from recomputation")
    exact(digest(folder / "position-input.json"), index_pin, "input index changed while reading")
    exact(source_files(folder), sidecar["files"], "primary bytes changed while reading")
    return result, phases, orders, index_pin


def run(source, out, fixture, generate=False, *, limit=15, expected_index=None):
    plans, entries, build = specs()
    need(out.is_relative_to(BASE) and out != BASE, "output outside §185 P")
    need(source != out and source not in out.parents and out not in source.parents, "output overlaps inputs")
    out.mkdir()
    results, gates, short, pins = [], [], [], []
    try:
        index_path = source / "campaign-input.json"
        if not fixture:
            need(expected_index is not None, "native campaign requires an independently sealed index")
        index_digest = digest(index_path)
        if expected_index is not None:
            exact(index_digest, expected_index, "campaign index hash changed")
        roster = read(index_path)
        exact([roster["scope"], roster["positions"], roster["registration"]],
              [FIXTURE_SCOPE if fixture else "native", [row["key"] for row in plans], REGISTRY_PIN],
              "campaign provenance or registration differs")
        position_pins = roster["position_inputs"]
        indexes = sorted(position_pins)
        full_keys = sorted(row["key"] for row in plans)
        prefix_keys = sorted(row["key"] for row in plans[:limit])
        need(indexes in (full_keys, prefix_keys), "position index roster")
        # A positive model never provides live measurements or stand admission.
        with (out / "phases.jsonl").open("xb") as ledger:
            for row, entry in zip(plans[:limit], entries[:limit], strict=True):
                key = row["key"]
                path = source / key
                exact(digest(path / "position-input.json"), position_pins[key], "sealed position index changed")
                if row["stage"] == "P-full":
                    need(len(short) == 5, "incomplete short roster")
                    for registered, pinned in zip(plans[:5], pins, strict=True):
                        previous = source / registered["key"]
                        exact(digest(previous / "manifest.json"), pinned, "short input index was replaced")
                        files = native.manifest(previous)
                        files.pop("manifest.json")
                        exact(files, read(previous / "manifest.json")["files"], "short receipt bytes changed")
                    # The prior full reader reconstructs all five short cases
                    # from primary input. A returned summary is never trusted.
                result, phases, orders, index = read_one(path, row, entry, build, fixture,
                    short if row["stage"] == "P-full" else None, write_summaries=generate)
                if row["stage"] == "P-short":
                    short.append(result)
                    pins.append(digest(path / "manifest.json"))
                results.append(dict(result, source_kind=roster["scope"], source_index_sha256=index,
                                    build_sha256=BUILD_PIN, specification_sha256=entry["specification"],
                                    execution_authorized=False))
                gates.extend(dict(proof, position=key) for proof in orders)
                for phase in phases:
                    ledger.write(fmt.encode(dict(phase, position=key, source_kind=roster["scope"])) + b"\n")
                ledger.flush()
                print(key, result["joined"], result["decision"]["position_passed"], flush=True)
    except (ValueError, KeyError, TypeError, OSError, ArithmeticError, IndexError, AssertionError) as err:
        write(out / "refused.json", dict(scope=FIXTURE_SCOPE if fixture else "native",
              issued_gets=0, execution_authorized=False, accepted_input_positions=len(results), issue=str(err)))
        raise
    exact(digest(source / "campaign-input.json"), index_digest, "campaign index changed while reading")
    write(out / "positions.json", results)
    write(out / "gates.json", gates)
    write(out / "verification.json", dict(scope=roster["scope"], positions=len(results),
          calibration_positions=len(short), primary_manifest_sha256=digest(source / "campaign-input.json"),
          registration=REGISTRY_PIN, build=BUILD_PIN, issued_gets=0, execution_authorized=False,
          qualification=False, observations_admitted=False))


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--source", type=Path, required=True)
    cli.add_argument("--out", type=Path, required=True)
    cli.add_argument("--offline-fixture", action="store_true")
    cli.add_argument("--expected-index-sha256")
    cli.add_argument("--limit", type=int, default=15, choices=range(1,16),
                     help="evaluate an ordered prefix of the committed P roster")
    args = cli.parse_args()
    run(args.source.resolve(), args.out.resolve(), args.offline_fixture,
        expected_index=args.expected_index_sha256, limit=args.limit)


if __name__ == "__main__":
    main()

