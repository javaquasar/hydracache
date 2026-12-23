"""Cross-check historical full B/Linux A/A through both clean and legacy input contracts."""
from pathlib import Path
import sys
import json
import argparse

import bridge
import controller as ctl

def audit_legacy(repo):
    base = repo/"target/od7-pipeline-075/section-161"
    build = ctl._read(base/"build-plain-04/build-receipt.json")
    ledger = ctl._read(repo/"docs/testing/imap/0.75/od7-local-161/accounting.json")["details"]
    rows = [r for r in ledger if r["scope"]=="raa-01-p"]
    ctl.need(len(rows)==4, "incomplete historical A/A set")
    reports = []
    for row in rows:
        stage = base/row["scope"]
        name = row["attempt"]
        folder = stage/"attempts"/name
        spec = ctl._read(folder/"passport.json")["attempt"]
        archive = folder/"archive"
        ctl.need(ctl.file_sha(folder/"analysis.json")==row["analysis_sha256"] and
                 ctl.file_sha(archive/"evidence.tar.gz")==row["archive_sha256"],"different receipt")
        # No registration or command dispatch. Reuse the full verifier on the historical inputs only.
        out = bridge.audit_full(stage,spec,build)
        saved = ctl._read(folder/"analysis.json")
        traffic = out["traffic"]
        for key in ("status","six_p99","cpu_ticks_by_process","sensors","manifest_sha256","prime_blocks"):
            ctl.need(ctl.digest(out[key])==ctl.digest(saved[key]), "legacy mismatch "+key)
        ctl.need(saved["traffic"]["block_counts"]==traffic["block_counts"],"traffic")
        reports.append(dict(attempt=name, archive_sha256=row["archive_sha256"], legacy_status=out["status"],
                            cpu=out["cpu_ticks_by_process"], p99=out["six_p99"], windows=traffic["block_counts"]))
        print(name, out["status"], traffic["block_counts"],flush=True)
    return dict(historical_only=True, admitted_to_new_series=False, qualification=False, position_checks=reports)

if __name__=="__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("out",type=Path)
    args = cli.parse_args()
    ctl._write(args.out,audit_legacy(ctl.ROOT))
