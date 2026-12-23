"""Audit the registered local recorder matrix after the measurement process exits."""
import argparse
from datetime import datetime
import json
from pathlib import Path
import tarfile

from compare import compare
from historical_schedule import check_reference
from local_audit import attempt, check, sha


def read(path):
    return json.loads(path.read_bytes())


def save(path, result):
    with path.open("x", encoding="utf-8") as file:
        json.dump(result, file, indent=2, sort_keys=True)
        file.write("\n")


def expected_rows():
    forward = [(mask, mode, False) for mask in ("off", "sdk", "server", "both")
               for mode in ("legacy", "buffered")]
    reverse = [(mask, mode, True) for mask in ("both", "server", "sdk", "off")
               for mode in ("buffered", "legacy")]
    return forward + reverse


def shape_stops(row):
    return row["status"] in {"unissued", "technical_stop", "audit_rejected"}


def audit(work, previous, output):
    output.mkdir()
    registration = work / "registration-matrix.json"
    controls = read(registration)
    base = Path(__file__).resolve().parents[1]
    repo = base.parents[4]
    for name in ("audit/compare.py", "audit/historical_schedule.py", "audit/local_audit.py", "run.py"):
        check(sha((base / name).read_bytes()) == controls["pins"][name], "controller or reader pin differs")
    protocol_path = repo / "docs/testing/imap/0.75/od7-local-162/PROTOCOL.md"
    check(sha(protocol_path.read_bytes()) == controls["protocol"], "protocol pin differs")
    matrix = controls["matrix"]
    check([(r["mask"], r["mode"], r["rev"]) for r in matrix] == expected_rows(), "wrong matrix")
    check(len({r["tag"] for r in matrix}) == len(matrix), "duplicate registered name")
    rows, pairs = [], {}
    previous_finish = datetime.fromisoformat(controls["utc"])
    for spec in matrix:
        tag = spec["tag"]
        path = work / "runs" / (tag + ".tar.gz")
        if not path.is_file():
            rows.append(dict(spec, status="unissued"))
            continue
        try:
            row = attempt(path)
            check(row["tag"] == tag and row["mode"] == spec["mode"] and row["mask"] == spec["mask"]
                  and row["order"] == ("BAABABBA" if spec["rev"] else "ABBABAAB") and row["shape"] == "full",
                  "registered dimensions differ")
            with tarfile.open(path, "r:gz") as archive:
                def load_archive(name):
                    return json.load(archive.extractfile(name))
                receipt = load_archive("receipt.json")
                start, finish = (datetime.fromisoformat(receipt[k]) for k in ("started", "finished"))
                check(previous_finish <= start <= finish, "overlap or chronological reordering")
                previous_finish = finish
                check(receipt["overlay_sha256"] == controls["overlay"], "unknown runtime overlay")
                if not shape_stops(row):
                    ref = load_archive("reference.json")
                    plan = load_archive("evidence/plan.json")["slots"]
                    checked = check_reference(ref, previous, spec["mask"], row["order"], "full", plan)
                    row["historical_schedule"] = checked
                    check(row["measured"] == 98_304 and row["warmup"] == 8192, "wrong measurement population")
                    for role, count in (("all", 49152), ("follower_slot_0", 16500), ("follower_slot_1", 16324)):
                        check(all(x["count_per_arm"] == count for x in row["six_p99"][role].values()),
                              "wrong denominator")
                    pairs.setdefault((spec["rev"], spec["mask"]), {})[spec["mode"]] = row
        except (ValueError, KeyError, TypeError, OSError, tarfile.TarError) as error:
            row = dict(tag=tag, status="audit_rejected", reason=str(error), qualification=False)
        save(output / (tag + ".json"), row)
        rows.append(dict(spec, status=row["status"], reason=row.get("reason"),
                         archive_sha256=row.get("archive_sha256")))
        print(tag, row["status"], row.get("reason", ""), flush=True)
    paired = []
    for (rev, mask), values in sorted(pairs.items()):
        if values.keys() != {"legacy", "buffered"}:
            continue
        paired.append(dict(reverse=rev, mask=mask, **compare(values["legacy"], values["buffered"])))
    summary = dict(qualification=False, registration_sha256=sha(registration.read_bytes()),
                   rows=rows, comparisons=paired, complete=all(not shape_stops(r) for r in rows))
    save(output / "summary.json", summary)
    return summary


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("work", type=Path)
    cli.add_argument("previous", type=Path)
    cli.add_argument("output", type=Path)
    args = cli.parse_args()
    result = audit(args.work, args.previous, args.output)
    if not result["complete"]:
        raise SystemExit(2)
