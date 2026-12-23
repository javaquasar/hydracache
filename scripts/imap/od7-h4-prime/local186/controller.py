"""Build, seal and reopen a diagnostic attempt. No path to SDK operations or stand admission."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import stat

import proof
from proof import read, emit, digest, equal, need, encode
import os_probe
import connections


def written(path, data):
    with path.open("xb") as f:
        f.write(encode(data) + b"\n")
        f.flush()
        os.fsync(f.fileno())


def retain(path, data):
    # A prior close may have stopped after a fully written receipt. Never replace
    # a torn or mismatched file, and never retry collection here.
    try:
        written(path, data)
    except FileExistsError:
        equal(digest(path), sha256(encode(data)+b"\n").hexdigest(), "partial publication changed")


def ticket(row, label):
    return dict(attempt=f"{label}-{row['kind']}-{row['branch_ordinal']}",
                position=row["position"], specification=row["specification"])


def claim(root, key):
    # Separate from payload and transient control directory. A crash consumes the attempt.
    lock = root / "claims" / key["attempt"]
    written(lock, key)
    folder = root / "attempts" / key["attempt"]
    folder.mkdir()
    (folder / "control").mkdir()
    return folder


def stopped(control):
    try:
        if not stat.S_ISDIR(control.lstat().st_mode) or control.is_junction():
            return "lost_control"
        (control / "STOP").lstat()
    except FileNotFoundError:
        return None if control.is_dir() else "lost_control"
    except OSError:
        return "lost_control"
    return "stop"


def prepare(root):
    import re
    need(re.fullmatch("trial-[0-9]+", root.name) is not None, "fresh numbered trial required")
    root.mkdir()
    for item in ("claims", "attempts", "seals"):
        (root / item).mkdir()
    rows, matrix = proof.positions()
    ref = proof.reference()
    for row in rows:
        key = ticket(row, root.name)
        folder = claim(root, key)
        bind = proof.binding(row, matrix, ref)
        written(folder / "binding.json", dict(bind, attempt=key["attempt"]))
        proof.copy_files(folder / "historical-native", row["kind"])
        (folder / "connections").mkdir()
        written(folder / "probe-request.json", dict(**key, binding_sha256=digest(folder / "binding.json")))
    written(root / "requests.json", [ticket(r, root.name) for r in rows])


def decision(folder, row, matrix, ref, key):
    bind = read(folder / "binding.json")
    equal(bind, dict(proof.binding(row, matrix, ref), attempt=key["attempt"]), "identity or binary")
    equal(read(folder / "probe-request.json"), dict(**key, binding_sha256=digest(folder / "binding.json")),
          "probe request")
    snapshot = os_probe.verify(folder / "observations", **key)
    equal([snapshot["scope"],snapshot["execution_authorized"],snapshot["issued_gets"]],
          ["local_os",False,0], "OS source")
    equal(read(folder.parent.parent / "claims" / (key["attempt"]+".probe")),
          dict(**key, binding_sha256=digest(folder/"binding.json"), inventory_sha256=snapshot["inventory_sha256"]),
          "independent probe pin")
    checkpoints = snapshot["checkpoints"]
    start = checkpoints["prewarm"]
    roles = {role: (dict(pid=p["pid"], start=p["threads"][0]["start_ticks"]) if p else None)
             for role, p in start["processes"].items()}
    missing = set(snapshot["missing"])
    missing.update(["live_owner_pages", "live_role_term", "running_binary_pair", "issue_grant"])
    observed = proof.native(folder / "historical-native", row["kind"])
    if row["kind"] == "P":
        # Reference identifiers are used only to demonstrate the missing witness.
        # They do not identify the unrelated local probe PIDs.
        link = connections.verify(folder / "connections", **key, run=ref["run"],
                                  before_ns=start["monotonic_ns"])
        need(link["verified"] is False, "historical roster cannot establish live P connections")
        missing.add("actual_P_handshakes")
    else:
        link = dict(verified=False, missing=["no live SDK result or reciprocal TCP pairs"])
        missing.add("actual_C1_handshakes")
    stop = stopped(folder / "control")
    if stop:
        missing.add(stop)
    samples = list(checkpoints.values())
    memories = [p["memory"]["available_bytes"] for p in samples if p["memory"]]
    volumes = [v["available_bytes"] for p in samples for v in p["volumes"]]
    complete_volumes = all(sorted(r for v in p["volumes"] for r in v["roles"]) ==
                           ["evidence", "persistent", "temporary"] for p in samples)
    return dict(**key, state="refused_before_warmup", source="local_os_without_cluster",
                missing=sorted(missing), historical_export=observed, connection_check=link,
                operating_system=snapshot["inventory_sha256"], local_processes=roles,
                local_clock_hz=start["clk_tck"], local_network_namespace=start["network"]["netns"] if start["network"] else None,
                local_checkpoints=len(samples), local_mem_min=min(memories) if len(memories)==len(samples) else None,
                local_free_min=min(volumes) if complete_volumes else None,
                device_count=len(start["volumes"]), current_warmup=0, current_measurement=0,
                fresh_calibrations=0, execution_authorized=False, issued_gets=0)


def seal(root, folder, key, previous):
    files = proof.index(folder)
    retain(root / "seals" / (key["attempt"]+".json"),
            dict(**key, previous_sha256=previous, files=files,
                 claim=digest(root / "claims" / key["attempt"])))
    return digest(root / "seals" / (key["attempt"]+".json"))


def reopen(root, row, matrix, ref, previous, pin):
    key = ticket(row, root.name)
    folder = root / "attempts" / key["attempt"]
    outside = root / "seals" / (key["attempt"]+".json")
    entry = read(outside, pin)
    lock = root / "claims" / key["attempt"]
    equal(read(lock), key, "claim identity")
    expected = dict(**key, previous_sha256=previous, claim=digest(lock), files=proof.index(folder))
    equal(entry, expected, "external inventory or chain")
    result = decision(folder, row, matrix, ref, key)
    equal(read(folder / "decision.json"), result, "recomputed refusal")
    equal(proof.index(folder), entry["files"], "changed during readback")
    equal([digest(lock), digest(outside)], [entry["claim"],pin], "changed external pin")
    return result


def finish(root, pin=None):
    if pin is None:
        need(not (root/"ledger.json").exists(), "sealed trial requires its external pin")
    rows, matrix = proof.positions()
    ref = proof.reference()
    original = read(root / "ledger.json", pin) if pin is not None else None
    requests = [ticket(row, root.name) for row in rows]
    equal(read(root / "requests.json"), requests, "registered order")
    results, links, last = [], [], {"P":None,"C1":None}
    for i, (row,key) in enumerate(zip(rows, requests, strict=True)):
        kind = row["kind"]
        folder = root / "attempts" / key["attempt"]
        if original is None:
            retain(folder / "decision.json", decision(folder,row,matrix,ref,key))
            anchor = seal(root, folder, key, last[kind])
        else:
            anchor = original["links"][i]["seal"]
        value = reopen(root,row,matrix,ref,last[kind],anchor)
        try:
            claim(root, key)
        except FileExistsError:
            pass
        else:
            raise AssertionError("duplicate claim")
        results.append(value)
        links.append(dict(**key, branch=kind, seal=anchor, prior=last[kind], reclaim_refused=True))
        last[kind] = anchor
    for name in ("attempts","seals"):
        equal(sorted(p.name for p in (root/name).iterdir()),
              sorted(key["attempt"]+(".json" if name=="seals" else "") for key in requests), "trial membership")
    equal(sorted(p.name for p in (root/"claims").iterdir()),
          sorted(key["attempt"]+suffix for key in requests for suffix in ("",".probe")), "claim membership")
    ledger = dict(links=links, requests_sha256=digest(root/"requests.json"), results=results,
                  phase="independent_local_dry_runs", actual_calibrations=0, issued_gets=0, execution_authorized=False)
    if original is None:
        written(root / "ledger.json", ledger)
    else:
        equal(ledger,original,"changed ledger")
        equal(digest(root/"ledger.json"),pin,"external ledger digest")
    print(digest(root / "ledger.json"))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("action", choices=("prepare","finish","reopen"))
    cli.add_argument("root",type=Path)
    cli.add_argument("--ledger-sha256")
    args = cli.parse_args()
    need(bool(args.ledger_sha256) == (args.action=="reopen"), "external ledger hash required only on reopen")
    if args.action == "prepare":
        prepare(args.root)
    else:
        finish(args.root, args.ledger_sha256)
