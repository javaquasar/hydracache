"""Verify the repeated §210 refusal path without modifying any historical evidence."""
import argparse
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "local211"))
import d1_211 as d1
from passport212 import check

LEAVES = {189: "local-d1-01", 190: "attempt-01/local-d1-repeat", 191: "attempt-03/local-d1-repeat"}


def read(p):
    return json.loads(p.read_bytes())


def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def summarize(base, repeated):
    old = base / "section-210"
    campaigns, joins = {}, {}
    for number, leaf in LEAVES.items():
        name = f"d1-check/receipts-{number}.json"
        data = read(repeated / name)
        check((old/name).read_bytes().replace(b"\r\n", b"\n")
              == (repeated/name).read_bytes().replace(b"\r\n", b"\n"),
              "recount differs beyond line endings")
        root = base / f"section-{number}" / "d1" / leaf
        seal = data["source"]["completed_sha256"]
        check(sha(root / "completed.json") == seal and set(data["cells"]) == set(d1.CELLS),
              "old campaign source or coverage changed")
        # These sources predate the versioned schema. Check the same guard as the binding.
        completed = d1.read_pin(root / "completed.json", seal)
        check(completed.get("schema_version") != d1.VERSION, "old receipt unexpectedly from v2")
        for key, cell in data["cells"].items():
            check(cell["local_p99_ns"] is None and cell["admitted"] is False
                  and cell["reference"]["cell"] == key and cell["reference"]["completed_sha256"] == seal
                  and {"aa_bounds_failed", "allocation_not_observed"} <= set(cell["withheld"]),
                  "historical D1 promoted")
        campaigns[number] = dict(completed_sha256=seal, cells=len(data["cells"]),
                                 admitted=0, version2=False, all_failed_aa=True,
                                 ab_failed=sum(not c["ab"]["observed_bounds_passed"]
                                               for c in data["cells"].values()))

    for attempt, count, ids, disk in (("04", 6, 8197, "02"), ("05", 3, 6896, "03")):
        name = f"joined-{attempt}.json"
        check((old/name).read_bytes() == (repeated/name).read_bytes(), "changed join")
        group = read(repeated/name)
        stop = group["interruption"]
        confirmed = stop["confirmed_ids"]
        check(len(group["cells"]) == count and group["r9_complete"] is False
              and group["release_eligible"] is False and confirmed == sorted(set(confirmed))
              and len(confirmed) == ids, "lost historical interruption")
        journal = base/"section-189"/"d1"/f"fsync-{disk}"
        sync = read(journal/"fsync.json")
        raw = journal/"samples.csv"
        check(sha(journal/"fsync.json") == group["journal_sha256"]
              and sha(raw) == sync["evidence_sha256"] and sync["payload_bytes"] == 4096
              and sync["method"] == "sequential_write_then_File::sync_data", "journal source")
        rows = [tuple(map(int, row.split(","))) for row in raw.read_text().splitlines()]
        check(len(rows) == 10_000 and all(i == j and v > 0 for j, (i, v) in enumerate(rows)),
              "journal order")
        rank = sorted(v for i, v in rows)[9899]
        for key, row in group["cells"].items():
            check(row["get_rank"] == 9900 and row["get_samples"] == 10000
                  and row["d1_reference"]["cell"] == key
                  and row["d1_completed_sha256"] == campaigns[189]["completed_sha256"]
                  and row["fsync_p99_ns"] == rank == sync["p99_ns"]
                  and "stopped_group" in row["withheld"]
                  and all(row[x] is None for x in ("local_p99_ns", "budget_ns", "margin_ns", "verdict")),
                  "historical stop, journal or source")
        joins[attempt] = dict(cells=count, confirmed=len(confirmed), stage=stop["stage"],
                              slot_stops=stop["slot_stops"], journal_p99_ns=rank, admitted=0,
                              registration_sha256=group["registration_sha256"], sha256=sha(repeated/name))
    check(joins["04"]["registration_sha256"] != joins["05"]["registration_sha256"], "registration reuse")
    mutations = sum(map(len, read(repeated/"verify-join.json").values()))
    independent = read(repeated/"independent.json")
    negatives = len(independent["negative_controls_rejected_by_independent_reader"])
    check((mutations, negatives) == (22, 15) and independent["get_cells_recounted"] == 9,
          "negative control count")
    return dict(campaigns=campaigns, joins=joins, primary_controls=mutations,
                independent_controls=negatives, release_eligible=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pipeline_base", type=Path)
    parser.add_argument("repeated", type=Path)
    args = parser.parse_args()
    print(json.dumps(summarize(args.pipeline_base, args.repeated), indent=2))
