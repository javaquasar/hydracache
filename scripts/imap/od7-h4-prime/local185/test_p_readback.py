"""Adversarial local data controls for the P reader. No request path."""

import argparse
from pathlib import Path
import shutil

from p_readback import (
    BASE, FIXTURE_SCOPE, PRIOR, digest, exact, fmt, native, need, read, read_one, reader, run,
    source_files, specs, write,
)


def replace(path, value):
    path.unlink(missing_ok=True)
    write(path, value)


def seal(case, rebuild_primary=False):
    if rebuild_primary:
        evidence = case / "evidence"
        files = native.manifest(evidence)
        files.pop("manifest.json")
        replace(evidence / "manifest.json", dict(schema_version=1,
                files={name: row["sha256"] for name,row in files.items()}))
        source = read(case / "position-input.json")
        source["files"] = source_files(case)
        replace(case / "position-input.json", source)
    index = native.manifest(case)
    index.pop("manifest.json")
    replace(case / "manifest.json", dict(version=1, files=index,
            position=read(case / "position-input.json")["position"]))


def refused(name, check, expected, outcomes):
    try:
        check()
    except (ValueError, KeyError, OSError) as exc:
        need(expected in str(exc), f"{name}: wrong refusal {exc}")
        print(name, str(exc), flush=True)
        outcomes.append(dict(case=name, reason=str(exc), issued_gets=0))
    else:
        raise AssertionError(f"{name}: accepted unexpected input")


def dispatcher(fixture, row, outcomes):
    base = fixture / row["key"] / "evidence"
    plan = read(base / "plan.json")
    run_full = dict(read(base / "run.json"), model=False)
    phase = read(base / "block-000.json")["measurement"]
    pair, _ = reader.previous.private_readers()
    last = phase["phase"]["attempts"][-1]
    reap = phase["reaps"][-1]["reaped_ns"]
    phase["window_end_ns"] = last["done_ns"] + 1
    need(last["done_ns"] < phase["window_end_ns"] < reap, "control did not cross the reap boundary")
    found = reader.checked_phase(pair, phase, run_full, plan, row["samples_per_block"], False, set(),
                                 "completed before its reap")
    exact([found["active_at_window_end"], found["completed_in_drain"], found["reaped"]],
          [1, 0, row["samples_per_block"]], "window/reap seam")
    phase["active_at_window_end"] = 0
    refused("false_empty_dispatcher", lambda: reader.checked_phase(pair, phase, run_full, plan,
            row["samples_per_block"], False, set(), "active reap omitted"), "dispatcher totals disagree", outcomes)
    return found


def storage_edges(short, outcomes):
    peak, generator = short["space"]["peak"], short["generator"]
    free = dict(local=1<<40, temp=1<<40, persistent=1<<40)
    expected = fmt.prior.budget(generator, peak, free)
    need(expected["passed"], "test peaks exceed proposed cap")
    bounds = {"local":"required_local_bytes", "temp":"required_temporary_bytes",
              "persistent":"required_persistent_bytes"}
    exact_free = {role: expected[item] for role,item in bounds.items()}
    need(fmt.prior.budget(generator, peak, exact_free)["passed"], "exact-byte boundary")
    for role, value in exact_free.items():
        wrong = dict(exact_free)
        wrong[role] = value - 1
        refused(f"storage_{role}_one_byte", lambda: need(fmt.prior.budget(generator, peak, wrong)["passed"],
                "insufficient fresh storage"), "insufficient fresh storage", outcomes)
    return exact_free


def controls(fixture, results, root):
    root.mkdir()
    rows, entries, build = specs()
    first, entry = rows[0], entries[0]
    source = fixture / first["key"]
    outcomes = []

    def case(name):
        folder = root / name / first["key"]
        shutil.copytree(source, folder)
        return folder

    changed = case("wrong_build")
    content = read(changed/"position-input.json")
    content["build"] = "0"*64
    replace(changed/"position-input.json", content)
    refused("wrong_build", lambda: read_one(changed, first, entry, build, True), "position input binding", outcomes)

    changed = case("changed_run")
    with (changed/"evidence/run.json").open("ab") as stream:
        stream.write(b"\n")
    refused("changed_run", lambda: read_one(changed, first, entry, build, True), "native primary bytes differ", outcomes)

    changed = case("false_terminal_resealed")
    content = read(changed/"receipt.json")
    content["decision"]["calibration_passed"] = 1
    replace(changed/"receipt.json", content)
    seal(changed)
    refused("false_terminal_resealed", lambda: read_one(changed, first, entry, build, True),
            "terminal summary differs", outcomes)

    changed = case("late_close_resealed")
    content = read(changed/"diag/h4-native-seal.json")
    content["fixture_passed"] = False
    content["errors"] = [{"slot":2, "issue":"test late close failure"}]
    replace(changed/"diag/h4-native-seal.json", content)
    seal(changed, rebuild_primary=True)
    refused("late_close_resealed", lambda: read_one(changed, first, entry, build, True),
            "incomplete native TSV export or late marker fault", outcomes)

    changed = case("deleted_background_resealed")
    trace = changed / "diag/h4-member-0.tsv"
    payload = trace.read_bytes().splitlines(keepends=True)
    offset = next(i for i,line in enumerate(payload) if b"\tbegin\t" in line)
    del payload[offset]
    trace.write_bytes(b"".join(payload))
    seal(changed, rebuild_primary=True)
    refused("deleted_background_resealed", lambda: read_one(changed, first, entry, build, True),
            "native TSV bytes or rows differ", outcomes)

    changed = case("off_growth_resealed")
    p = changed / "evidence/p-storage-000-after.json"
    content = read(p)
    content["sample"]["logical_bytes"]["raw_per_slot"] = [1,0,0]
    replace(p, content)
    seal(changed, rebuild_primary=True)
    refused("off_growth_resealed", lambda: read_one(changed, first, entry, build, True),
            "close TSV samples disagree", outcomes)

    full, entry_full = rows[5], entries[5]
    wrong_short = read(results / "positions.json")[:5]
    for row in wrong_short:
        row["source_kind"] = "native"
        for key in ("source_index_sha256","build_sha256","specification_sha256","execution_authorized"):
            row.pop(key)
    wrong_short[0]["space"]["peak"]["temp"] += 1
    refused("short_substitution", lambda: read_one(fixture/full["key"], full, entry_full, build, True, wrong_short),
            "short primary data do not reproduce the supplied summary or peak", outcomes)

    changed = case("fixture_presented_as_live")
    refused("fixture_presented_as_live", lambda: read_one(changed, first, entry, build, False),
            "position provenance mismatch", outcomes)
    refused("old_reader_fixture_scope", lambda: native.verify_package(source,PRIOR,first["key"],build=build),
            "published P binding differs", outcomes)
    raw = native.BASE / "section-184/p/native-audit-01/accepted"
    control = root / "single_process_selftest"
    shutil.copytree(raw, control)
    write(control / "position-input.json", dict(scope="native", position=first["key"],
          specification=entry["specification"], build=read(source/"position-input.json")["build"],
          registration=read(source/"position-input.json")["registration"], files=source_files(control)))
    refused("single_process_selftest", lambda: read_one(control, first, entry, build, False),
            "native run version", outcomes)

    findings = dispatcher(fixture, rows[2], outcomes)
    floors = storage_edges(read(results/"positions.json")[0], outcomes)
    other = root / "claim"
    other.mkdir()
    refused("retry_of_used_output", lambda: run(fixture, other, True), "already exists", outcomes)
    write(root / "verification.json", dict(rejections=outcomes, issued_gets=0, execution_authorized=False,
          dispatcher=findings, exact_free=floors,
          historical_selftest_sha256=digest(raw/"receipt.json"), build=read(PRIOR)["files"]))
    print("verified rejections", len(outcomes), flush=True)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("fixture", type=Path)
    cli.add_argument("results", type=Path)
    cli.add_argument("out", type=Path)
    args = cli.parse_args()
    output = args.out.resolve()
    need(output.is_relative_to(BASE) and output != BASE, "output outside §185 P")
    controls(args.fixture.resolve(), args.results.resolve(), output)

