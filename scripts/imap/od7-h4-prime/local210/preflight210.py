"""Verify standalone R9 preflight exports without issuing requests or inferring an idle RTT."""
import argparse
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "local189"))
from read_grid import need, phase_receipt, octets


def inspect(files, pin, digest):
    reg = files["registration"]
    need(len(reg["members"]) == 3 and octets(reg["build_sha256"]).hex() == pin, "binary mismatch")
    need(len({octets(m["leaf_sha256"]) for m in reg["members"]}) == 3, "repeated identity")
    command = files["command"]
    need(command["registration_sha256"] == digest and command["stage"] == "preflight"
         and command["run"] == 1 and command["loaded"] is False, "command scope")
    ids = []
    pids = set()
    for slot in range(3):
        identity = files[f"ready-{slot}"]
        need(identity["slot"] == slot and identity["registration_sha256"] == digest
             and type(identity["pid"]) is int and identity["pid"] > 0, "wrong worker")
        pids.add(identity["pid"])
        # This smoke has no controller publication clock. Check local brackets
        # and drains only, without claiming a measured publication interval.
        _, reason, rows = phase_receipt(files[f"receipt-{slot}"], identity, 0, command, 0)
        need(reason is None and len(rows) == 2, "stopped preflight")
        ids.extend(row[0] for row in rows)
    need(ids == list(range(6)) and len(pids) == 3, "wrong coverage")
    return {"build_sha256": pin, "registration_sha256": digest, "ids": ids,
            "processes": len(pids), "idle_p99_ns": None, "release_eligible": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--binary-sha256", required=True)
    args = parser.parse_args()
    raw = {p.stem: p.read_bytes() for p in args.directory.glob("*.json")}
    need(len(raw) == 8, "preflight file set")
    digest = hashlib.sha256(raw["registration"]).hexdigest()
    files = {k: json.loads(v) for k, v in raw.items()}
    result = inspect(files, args.binary_sha256, digest)
    rejected = {}
    controls = {
        "foreign_command": lambda x: x["command"].update(registration_sha256="0" * 64),
        "other_binary": lambda x: x["registration"].update(build_sha256=[0] * 32),
        "wrong_worker": lambda x: x["receipt-2"].update(pid=x["ready-0"]["pid"]),
        "missing_ID": lambda x: x["receipt-0"]["series"]["samples"].pop(),
        "wire": lambda x: x["receipt-1"]["series"]["samples"][0]["response"].pop(),
        "early_finish": lambda x: x["receipt-1"].update(finish_ns=x["command"]["start_ns"]),
    }
    for name, change in controls.items():
        trial = deepcopy(files)
        change(trial)
        try:
            inspect(trial, args.binary_sha256, digest)
        except ValueError as exc:
            rejected[name] = str(exc)
        else:
            raise ValueError(f"accepted altered evidence {name}")
    result["rejected"] = rejected
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
