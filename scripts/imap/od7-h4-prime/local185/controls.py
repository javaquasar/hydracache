"""File-only negative controls. Historical observations never create a live grant."""
import argparse
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import tarfile

import common as c
from common import OLD, need, equal, emit, digest, read
import c1_receipt

PARTIALS = {
    "C1": (OLD / "c1/check-01/export/c1-partial-271.json",
           "323a5eb7b0f6c744d827c3d9a20fe0b3d66dde09671253cebb4f100683982100"),
    "P": (OLD / "p/optimized-03/refused-warmup-local/p-refused-warmup-000.json",
          "ed97dd0b10846a743e79e009849fb51fc455589cce5a34be41bf86b63f194fa4"),
}


def generation_sources():
    proofs = {}
    for branch, path, pin, tokens in [
        ("P", OLD / "p/optimized-03/assembled/crates/hydracache-server/tests/hc2_daemon_process.rs",
         "95e94f82474432c5ba6c67a5821238bacbc570edd60d9ecd39c5b80544bb41de",
         ["75001 + slot as u64", "config.connection_generation = generation;",
          "match Hc2Client::connect(adapter, config).await", "Ok(client) => return client"]),
        ("C1", OLD / "c1/build-03/composed184/hc2_daemon_process.rs",
         "3a3533e689c87de06f7d353231fd7b325c4d68d72caa0697e00049964bffa4a2",
         ["75001 + slot as u64, Some((slot, &bound_endpoint))", "config.connection_generation = generation;",
          "let submitted_generation = config.connection_generation;",
          "match Hc2Client::connect(adapter, config).await", "Ok(client) => {",
          "endpoint_sha256: sha256_hex(endpoint.as_bytes())", "connection_generation: submitted_generation"]),
    ]:
        equal(digest(path), pin, "connector source")
        text = path.read_text(encoding="utf8")
        offset = 0
        for line in tokens:
            offset = text.index(line, offset) + len(line)
        proofs[branch] = pin
    with tarfile.open(c.register.SEALED) as source:
        client = source.extractfile("crates/hydracache-client-hc2/src/client.rs").read()
    proofs["sdk"] = sha256(client).hexdigest()
    equal(proofs["sdk"], "7e4c7dccf7ab6a1c7e477b29fbad9b7aa659dc233e1395a801e3145f40186cfe", "sdk")
    need(b"ack.connection_generation != config.connection_generation" in client and
         b"envelope.connection_generation != self.config.connection_generation" in client, "sdk generations")
    return dict(sources=proofs, observed_peer_ack=False, p_run_generation_is_declarative=True)


def restored(branch, payload):
    if branch == "C1":
        x = c1_receipt.partial(payload)
        equal([payload["warmup_count"], x["warmups_preserved"], x["measurement_preserved"]], [271, 271, 0],
              "C1 refusal")
    else:
        phase = payload["warmup"]
        equal([payload["reason"], payload["measurement_released"], len(phase["releases"])],
              ["local owner admission refused after warmup", 0, 271], "P refusal")
        for i, (a, r, end) in enumerate(zip(phase["phase"]["attempts"], phase["releases"], phase["reaps"],
                                           strict=True)):
            equal([a["id"], a["issue"], r["id"], r["sequence"], end["id"], end["sequence"]],
                  [i, None, i, 2*i, i, 2*i+1], "P warmup closed order")
            need(a["done_ns"] <= end["reaped_ns"], "P collect")
    return [271, 0]


def clear(folder):
    try:
        (folder / "STOP").stat()
    except FileNotFoundError:
        return folder.is_dir()
    except OSError:
        return False
    return False


def claim(folder, branch, when):
    # Exclusive even if a previous attempt left only the directory.
    folder.mkdir()
    events = ["claimed"]
    if when == "preexisting":
        (folder / "STOP").touch(exist_ok=False)
    counts = [0, 0]
    if clear(folder):
        source, pin = PARTIALS[branch]
        counts = restored(branch, read(source, pin))
        events += ["warmup_replayed"]
        if when == "between":
            (folder / "STOP").touch(exist_ok=False)
        if clear(folder):
            events += ["preparing_id_0"]
            if when == "first_id":
                (folder / "STOP").touch(exist_ok=False)
            need(not clear(folder), "first ID unexpectedly open")
    need(not clear(folder), "not stopped")
    events += ["refused"]
    result = dict(branch=branch, injected=when, events=events, historical_counts=counts,
                  partial_sha256=PARTIALS[branch][1] if counts[0] else None, issued=0, authorized=False)
    emit(folder / "refusal.json", result)
    return result


def repeat(folder, branch, when):
    x = claim(folder, branch, when)
    expected = ["claimed"] + ([] if when == "preexisting" else ["warmup_replayed"])
    if when == "first_id":
        expected.append("preparing_id_0")
    equal(x["events"], expected + ["refused"], "stage")
    pin = digest(folder / "refusal.json")
    for _ in range(2):
        receipt = read(folder / "refusal.json", pin)
        equal(receipt, x, "reread")
        if when != "preexisting":
            equal(restored(branch, read(PARTIALS[branch][0], receipt["partial_sha256"])),
                  receipt["historical_counts"], "preserved counts")
    try:
        claim(folder, branch, when)
    except FileExistsError:
        equal(digest(folder / "refusal.json"), pin, "overwritten refusal")
        return dict(x, rereads=2, reclaim_refused=True)
    raise AssertionError("duplicate claim")


def controls(out):
    spec = c.registration()["branches"]["C1"]["positions"][1]
    out.mkdir()
    need(not clear(out / "missing"), "missing control directory")
    stops = [repeat(out / (branch+"-"+where), branch, where) for branch in PARTIALS
             for where in ("preexisting", "between", "first_id")]
    signatures = generation_sources()
    equal(digest(c.ARCHIVE), c.ARCHIVE_SHA, "prior archive")
    with tarfile.open(c.ARCHIVE) as ar:
        def load(name):
            return json.load(ar.extractfile(name + ".json"))
        run, plan = load("evidence/run"), load("evidence/plan")
        adm, ctl, att = load("evidence/s2-admission"), load("control/placement_ready"), load("attempt-receipt")
        key = "block-000-before-issue"
        stamp = load("evidence/owners-" + key)
        net = load("evidence/network-active")
        ports = [int(x["node_id"].rsplit("-", 1)[1]) for x in run["members"]]
        group = c.roster(run, adm, ctl, att, spec)
        warm = load("evidence/block-000")["warmup"]
        cpu = load("evidence/cpu-block-000-warmup")
        values = load("evidence/quickack-block-000-warmup")
    negatives = {}
    def reject(name, args, check, change):
        check(*args)
        xs = deepcopy(args)
        change(*xs)
        try:
            check(*xs)
        except (ValueError, KeyError) as err:
            negatives[name] = str(err)
            return
        raise AssertionError(name)
    for branch, (source, pin) in PARTIALS.items():
        reject(branch+"-bad-count", [read(source, pin)], lambda x: restored(branch, x),
               lambda x: x.update({"warmup_count": 270} if branch == "C1" else {"measurement_released": 1}))
    def roster(r, a, control):
        c.roster(r, a, control, att, spec)
    for tag, edit in [
        ("generation", lambda r,a,v: r["members"][1].update(connection_generation=75001)),
        ("duplicate", lambda r,a,v: r["processes"][0].update(pid=r["processes"][1]["pid"])),
        ("placement", lambda r,a,v: v["after"][0].update(mask=[2])),
        ("member", lambda r,a,v: a["proofs"].pop("ready-0.json")),
    ]:
        reject(tag, [run, adm, ctl], roster, edit)
    def swap(x):
        first, second = x["observation"]["Ok"]["owners"][:2]
        first["backup"], second["backup"] = second["backup"], first["backup"]
    for tag, edit in [
        ("backup_swap", swap),
        ("page", lambda x: x["observation"]["Ok"]["pages"].pop()),
        ("leader", lambda x: x["observation"]["Ok"].update(leader_slot=0)),
        ("boolean", lambda x: x.update(passed=1)),
    ]:
        reject(tag, [stamp], lambda x: c.placement(run, plan, x, spec, key), edit)
    reject("filter", [net], lambda x: c.shaping(x, ports), lambda x: x["filters"].pop())
    def observe(phase, cpu, proof):
        c.observe_phase(spec, run, phase, cpu, proof, group, ctl, {}, run["warmup_operations"])
    for tag, edit in [
        ("missing_cpu", lambda p,u,v: p["resources"].pop("after")),
        ("wrong_start", lambda p,u,v: p["resources"]["window_end"][1]["usage"]["Ok"].update(start_ticks=1)),
        ("missing_reactor", lambda p,u,v: u["boundaries"]["before"]["reactors"].pop()),
        ("value_count", lambda p,u,v: v["slots"][0]["after"]["value"].update(successes=0)),
    ]:
        reject(tag, [warm, cpu, values], observe, edit)
    emit(out / "controls.json", dict(generation=signatures, stopped=stops, rejected=negatives,
                                    missing_directory_refused=True, new_calibrations=0, issued=0))
    print(len(stops), "refusals;", len(negatives), "fields rejected")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("out", type=Path)
    controls(cli.parse_args().out)
