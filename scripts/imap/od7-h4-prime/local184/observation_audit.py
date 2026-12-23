"""Independent, file-only recount of §184 local refusals and observation windows."""
import argparse
import csv
from hashlib import sha256
import json
from pathlib import Path

ABSENCES = ["member_processes", "generator_process", "reactor_placement", "timer_placement",
            "live_owner_map", "member_generations", "leader_and_term", "six_shaped_routes",
            "participant_clocks", "member_storage", "fresh_calibration", "issue_grant"]


def require(expression, name):
    if not expression:
        raise ValueError(name)


def read(path):
    return json.loads(path.read_bytes())


def tally(spec, path):
    key = spec["position"]
    folder = path / key
    expected = sha256(json.dumps(spec, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    lines = (folder / "events.jsonl").read_bytes().splitlines()
    require(len(lines) == 4, "incomplete local observations")
    records = []
    previous = "0"*64
    for line, step in zip(lines, ["registration", "before_warmup", "preparing_first_warmup",
                                  "preparing_first_warmup"], strict=True):
        row = json.loads(line)
        require(row["position"] == key and row["specification"] == expected and row["edge"] == step
                and row["previous"] == previous, "observation chain")
        previous = sha256(line).hexdigest()
        records.append(row)
    claim, start, end, stop = records
    require(claim["scope"] == "no_issue" and stop["state"] == "refused" and stop["reasons"] == ABSENCES,
            "unexpected local state")
    require(start["stop"] is False and end["stop"] is False and end["slot"] == 2, "first ID")
    a, b = start["observed"], end["observed"]
    for field in ("pid", "start_ticks", "netns", "allowed", "clk_tck"):
        require(a[field] == b[field], "controller changed")
    require(b["clock_ns"] > a["clock_ns"] and b["user_ticks"] >= a["user_ticks"] and
            b["system_ticks"] >= a["system_ticks"] and a["clk_tck"] == 100, "process clocks")
    bags = []
    for frame in (a, b):
        require(frame["scope"] == "controller_only" and set(range(8)).issubset(frame["allowed"]),
                "local scope")
        require(set(frame["volumes"]) == {"evidence", "temporary", "persistent"}, "storage roster")
        for key2, mount in frame["volumes"].items():
            require(2**26 <= mount["available"] <= mount["total"] and
                    mount["device"] == a["volumes"][key2]["device"], "storage continuity")
            bags.append(mount["available"])
    outcome = read(folder / "receipt.json")
    require(outcome == dict(position=key, specification=expected, state="refused",
                            checkpoint=stop["edge"], reasons=stop["reasons"], event_hash=previous,
                            issued_gets=0, execution_authorized=False), "terminal mismatch")
    return dict(position=key, branch=spec["binding"]["kind"], clk_tck=b["clk_tck"],
                observation_interval_ns=b["clock_ns"]-a["clock_ns"],
                unique_devices=len({r["device"] for r in b["volumes"].values()}),
                min_free_bytes=min(bags), first_owner=end["slot"], missing=len(ABSENCES),
                issue="refused", issued_gets=0, chain=previous), outcome


def audit(registration, folder, out):
    registered = read(registration)["branches"]
    specs = [spec for kind in registered for spec in registered[kind]["positions"]]
    require(len(specs) == 29 and {s["position"] for s in specs} ==
            {p.name for p in folder.iterdir() if p.is_dir()}, "positions")
    rows, results = zip(*(tally(s, folder) for s in specs))
    require(list(results) == read(folder / "refusals.json"), "aggregate differs")
    with out.open("x", encoding="utf8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    print("verified", len(rows), "positions, minimum free", min(r["min_free_bytes"] for r in rows))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("registration", type=Path)
    cli.add_argument("folder", type=Path)
    cli.add_argument("output", type=Path)
    args = cli.parse_args()
    audit(args.registration, args.folder, args.output)
