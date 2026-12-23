"""Destructive-to-copies-only fault controls on the real local delivery path."""
import argparse
from copy import deepcopy
from pathlib import Path
import shutil
import sys
import json

import adapter as a
from adapter import need, journal, native, witness, matrix, read, save, digest, sha, json_bytes

FIRST, SECOND = matrix.roster()[:2]
CASES = ("lost-response", "missing-receipt", "archive-hash", "truncated-gzip", "extra-gzip", "wrong-crc", "cpu-window", "cpu-timing", "lost-id",
         "missing-ack", "no-post", "local-traffic", "placement-gap", "wrong-namespace", "lost-direction",
         "missing-traffic", "drain-space", "sensors", "changed-confirmed-export", "resigned-on-resume")


PRIVATE = ("settled-absent", "settled-conflict", "tc-inode", "tc-interval", "tc-ports",
           "tc-counter", "tc-loopback-source", "tc-process")


def change_raw(source, case):
    ev = source / "evidence"
    block = ev / "block-000"
    changed = block / "measurement.json"
    if case == "local-traffic":
        changed = ev / "resources.json"
    if case == "sensors":
        changed = block / "sensors-off.json"
    obj = read(changed)
    if case in ("settled-absent", "settled-conflict"):
        changed = ev / "owners-settled.json"
        if case == "settled-conflict":
            obj = read(changed)
            obj["Ok"]["observation"]["pages"][0]["conflicts"] = 1
    elif case.startswith("tc-"):
        changed = ev / "netns.json"
        obj = read(changed)
        if case == "tc-inode":
            obj["setup"]["private_inode"] = obj["parent_inode"]
        if case == "tc-interval":
            raw = read(block / "measurement.json")
            begin = raw["clock"]["bridge_before_ns"]
            end = raw["clock"]["bridge_after_ns"] + raw["clock"]["start_lead_ns"] + raw["window_end_ns"]
            obj["samples"] = [s for s in obj["samples"] if s["end_ns"] < begin or s["begin_ns"] > end]
        if case == "tc-ports":
            obj["setup"]["ports"][0] += 1
        if case == "tc-counter":
            obj["samples"][1]["packets"] += 1
        if case == "tc-process":
            obj["processes"]["before"][1][1] = obj["parent_inode"]
        if case == "tc-loopback-source":
            changed = ev / "resources.json"
            obj = read(changed)
            obj["counter_source"] = "sysfs"
    elif case == "cpu-window":
        del obj["resources"]["window_end"]
    elif case == "cpu-timing":
        changed = block / "warmup.json"
        obj = read(changed)
        obj["resources"]["window_end"][0]["read_begin_mono_ns"] = (
            obj["clock"]["bridge_after_ns"] + obj["clock"]["start_lead_ns"] + obj["window_end_ns"] - 1)
    elif case == "lost-id":
        obj["phase"]["attempts"].pop()
    elif case == "sensors":
        obj["receipts"][1]["written"] = 1
    elif case == "local-traffic":
        for v in obj["samples"]:
            v[2:4] = [1, 1]
    elif case == "missing-ack":
        changed = block / "quickack-block-000-measurement.json"
    elif case == "no-post":
        changed = ev / "place-after.json"
    else:
        return
    if case in ("missing-ack", "no-post", "settled-absent"):
        # The copy operation omitted the affected member.
        need(not changed.exists(), "member was not omitted")
    else:
        changed.write_bytes(json_bytes(obj))
    files = a.inventory(source)
    (source / "SHA256SUMS").write_bytes("".join(
        val[1]+"  "+name+"\n" for name,val in files.items() if name not in ("reserved.json", "SHA256SUMS")
    ).encode())


def alter_model(model, case):
    net = model["network"]
    if case == "placement-gap":
        model["placement"].pop(0)
    elif case == "wrong-namespace":
        net["namespace"]["private_inode"] = net["namespace"]["host_inode"]
    elif case == "lost-direction":
        net["windows"][0]["directions"].pop()
    elif case in ("missing-traffic", "resigned-on-resume"):
        window = net["windows"][0]
        window["after"] = deepcopy(window["before"])
    elif case == "drain-space":
        observation = model["storage"]["observed"][-1]
        observation["free_bytes"] -= 1


def refuse(callback):
    try:
        callback()
    except journal.JournalError as error:
        return str(error)
    raise AssertionError("incorrectly confirmed negative control")


def replay_case(build, reference, requests, out, case):
    directory = out / case
    root = directory / "issued"
    source = directory / "raw" / FIRST.attempt_id
    folder = root / source.name
    dest = folder / "export"
    delivery = []
    validated = []
    def transmit(req, path):
        need((path/"reservation.json").is_file() and path == folder.resolve(), "unexpected send")
        delivery.append(req["key"])
        omitted = ["confirmed.json"]
        if case == "settled-absent":
            omitted.append("owners-settled.json")
        if case == "no-post":
            omitted.append("place-after.json")
        if case == "missing-ack":
            omitted.append("quickack-block-000-measurement.json")
        shutil.copytree(reference, source, ignore=shutil.ignore_patterns(*omitted))
        change_raw(source, case)
        model = witness.make_model(FIRST, reference)
        if case != "resigned-on-resume":
            alter_model(model, case)
        reply = a.pack(req, source, dest, model)
        if case == "lost-response":
            return None
        if case == "missing-receipt":
            (dest/"export-receipt.json").rename(dest/"retained-incomplete.json")
        if case == "archive-hash":
            with (dest/"evidence.tar.gz").open("ab") as stream:
                stream.write(b"altered")
        if case in ("truncated-gzip", "extra-gzip", "wrong-crc"):
            path = dest / "evidence.tar.gz"
            content = bytearray(path.read_bytes())
            if case == "truncated-gzip":
                del content[-8:]
            elif case == "extra-gzip":
                content.extend(b"extra")
            else:
                content[-8] ^= 1
            path.write_bytes(content)
            (dest/"export-receipt.json").write_bytes(json_bytes(a.receipt(req, dest, a.inventory(source))))
            reply = a.response(req, dest)
        return reply

    def validate(req, path, reply):
        validated.append(req["key"])
        return a.audit(build, source, req, path, reply, set())

    def advance(n):
        return journal.advance(root, requests, n, transmit, validate)

    resumed = case in ("changed-confirmed-export", "resigned-on-resume")
    if resumed:
        need(len(advance(1)) == 1, "incomplete positive prefix")
        if case == "changed-confirmed-export":
            with (dest/"evidence.tar.gz").open("ab") as stream:
                stream.write(b"altered")
        else:
            # Recreate every outer digest on a test copy to exercise the semantic reader at resume.
            first = requests[0]
            model = read(dest/"model.json")
            alter_model(model, case)
            (dest/"model.json").write_bytes(json_bytes(model))
            (dest/"export-receipt.json").write_bytes(json_bytes(a.receipt(first, dest, a.inventory(source))))
            (folder/"response.json").write_bytes(json_bytes(a.response(first, dest)))
            confirmed = read(folder/"confirmation.json")
            confirmed.update(response_sha256=sha(folder/"response.json"),
                             export_sha256=digest(json_bytes(journal._export(folder))))
            (folder/"confirmation.json").write_bytes(json_bytes(confirmed))
            (root/"ledger.jsonl").write_bytes(journal._event("reserved", read(folder/"reservation.json"))
                                           + journal._event("confirmed", confirmed))
    error = refuse(lambda: advance(2))
    if case == "resigned-on-resume":
        need(len(validated) == 2, "semantic check not repeated on resume")
    if case in ("truncated-gzip", "extra-gzip", "wrong-crc"):
        need("gzip" in error, "incorrect archive failure")
    retry = refuse(lambda: advance(2))
    need(delivery == [requests[0]["key"]] and (folder/"reservation.json").is_file()
         and (folder/"confirmation.json").exists() == resumed and not (root/SECOND.attempt_id).exists(),
         "a technical refusal advanced issuance")
    return dict(case=case, error=error, retry=retry, sends=1, validated=len(validated),
                prior_confirmed=resumed, next_reserved=False, passed=True)


def copies(build, reference, out):
    out.mkdir()
    original = read(reference / "reserved.json")
    private = original["network_evidence"] == "private_lo_tc"
    requests, _ = native.prepare(build, original["campaign"], private=private, controller=a.controller())
    requests[0] = original
    need(original["row"] == native.asdict(FIRST) and original["key"] ==
         digest(json_bytes({k:v for k,v in original.items() if k != "key"})), "wrong reference capture")
    for field in ("sensors", "order_source", "timer_rate", "seed", "reserved_pacer_cpu",
                  "background_cpus", "nominal_rtt_us", "connections_per_slot"):
        right = deepcopy(requests[1])
        right["configuration"][field] = "changed"
        try:
            native.same_config(requests[0], right)
        except ValueError:
            continue
        raise AssertionError("drift allowed: " + field)
    results = []
    for case in (CASES + PRIVATE if private else CASES):
        result = replay_case(build, reference, requests, out, case)
        print(case, result["error"], flush=True)
        save(out/case/"outcome.json", result)
        results.append(result)
    save(out/"results.json", results)

def stops(build, out, work, binary):
    """Trigger the real phase gates. A resume must refuse the unresolved key."""
    out.mkdir()
    for gate in ("warmup", "measurement"):
        path = out / gate
        attempt = path / "raw" / FIRST.attempt_id
        attempt.parent.mkdir(parents=True)
        reqs, _ = native.prepare(build, out.name+"-"+gate, gate, a.controller())
        issued = path / "journal"
        sent = []
        def transmit(req, folder):
            need((folder/"reservation.json").exists(), "no reservation")
            sent.append(req["key"])
            native.execute(build, binary, work/"src", work/(out.name+"-"+gate), attempt, req)
            raise AssertionError("gate did not stop")

        def advance():
            return journal.advance(issued, reqs, 2, transmit, lambda *_: dict(passed=False))
        error = refuse(advance)
        retry = refuse(advance)
        block = attempt / "evidence/block-000"
        need(len(sent) == 1 and not (issued/SECOND.attempt_id).exists() and
             not (issued/FIRST.attempt_id/"confirmation.json").exists() and
             (f"C4 stopped before {gate}") in (attempt/"output.log").read_text() and
             not (block/"measurement.json").exists() and not (block/"quickack-block-000-measurement.json").exists()
             and read(block/("gate-"+gate+".json"))["proceed"] is False
             and (block/"warmup.json").exists() == (gate == "measurement")
             and (block/"quickack-block-000-warmup.json").exists() == (gate == "measurement"),
             "wrong native stop or additional issuance")
        if gate == "measurement":
            warmup = read(block/"warmup.json")
            need(warmup["passed"] and len(warmup["phase"]["attempts"]) == 271
                 and read(block/"quickack-block-000-warmup.json")["passed"], "partial warmup")
        save(path/"outcome.json", dict(gate=gate, error=error, retry=retry, sends=1, passed=True,
             measured=0, warmup=271 if gate=="measurement" else 0, next_reserved=False))
        print("checked refusal before", gate, flush=True)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("build", type=Path)
    cli.add_argument("out", type=Path)
    cli.add_argument("--capture", type=Path)
    cli.add_argument("--work", type=Path)
    cli.add_argument("--binary", type=Path)
    args = cli.parse_args()
    if args.capture:
        need(not args.work and not args.binary, "offline controls cannot start a server")
        copies(args.build, args.capture, args.out)
    else:
        need(args.work and args.binary, "local work tree required")
        stops(args.build, args.out, args.work, args.binary)
