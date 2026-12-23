"""Cross-check §181 marker input windows against independent process and raw file receipts."""
from collections import Counter
import csv
from pathlib import Path
import json
import sys
import phase_cost as pc


def read(path):
    return json.loads(path.read_bytes())


def check_windows(p_dir, tester, replay, dest):
    with (p_dir / "process.csv").open("r", encoding="utf-8", newline="") as stream:
        costs = {(v["attempt"], int(v["block"]), int(v["role"][1])): v
                 for v in csv.DictReader(stream) if v["written"]}
    inputs = read(tester)["tsv"]
    pc.require(len(costs) == 48 and len(inputs) == 2, "independent controls")
    expected = {key[0] for key in costs} | set(inputs)
    groups = read(replay / "report.json")
    pc.require(len(expected) == len(groups) == 6 and {t["tag"] for t in groups} == expected,
               "incomplete replay")
    ledger = []
    observed = [Counter(), Counter()]
    seen = set()
    for entry in groups:
        tag = entry["tag"]
        complete = tag in inputs
        pc.require(read(replay / (tag + ".json")) == entry and len(entry["windows"]) == 12,
                   "inconsistent run summary")
        if complete:
            files = inputs[tag]
            pc.require(len(files) == len(entry["raw_files"]) == 3 and
                       {r["name"] for r in entry["raw_files"]} == set(files), "missing raw TSV")
            for raw in entry["raw_files"]:
                external = files[raw["name"]]
                pc.require(all(external[key] == raw[key] for key in ("bytes", "sha256")),
                           "unverified raw input")
        for w in entry["windows"]:
            slot, block = w["slot"], w["block"]
            key = tag, block, slot
            pc.require(key not in seen and slot in range(3), "repeat slot")
            seen.add(key)
            pc.require(sum(w["events"].values()) == w["rows"] > 0, "row count")
            observed[int(complete)].update(w["events"])
            if complete:
                pc.require(w["rows"] == w["receipt_rows"] and w["bytes"] == w["receipt_bytes"],
                           "raw scope")
            else:
                e = costs.pop(key)
                pc.require(w["rows"] == w["exported_rows"] and all(w[field] == int(e[name]) for field, name in
                    (("epoch","epoch"), ("pid","pid"), ("receipt_rows","written"),
                     ("receipt_bytes","bytes_delta"), ("rows","exported"))), "P window identity")
            folder = replay / f"{tag}-b{block:02}-s{slot}"
            checked = read(folder / "verified.json")
            pc.require(checked == dict(w, source_archive_sha256=entry["archive_sha256"]),
                       "verified window differs from report")
            pc.require(read(folder / "run.json")["exit_code"] == 0, "failed run")
            nr = Counter()
            for r in w["runs"]:
                label = r["mode"]
                nr[label] += 1
                pc.require(w["sha256"] == r["sha256"] and r["rows"] == w["rows"], "output differs")
                data = (folder / r["sample_file"]).read_bytes()
                pc.require(pc.old.digest(data) == r["samples_sha256"], "sample digest")
                samples = list(map(int, data.splitlines()))
                pc.require(len(samples) == r["samples"] and pc.quantile(samples) == r["p99_ns"],
                           "p99 error")
            pc.require(nr == Counter({m: 3 if complete else 1 for m in ("legacy", "buffer162", "packed")}),
                       "missing mode or round")
            ledger.append(dict(attempt=tag,scope="raw" if complete else "export",block=block,slot=slot,
                epoch=w["epoch"],written=w["receipt_rows"],written_bytes=w["receipt_bytes"],
                input_rows=w["rows"],input_bytes=w["bytes"],sha256=w["sha256"],
                runs=len(w["runs"]),samples=sum(r["samples"] for r in w["runs"])))
        if complete:
            for slot in range(3):
                rows = [w for w in entry["windows"] if w["slot"] == slot]
                raw = files[f"raw/member-{slot}/od7-read-trace.tsv"]
                pc.require(len(rows) == 4 and sum(w["rows"] for w in rows) == raw["lines"] and
                           sum(w["bytes"] for w in rows) == raw["bytes"], "incomplete slot")
    pc.require(not costs and [len(c) for c in observed] == [10, 16] and
               [sum(c.values()) for c in observed] == [3489670, 2761202], "unexpected coverage")
    pc.old.table(dest, ledger)
    print("verified projections, raw rows, windows, mode runs, samples:",
          *(sum(c.values()) for c in observed), len(ledger),
          sum(v["runs"] for v in ledger), sum(v["samples"] for v in ledger))


if __name__ == "__main__":
    check_windows(*map(Path, sys.argv[1:]))
