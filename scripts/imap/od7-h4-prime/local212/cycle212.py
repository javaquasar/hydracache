"""Reproducible virtual pilot, journal, stop prefixes and independent recount."""
import argparse
import gzip
import json
from pathlib import Path

import clock212 as clock
import independent212
import passport212 as host
from passport212 import check, encode, pin
from test_passport212 import controls

# A case specifies one change only. Preserve identical event bodies once.
CASES = {
    "complete": {},
    "short": {},
    "journal": {"journal": "journal_reserve"},
    "ladder": {"ladder/read-128": "ladder_refusal"},
    "overflow": {"ladder/write-128": "background_capacity"},
    "ownership": {"idle/preflight": "r11_before"},
    "generation": {"idle/preflight": "generation_change"},
    "expired": {"idle/warmup": "expired"},
    "busy": {"write-128-util_50/measurement": "direction_busy"},
    "late": {"idle/measurement": "missed_round"},
    "timeout": {"idle/measurement": "rpc_timeout"},
    "response": {"idle/preflight": "wrong_reply"},
    "disabled": {"idle/measurement": "disabled_after_last"},
    "drain": {"read-128-inflight_1/get": "lost_drain"},
    "killed": {"read-128-inflight_1/get": "killed"},
    "r8": {"read-128-util_50/get": "r8_late"},
    "background": {"write-128-util_50/background": "get_refusal"},
    "late_stop": {"read-4096-util_80/measurement": "direction_busy"},
}


def read(path):
    return json.loads(path.read_bytes())


def save(path, data):
    with path.open("xb") as file:
        file.write(encode(data) + b"\n")


def save_events(folder, raw):
    hashes = []
    for row in raw["events"]:
        sha = pin(row)
        path = folder / (sha + ".json.gz")
        if not path.exists():
            with path.open("xb") as stream:
                stream.write(gzip.compress(encode(row), compresslevel=3, mtime=0))
        hashes.append(sha)
    return {**raw, "events": hashes}


def restore(folder, index):
    events = []
    for sha in index["events"]:
        check(host.valid_hash(sha), "event identity")
        row = json.loads(gzip.decompress((folder/(sha+".json.gz")).read_bytes()))
        check(pin(row) == sha, "primary event changed")
        events.append(row)
    return {**index, "events": events}


def inspect_cycle(raw, registration, passport, journal, plan_pin):
    result = clock.verify(raw, registration)
    check(result["publishable"] is False and result["release_eligible"] is False,
          "diagnostic-only receipt")
    link = pin(registration)
    summary = host.verify(passport, journal, plan_pin, link)
    check(passport["machine"] == registration["machine_id_sha256"]
          and passport["boot"] == registration["boot_id_sha256"]
          and passport["registration_sha256"] == registration["registration_sha256"]
          and passport["executable_sha256"] == registration["executable_sha256"]
          and passport["pids"] == [m["pid"] for m in registration["roster"]]
          and passport["member_generation"] == [m["generation"] for m in registration["roster"]]
          and passport["map_sha256"] == registration["r11"]["owners_sha256"], "cycle identity")
    event = raw["events"][0]
    check(event["label"] == "journal" and journal["start_ns"] == event["start_ns"]
          and summary["end_ns"] <= event["end_ns"]
          and event["body"]["free_bytes"] == journal["free_before"]
          and event["body"]["records"] == summary["samples"], "journal link")
    independent = independent212.recount(raw, registration)
    check(encode(independent) == encode(result), "independent cycle summary")
    return dict(cycle=result, journal=summary, independent_match=True,
                elapsed_ns=raw["events"][-1]["observed_ns"]-registration["valid_from_ns"],
                events=len(raw["events"]), registration_pin=link)


def run(directory, replay):
    events = directory/"events"
    if not replay:
        directory.mkdir()
        events.mkdir()
    outcomes = {}
    registration = clock.example_registration()
    for name, faults in CASES.items():
        reg = dict(registration)
        if name == "short":
            reg["expires_ns"] = reg["valid_from_ns"] + 120*clock.SECOND
        path = directory / (name+".json")
        if not replay:
            save(path, save_events(events, clock.model(reg, faults)))
        raw = restore(events, read(path))
        observed = clock.verify(raw, reg)
        check((observed["status"] == "complete") == (name == "complete"), "unexpected outcome " + name)
        outcomes[name] = dict(events=len(raw["events"]), status=observed["status"],
                              slots=observed["capacity"]["per_direction"][0],
                              cells=len(observed["cells"]), reason=observed["reason"],
                              index_sha256=pin(read(path)))
        if name == "complete":
            journal_path = directory/"passport.json"
            if not replay:
                plan, journal = host.example(pin(reg), reg["valid_from_ns"], reg)
                save(journal_path, dict(plan=plan, journal=journal))
            packet = read(journal_path)
            expected, _ = host.example(pin(reg), reg["valid_from_ns"], reg)
            full = inspect_cycle(raw, reg, packet["plan"], packet["journal"], pin(expected))
        else:
            try:
                independent212.recount(raw, reg)
            except ValueError:
                pass
            else:
                raise ValueError("partial result promoted by secondary reader")
        print(name, observed["status"], observed["reason"], flush=True)
    evidence = dict(complete=full, outcomes=outcomes, passport_controls=controls())
    if replay:
        check(encode(read(directory/"summary.json")) == encode(evidence), "prior summary differs")
    else:
        save(directory/"summary.json", evidence)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--replay", action="store_true")
    args = parser.parse_args()
    run(args.directory, args.replay)
