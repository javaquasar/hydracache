"""Recheck one sealed local start without running the cluster."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import tarfile
import tempfile

from startup import analyze


def need(ok, text):
    if not ok:
        raise ValueError(text)


def replay(path):
    side = json.loads(path.with_suffix("").with_suffix(".json").read_bytes())
    with path.open("rb") as file:
        need(hashlib.file_digest(file, "sha256").hexdigest() == side["sha256"]
             and file.tell() == side["bytes"], "outer digest or length differs")
    blobs = {}
    with tarfile.open(path, "r:gz") as archive:
        for entry in archive:
            name = entry.name
            need(entry.isfile() and re.fullmatch(r"[a-zA-Z0-9._/-]+", name)
                 and all(part not in ("", ".", "..") for part in name.split("/"))
                 and entry.size <= 8_000_000 and name not in blobs, "wrong startup artifact")
            blobs[name] = archive.extractfile(entry).read()
    manifest = blobs.pop("SHA256SUMS")
    need(manifest == "".join(hashlib.sha256(blobs[n]).hexdigest()+"  "+n+"\n"
                             for n in sorted(blobs)).encode(), "checksums differ")
    r = json.loads(blobs["receipt.json"])
    plan = json.loads(blobs["startup/plan.json"])
    need(side["receipt"] == r and r["scope"] == "local_loopback" and r["qualification"] is False
         and r["shape"] == "startup" and r["family"] == "startup" and r["mask"] == "both"
         and plan["only"] and plan["barrier"] == r["barrier"]
         and plan["delays_ms"] == [int(x) for x in r["delays"].split(",")]
         and plan["omit_tick"] == (1 if r["omit_tick"] else None)
         and r["omit_tick"] == ("omit-tick" in r["tag"])
         and r["omit_member"] == ("omit-member" in r["tag"])
         and plan["omit_member"] == (0 if r["omit_member"] else None), "wrong registration")
    ref = json.loads(blobs["reference.json"])
    need(ref["build"] == {"harness_sha256":r["harness_sha256"], "daemon_sha256":r["server_sha256"]}
         and ref["map_sha256"] == "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"
         and ref["leader_slot"] == 2, "wrong build or map")
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        for key, raw in blobs.items():
            if key.startswith(("startup/", "evidence/")):
                leaf = root / key
                leaf.parent.mkdir(exist_ok=True)
                leaf.write_bytes(raw)
        start = root / "startup"
        members = {slot:analyze.jsonl(start / f"member-{slot}.jsonl") for slot in range(3)}
        result = analyze.audit(plan, analyze.jsonl(start / "spawn.jsonl"), members)
        summary = analyze.evidence(root / "evidence", result)
        if r["omit_member"]:
            need(r["exit_code"] != 0 and not members[0] and all(
                any(row["event"] == "barrier_timeout" for row in members[slot])
                and not any(row["event"] in ("first_tick", "tick_call", "campaign_begin", "vote_send_submit")
                            for row in members[slot]) for slot in (1, 2)), "missing member did not stop voting")
        if r["omit_tick"]:
            need(r["exit_code"] != 0 and
                 json.loads(blobs["evidence/verdict.json"])["error"] ==
                 "missing or duplicated startup first_tick at slot 1"
                 and [sum(z["event"] == "first_tick" for z in members[i]) for i in range(3)] == [1, 0, 1]
                 and all(any(z["event"] == "closed" for z in rows) for rows in members.values()),
                 "wrong missing-tick refusal")
        if r["tag"].startswith("z"):
            from startup_v2 import analyze_timer
            variant = r["tag"].split("-")[1]
            placement = {"early":"before_timer", "late":"after_first_poll"}[variant]
            need(r["barrier"] and r["build"].startswith(variant), "wrong paired timer registration")
            timer = analyze_timer.audit(start, root / "evidence", placement)
            if r["omit_tick"]:
                need(all(t["tick_calls"] == t["tick_returns"] == 16 and not t["failed_tick_indices"]
                         for t in timer["timers"].values()), "tick witness cannot be tested without real ticks")
            result["timer"] = timer
            if summary["harness_succeeded"]:
                owner_check = json.loads(blobs["evidence/owner-controls-162.json"])
                need("owner-controls-162.json" in json.loads(blobs["evidence/manifest.json"])["files"]
                     and owner_check["role_swaps_rejected"] == list(range(271))
                     and owner_check["alternate_leaders_rejected"] == [0, 1]
                     and owner_check["changed_term_rejected"] is True
                     and owner_check["restored_accepted"] is True,
                     "missing negative control on the native admission")
                result["owner_controls"] = owner_check
            else:
                need("evidence/owner-controls-162.json" not in blobs, "unexpected owner exercise on refusal")
    need(summary["blocks"] == 0 and not summary["preload_present"]
         and not any(name.startswith("evidence/block-") for name in blobs)
         and summary["harness_succeeded"] == (r["exit_code"] == 0), "outcome or workload differs")
    if r["exit_code"] == 0:
        need(summary["startup_only_passed"] and not result["missing_evidence"], "missing evidence")
    else:
        need("evidence/startup-only.json" not in blobs, "failure was admitted")
    result.update(tag=r["tag"], evidence=summary, exit_code=r["exit_code"], archive_sha256=side["sha256"],
                  verdict_error=json.loads(blobs["evidence/verdict.json"])["error"])
    return result


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("archive", type=Path)
    cli.add_argument("--result", required=True, type=Path)
    args = cli.parse_args()
    out = replay(args.archive)
    with args.result.open("x", encoding="utf8") as file:
        json.dump(out, file, sort_keys=True, indent=2)
        file.write("\n")
    print(out["tag"], out["exit_code"], len(out["early_attempts"]), out["evidence"])
