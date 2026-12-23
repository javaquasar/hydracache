"""Inject failures only into new copies of local, no-issue evidence."""
import argparse
from copy import deepcopy
from pathlib import Path
import shutil

from controller import claim, stopped, written, ticket
from proof import (reference, check_reference, positions, equal, need, read, digest, index,
                   native, copy_files, controls, encode, p_export)
import os_probe


def scenarios(root, row):
    outcomes = []
    branch = row["kind"]
    for when in ("prewarm", "between", "first_id", "lost_control", "incomplete"):
        key = ticket(row, when)
        folder = claim(root, key)
        ctl = folder / "control"
        stages = ["claimed"]
        counts = None
        reason = None
        if when == "prewarm":
            (ctl/"STOP").touch(exist_ok=False)
        reason = stopped(ctl)
        if reason:
            counts = [0,0]
        else:
            local = folder / "export"
            copy_files(local, branch)
            stages.append("read_warmup")
            if when == "incomplete":
                # Preserve the omitted file outside the export.
                (local / "partial.json").rename(folder / "withheld.json")
            try:
                counts = native(local, branch)["prior_refusal"]
            except ValueError as exc:
                need(when == "incomplete" and "incomplete" in str(exc), "unexpected export failure")
                reason = "incomplete_export"
            if reason is None:
                if when == "between":
                    (ctl/"STOP").touch(exist_ok=False)
                reason = stopped(ctl)
                if reason is None:
                    stages.append("prepare_id_zero")
                    if when == "lost_control":
                        ctl.rename(folder/"detached-control")
                    elif when == "first_id":
                        (ctl/"STOP").touch(exist_ok=False)
                    reason = stopped(ctl)
        equal(reason, {"lost_control":"lost_control","incomplete":"incomplete_export"}.get(when, "stop"),
              "unobserved stop")
        equal(counts, {"incomplete":None,"prewarm":[0,0]}.get(when,[271,0]), "preserved counts")
        need(("prepare_id_zero" in stages) == (when in ("first_id","lost_control")), "stage transition")
        record = dict(**key, branch=branch, point=when, events=stages+["refused"], reason=reason,
                      historical_counts=counts, scope="stop_control", issued_gets=0, execution_authorized=False)
        written(folder / "receipt.json", record)
        seal = root / "seals" / (key["attempt"]+".json")
        written(seal, dict(**key, files=index(folder)))
        pin = digest(seal)
        try:
            claim(root, key)
        except FileExistsError:
            pass
        else:
            raise AssertionError("reissued")
        for _ in range(2):
            equal(read(seal,pin)["files"], index(folder), "partial changed on reopen")
            equal(read(folder/"receipt.json"), record, "partial record")
            if counts == [271,0]:
                equal(native(folder/"export",branch)["prior_refusal"], counts, "reread counts")
            elif counts is None:
                need(not (folder/"export/partial.json").exists(), "unexpected replacement")
        outcomes.append(dict(record,pin=pin,reclaim_refused=True,reopens=2))
    return outcomes


def check(root, trial, pin):
    ledger = read(trial/"ledger.json",pin)
    root.mkdir()
    for name in ("claims","attempts","seals"):
        (root/name).mkdir()
    rows,matrix = positions()
    outcomes = scenarios(root,rows[0])+scenarios(root,rows[5])
    rejected = {}

    def reject(name, fn):
        try:
            fn()
        except (ValueError, KeyError) as exc:
            rejected[name] = str(exc)
            return
        raise AssertionError(name)

    x = reference()
    spec = matrix["branches"]["P"]["positions"][0]
    check_reference(x,spec)
    for name,change in [
        ("backup_pair",lambda y: y["stamp"]["observation"]["Ok"]["owners"][0].update(backup=2)),
        ("generation",lambda y: y["run"]["members"][2].update(connection_generation=1)),
        ("missing_filter",lambda y: y["network"]["filters"].pop()),
        ("term",lambda y: y["plan"]["placement"]["leader"].update(term=2)),
        ("reactor",lambda y: y["control"]["after"][1].update(mask=[1])),
        ("voter",lambda y: y["block"]["readiness"]["before"]["Ok"][0]["consensus"]["voter_ids"].pop())
    ]:
        changed = deepcopy(x)
        change(changed)
        reject(name,lambda:check_reference(changed,spec))
    late = root / "late"
    copy_files(late,"P",True)
    reject("late_native_write",lambda:native(late,"P",True))
    need("late marker" in rejected["late_native_write"], "wrong late stop")
    key = ticket(rows[0], trial.name)
    first = ledger["links"][0]
    path = trial/"attempts"/key["attempt"]
    seal = read(trial/"seals"/(key["attempt"]+".json"),first["seal"])
    equal(index(path),seal["files"],"intact external seal")
    copied = root/"altered"
    shutil.copytree(path,copied)
    altered = copied/"observations"/"raw"/"prewarm.json"
    payload = read(altered)
    payload["monotonic_ns"] += 1
    altered.write_bytes(encode(payload)+b"\n")
    reject("single_field",lambda:os_probe.verify(copied/"observations",**key))
    # Rewriting a local manifest cannot change an externally held digest.
    fake = root/"reindexed.json"
    written(fake, dict(seal,files=index(copied)))
    reject("changed_external_pin",lambda:read(fake,first["seal"]))
    reject("wrong_attempt",lambda:os_probe.verify(path/"observations",**dict(key,attempt="foreign")))
    reject("late_after_seal",lambda:equal(index(copied),seal["files"],"late or altered data"))
    result = dict(stops=outcomes,rejected=rejected,issued_gets=0,execution_authorized=False)
    written(root/"controls.json",result)
    print(len(outcomes),"stop controls",len(rejected),"mutations",digest(root/"controls.json"))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("out",type=Path)
    cli.add_argument("trial",type=Path)
    cli.add_argument("pin")
    args = cli.parse_args()
    check(args.out,args.trial,args.pin)
