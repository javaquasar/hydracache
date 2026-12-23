"""Recalculate the next storage reservation from every registered short observer run."""

import argparse
from pathlib import Path
import shutil

import campaign as c
import profile_campaign as profile


def rounded(value):
    return ((value + c.MIB - 1) // c.MIB) * c.MIB


def admission(work, scope):
    c.need(c.parent.ID.fullmatch(scope), "invalid calibration scope")
    folder = work / scope
    spec = c.read(folder / "profile.json")
    c.need(spec["phase"] == "calibration" and spec["scope"] == scope, "wrong phase")
    settings = {key:profile.checked_path(work, Path(value["path"])) for key,value in spec["inputs"].items()}
    c.need(all(c.file_sha(p) == spec["inputs"][k]["sha256"] for k, p in settings.items()),
           "calibration inputs changed")
    built = profile.build_proof(work, spec["label"], settings["overlay_receipt"])
    allowed = profile.verify_plain_admission(work, settings["plain_admission"], built)
    records, peaks = [], []
    reg = c.read(folder / "registration.json")
    c.need(len(reg["attempts"]) == len(allowed) > 0, "missing controls")
    for item in reg["attempts"]:
        trial = folder / "attempts" / item["attempt_id"]
        report = c.read(trial / "analysis.json")
        storage = report["storage"]
        transfer = trial / "archive"
        files = c.read(transfer / "data/export-receipt.json")["files"]
        raw = sum(v["bytes"] for v in files.values())
        c.need(c.file_sha(transfer / "evidence.tar.gz") ==
               c.read(transfer / "verified-transfer.json")["archive_sha256"], "changed capture")
        c.need(report["status"] == "verified" and not report["observer"]["technical_reasons"]
               and (trial / "observer.exit").read_text().strip() == "0", "incomplete observer calibration")
        records.append(dict(policy=item["quickack_variant"], generator=item["arm_a"]["generator"],
                            attempt_id=item["attempt_id"], admitted=True, analysis_sha256=c.file_sha(trial / "analysis.json")))
        peaks.append(dict(id=item["attempt_id"], raw=raw, temp=storage["retained_tmpfs_allocated_bytes"],
                          persistent=storage["maximum_ext4_consumed_bytes"],
                          disk_min=storage["minimum_ext4_free_bytes"], memory_min=storage["minimum_tmpfs_free_bytes"]))
    projected = 24 * max(r["raw"] for r in peaks)
    scratch = max(1024*c.MIB, rounded(30*max(r["temp"] for r in peaks)))
    cap = c.parent.MAX_RESULT
    c.need(3*projected <= cap, "capture projection exceeds the launcher's local envelope")
    local = max(2048*c.MIB, min(cap, rounded(4*projected)))
    persistent = max(256*c.MIB, rounded(48*max(r["persistent"] for r in peaks)))
    drain = 64*c.MIB
    budget = dict(ext4_peak_bytes=persistent, drain_reserve_bytes=drain,
                  local_peak_bytes=local, max_seconds=600, drain_seconds=30)
    c.parent.validate_budget(budget)
    c.need(min(r["disk_min"] for r in peaks) >= persistent+drain+64*c.MIB, "persistent reserve")
    c.need(min(r["memory_min"] for r in peaks) >= scratch+512*c.MIB, "memory reserve")
    c.need(shutil.disk_usage(work).free >= local+c.parent.LOCAL_FLOOR, "local reserve")
    proof = dict(schema_version=1, scope=scope, protocol_sha256=c.compose.PROTOCOL, qualified=False,
                 registration_sha256=c.file_sha(folder / "registration.json"), rows=records, peaks=peaks,
                 plain_admission_sha256=c.file_sha(settings["plain_admission"]),
                 build_receipt_sha256=built["build_receipt_sha256"], tmpfs_forecast_per_run=scratch,
                 full_raw_projection_bytes=projected, budget=budget, forecast_sha256=c.file_sha(Path(__file__)))
    return proof, built, allowed


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--scope", required=True)
    cli.add_argument("--work", type=Path, default=c.DEFAULT)
    cli.add_argument("--out", type=Path, required=True)
    args = cli.parse_args()
    base = args.work.resolve(strict=True)
    result, build, cells = admission(base, args.scope)
    c.save(args.out, result)
    verified, _ = profile.calibration_receipts(base, args.out, build, result["plain_admission_sha256"], cells)
    print("verified", sorted(verified), result["budget"], "scratch", result["tmpfs_forecast_per_run"])
