"""Offline export from frozen §211 and §213 evidence. No live or measurement command."""
import argparse
from pathlib import Path
import sys

import get214
import group214 as group
import primary214 as primary
import sdk214
import export213
from d1_211 import decode, read_pin
from evidence211 import canonical, digest, exact, file_hash, need
from read_grid import read
from uap211 import publish

SOURCE_INDEX = "7d9639eb148fabb98bac9ebc53692c0fd4262349bbaa04969dc33dffe17fa2ea"
H6_GRID = "8356246e9309ddaf742977dc22c53537b6014456aa7a2f831a129916cefb2bf0"
H6_LOG = "9ba6b20cbdd441245e08b099c5ff465430286566a66d8eadb5ca104eaff2e929"


def replay_archive(root, output):
    output.mkdir(exist_ok=False)
    previous = root/"section-213/export-03"
    manifest = export213.verify(previous, SOURCE_INDEX)["files"]
    passport = read_pin(previous/"passport.json", manifest["passport.json"])
    spec = passport["uap"]
    base = root/"section-211"
    observed = export213.read_preflight(base/"run-04", base/"daemon-04.gz", spec)
    exact(read_pin(previous/"preflight.json", manifest["preflight.json"]), observed, "source_drift")
    result = dict(schema_version=1, source_index=SOURCE_INDEX, status="stopped",
                  groups={}, historical={}, **primary.LOCKED)
    for mode in group.MODES:
        path = output/mode
        path.mkdir()
        state = read_pin(base/"run-04"/mode/"prefix.json", spec["prefix_sha256"][mode])
        saved = group.seal_group(path, mode=mode, state=state,
                                 pins={"server_sha256": spec["daemon_sha256"]})
        stamp = digest(canonical(saved))
        book = primary.Book(path, stamp)
        seal = primary.collect_shutdown(book, state)
        rows = primary.replay(path, seal)
        need(saved["status"] == rows[-1]["status"] == "stopped", "unexpected_admission")
        r9 = rows[0] if mode == "P" else None
        if r9:
            need(r9["confirmed_ids"] == list(range(6)) and r9["status"] == "complete", "P_replay")
        result["groups"][mode] = dict(passport_sha256=stamp, index_sha256=seal,
            records=len(rows), source_prefix_sha256=spec["prefix_sha256"][mode],
            s2_sha256=saved["s2_sha256"], r11_sha256=saved["r11"]["map_sha256"],
            preflight_ids=r9["confirmed_ids"] if r9 else [],
            finishes_ns=r9["finishes_ns"] if r9 else {}, terminal=rows[-1]["refusals"],
            refusals=saved["refusals"])
    for spec in passport["archives"]:
        number = spec["attempt"]
        filename = f"source-{number}.json"
        observed = read_pin(previous/filename, manifest[filename])
        path = root/"section-189/unpacked"/number
        grid = read_pin(path/"grid.json", observed["process_manifest"]["grid.json"])
        sdk = sdk214.observe_sdk(grid, None, build_profile="clean_e", before_mono_ns=None,
                                 expected_registration_sha256=spec["registration_sha256"],
                                 expected_build_sha256=spec["executable_sha256"])
        need(sdk["status"] == "stopped", "missing_sdk_accepted")
        cells = {}
        for key in observed["observation"]["cells"]:
            name = f"i5-native/{key}/phase.json"
            raw = (path/name).read_bytes()
            cells[key] = get214.historical_phase_receipt(raw, observed["process_manifest"][name])
        stage = observed["observation"]["r9"]["interruption"]
        stages = observed["observation"]["r9"]["stages"]
        finished = stages[str(stage["sequence"])]["finishes_ns"]
        need(set(finished) == {"0", "1", "2"}, "incomplete_archived_finishes")
        item = dict(attempt=number, source_sha256=manifest[filename], sdk=sdk, cells=cells,
                    interrupted_r9=stage, finishes_ns=finished, **primary.LOCKED)
        name = f"historical-{number}.json"
        publish(output/name, item)
        result["historical"][number] = dict(sha256=file_hash(output/name),
            attempts=sum(row["evidence"]["observed_rows"] for row in cells.values()),
            cells=len(cells), sdk=sdk["reasons"], confirmed_ids=len(stage["confirmed_ids"]))
    h6 = root/"section-199/attempt-02/evidence"
    grid = read_pin(h6/"grid.json", H6_GRID)
    sdk = sdk214.observe_sdk(grid, (h6/"connect-194.jsonl").read_bytes(),
        build_profile="H6", before_mono_ns=79_964_104_612,
        expected_registration_sha256=grid["registration_sha256"],
        expected_build_sha256=grid["build_sha256"], expected_connections_sha256=H6_LOG)
    need(sdk["status"] == "observed" and len(sdk["connections"]) == 3, "missing_h6")
    result["h6_only"] = dict(observation=sdk, grid_sha256=H6_GRID, connect_sha256=H6_LOG)
    export213.verify(previous, SOURCE_INDEX)
    publish(output/"summary.json", result)
    return file_hash(output/"summary.json")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("root", type=Path)
    cli.add_argument("output", type=Path)
    args = cli.parse_args()
    print(replay_archive(args.root, args.output), "replayed, issuance blocked")
