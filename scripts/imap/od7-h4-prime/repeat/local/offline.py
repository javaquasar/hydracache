"""Reproduce the local §162 results from a restored evidence bundle, without a running server."""
import argparse
from datetime import datetime
import hashlib
import json
from pathlib import Path
import sys
import tempfile

import replay_start
import summarize
from audit import campaign_audit, local_audit


def read(path):
    return json.loads(path.read_bytes())


def need(ok, reason):
    if not ok:
        raise ValueError(reason)


def sha(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def replay(root, output):
    output.mkdir()
    temp = output / "tmp"
    temp.mkdir()
    tempfile.tempdir = str(temp.resolve())
    work = root / "target/od7-pipeline-075/section-162"
    prior = work.parent / "section-161"
    docs = root / "docs/testing/imap/0.75/od7-local-162"
    local = Path(__file__).resolve().parent
    t = read(work / "registration-matrix.json")
    s = read(work / "registration-timer.json")
    need(t["protocol"] == sha(docs / "PROTOCOL.md") and s["protocol"] == sha(docs / "STARTUP-TIMER.md"),
         "protocol differs")
    for suite in (t, s):
        for name, digest in suite["pins"].items():
            need(sha(local / name) == digest, "program differs: " + name)
    count = 0
    before = datetime.fromisoformat(s["utc"])
    for spec in s["matrix"]:
        row = read(work / "runs" / (spec["tag"]+".json"))["receipt"]
        need(before <= datetime.fromisoformat(row["started"]) <= datetime.fromisoformat(row["finished"]),
             "timer order differs")
        before = datetime.fromisoformat(row["finished"])
    for n, group, mask in ((4,"02","s-observe-*"), (6,"03","s-barrier-*"), (10,"04","z*")):
        files = sorted((work / "runs").glob(mask+".tar.gz"))
        need(len(files) == n, "wrong startup census")
        for path in files:
            actual = replay_start.replay(path)
            expected = read(work / ("start-"+group) / (actual["tag"]+".json"))
            need(actual == expected, "start differs: " + actual["tag"])
            count += 1
    short = []
    for tag in ("plain-smoke-01", "t-short-legacy-01", "t-short-buffered-01"):
        row = local_audit.attempt(work / "runs" / (tag+".tar.gz"))
        need(row["status"] == "verified" and row["measured"] == 4096 and row["warmup"] == 1084 and
             row["archive_sha256"] == read(work / "runs" / (tag+".json"))["sha256"], "short replay differs")
        short.append(tag)
    audited = output / "audits"
    checked = campaign_audit.audit(work, prior, audited)
    need(not any(row["status"] in ("unissued", "audit_rejected") for row in checked["rows"]),
         "missing trial or rejected evidence")
    reports = output / "results"
    reports.mkdir()
    summarize.timer_table(work, reports)
    summarize.recorder_table(work, audited, reports)
    import tails
    tails.run(work, reports / "recorder.json", reports / "tails.json")
    reports_hashes = {}
    for name in ("startup.json", "recorder.json", "tails.json"):
        reports_hashes[name] = sha(reports / name)
        need(reports_hashes[name] == sha(docs / name), "different reconstructed report: "+name)
    need(len(list((work / "runs").glob("*.tar.gz"))) == count+len(short)+len(checked["rows"]),
         "uncounted primary archives")
    summary = dict(qualification=False, starts=count, short=len(short), registered_full=len(checked["rows"]),
                   statuses={label:sum(r["status"] == label for r in checked["rows"])
                             for label in ("technical_stop", "verified", "not_admitted")},
                   comparison_pairs=len(checked["comparisons"]), reports_sha256=reports_hashes)
    summarize.save(output / "replay.json", summary)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("restored", type=Path)
    cli.add_argument("output", type=Path, help="new directory for recomputed tables and checks")
    args = cli.parse_args()
    replay(args.restored.resolve(strict=True), args.output.resolve())
