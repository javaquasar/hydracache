"""Recheck the sealed §161 primary evidence that motivates §162."""
import argparse
import json
from pathlib import Path
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path)
    parser.add_argument("result", type=Path)
    args = parser.parse_args()
    base = args.work
    repo = base.resolve().parents[2]
    previous = repo / "docs/testing/imap/0.75/od7-local-161"
    sys.path[:0] = [str(base / "tester"), str(previous)]
    from sealed import require, read, sha, load_members
    from full_plain_audit import audit
    from placement_order import replay
    from event_volume import replay as volume

    scope = base / "rplain-01-p"
    binding = read(scope / "registration.json")
    specs = [s for s in binding["attempts"] if s["cell"].startswith("e-linux-")]
    require(len(specs) == 6 and {s["replicate"] for s in specs} == {1, 2}, "six E/Linux positions")
    rows = []
    for spec in specs:
        folder = scope / "attempts" / spec["attempt_id"]
        row = audit(folder, spec)
        rows.append(row)
        print(row["attempt"], row["status"], row["reasons"], flush=True)
    order = replay(base)
    require(order == read(previous / "placement-order.json"), "placement replay disagrees")
    for row in order["rows"]:
        folder = base / row["scope"] / "attempts" / row["attempt"]
        selected = {"attempt-receipt.json"} | {f"evidence/{name}.json" for name in
                                              ("owners-initial", "owners-reference", "placement-threads-admission")}
        members, receipt = load_members(folder, selected.__contains__)
        require(members.keys() == selected and receipt["archive_sha256"] == row["archive_sha256"],
                "incomplete startup archive")
        for name, body in members.items():
            require(body == (folder / "archive/data" / name).read_bytes(), "extracted startup differs")
    server = volume(base)
    require(server == read(previous / "event-volume.json"), "server volumes disagree")
    result = dict(qualification=False, registration_sha256=sha((scope/"registration.json").read_bytes()),
                  measurements=rows, startup=order, server_volume=server)
    with args.result.open("x", encoding="utf-8") as file:
        json.dump(result, file, indent=2, sort_keys=True)
        file.write("\n")
    print("PASS", len(rows), "positions,", order["attempts"], "startups,", len(server["rows"]), "volume checks")


if __name__ == "__main__":
    main()
