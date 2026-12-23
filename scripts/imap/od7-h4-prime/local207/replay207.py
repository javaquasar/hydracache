"""Replay the three model layers and the hash-pinned historical controls."""
import csv
import json
from pathlib import Path
import sys

import admission207 as a
import history207
import independent207
from negative207 import negative
import publication207


def write(path, data):
    with path.open("x", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False)
        f.write("\n")


def export(dest):
    dest.mkdir(parents=True, exist_ok=False)
    report = a.replay()
    write(dest / "source-replay.json", report)
    write(dest / "assumptions.json", a.model(report))
    good = a.evaluate(a.model(report), report)
    a.need(good["status"] == "complete", "fixture")
    write(dest / "admission.json", good)
    bad = negative(report)
    write(dest / "negative.json", bad)
    with (dest / "rejections.csv").open("x", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(("case", "reason", "status", "publishable"))
        for key, row in bad.items():
            writer.writerow((key, row["reason"], row["status"], row["publishable"]))
    history207.export(dest)
    publication207.export(dest)
    independent207.export(dest)
    other = json.loads((dest / "independent-arithmetic.json").read_bytes())
    for key, row in good["cells"].items():
        peer = other["cells"][key]
        pair = peer["paired"]
        a.need(all(pair[n] == row[n] for n in ("margin_ns", "budget_ns", "local_ns")) and
               pair["rtt_ns"] == row["idle_ns"] and peer["member_p99_ns"] == row["get_ns"] and
               peer["loaded_instead_of_idle"]["rtt_ns"] == row["loaded_ns"] and
               (pair["verdict"] == "within_budget") == (row["verdict"] == "pass"), key)
    pub = json.loads((dest / "publication-results.json").read_bytes())
    a.need(all(not row["publishable"] and not row["release_eligible"] and
               row["hypothetical_complete"] == (key == "model_complete_at_limits")
               for key, row in pub.items()), "publication")
    counts = dict(synthetic_inputs=len(report["input_sha256"]), negative_admission_cases=len(bad),
                  publication_cases=len(pub), eligible=0, independent_matches=len(good["cells"]),
                  margins_ns=[good["cells"][k]["margin_ns"] for k in a.KEYS],
                  phase_pairs_per_direction=report["phase_slots_per_direction"],
                  flips=other["verdict_flips"], scope="model_only")
    write(dest / "verification.json", counts)
    print(json.dumps(counts))


if __name__ == "__main__":
    export(Path(sys.argv[1]))
