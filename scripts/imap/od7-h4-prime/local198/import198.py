"""Independent offline import of CPU evidence from the C1 fixture."""
import argparse
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent / "local194"), str(HERE.parent / "local197")]
import reader as c1
from anchors197 import digest, require
from edges197 import FIELDS, check_snapshot, import_pair, require_key, signature
from snapshot197 import cpu_list


def pinned(path, sha256):
    require_key(sha256)
    require(path.is_file() and not path.is_symlink(), f"missing or linked receipt {path.name}")
    contents = path.read_bytes()
    require(digest(contents) == sha256, f"hash mismatch {path.name}")
    return c1.parse(contents)


def roster_for(placement, grid):
    require(placement["schema_version"] == 1 and placement["variant"] == "C"
            and placement["leader"] == grid["leader_slot"] == 2
            and placement["term"] == grid["term"] == 1
            and placement["map_sha256"] == grid["map_sha256"] == c1.R11
            and placement["registration_sha256"] == grid["registration_sha256"],
            "placement registration or role")
    expected = {"client": {"pid": placement["controller_pid"],
                           "start_ticks": placement["controller_start_ticks"],
                           "main_cpu": placement["controller_cpu"], "grid": []}}
    members = c1.by_slot(grid["members"], "grid")
    for slot, member in c1.by_slot(placement["members"], "placement").items():
        registered = members[slot]
        require(member["pid"] == registered["pid"]
                and member["connection_generation"] == registered["connection_generation"],
                "placement member or connection")
        expected[f"member-{slot}"] = {
            "pid": member["pid"], "start_ticks": member["pid_start_ticks"],
            "main_cpu": placement["controller_cpu"],
            "grid": sorted([{"tid": t["tid"], "start_ticks": t["start_ticks"]}
                            for t in member["grid_group"]], key=lambda t: t["tid"]),
        }
    return expected


def fixture_context(root, diag, block, series, grid, placement, limits):
    index = block["index"]
    folder = root / f"block-{index:03}" / "c1-off"
    local = c1.read(folder / "h6-block.json")
    window = c1.read(diag / f"window-{index:03}-measurement.json")
    gate = c1.read(diag / f"h4-gate-{2*index:03}.json")
    clock = window["clock"]
    identity = window["clock_identity"]
    require(clock["start_lead_ns"] == 20_000_000, "unexpected clock start lead")
    require(series["position"] == "aa" and local["marked"] is False
            and block["marked"] is False and gate["epoch"] == 2*index
            and gate["enabled"] is False, "ordinary C1 OFF block required")
    roster = roster_for(placement, grid)
    by_slot = c1.by_slot(local["connections_before"], "connections before")
    for slot, side in by_slot.items():
        client = roster["client"]
        member = roster[f"member-{slot}"]
        task = side["grid_thread"]
        require(side["controller_pid"] == client["pid"] and side["pid"] == member["pid"]
                and {"tid": task["tid"], "start_ticks": task["start_ticks"]} in member["grid"],
                "connections differ from placement")
        member["main_cpu"] = cpu_list(side["process_cpu_list"])
    require(all(cpu_list(side["controller_cpu_list"]) == roster["client"]["main_cpu"]
                for side in by_slot.values()), "client CPU identity")
    return dict(binding=dict(kind="diagnostic", position="aa", index=index,
                             leader=2, term=1, registration_sha256=series["run_id"],
                             fixture_sha256=series["fixture_sha256"], map_sha256=grid["map_sha256"],
                             plan_sha256=block["plan_sha256"],
                             boot_sha256=digest((identity["boot_id"]+"\n").encode("ascii")),
                             time_namespace=identity["time_namespace"], clock=identity["clock"],
                             roster=roster),
                connected_ns=max(t["sampled_mono_ns"] for t in by_slot.values()),
                bridge_ns=clock["bridge_before_ns"], start_ns=clock["start_mono_ns"],
                drain_ns=window["drain_completed_observed_mono_ns"],
                gate_ns=gate["request_started_mono_ns"],
                after_ns=min(t["sampled_mono_ns"] for t in local["connections_after"]),
                **{name:block["issue"][name] for name in ("issued", "warm", "scored", "drained")},
                **limits)


def checked_event(row, operation, index):
    requested, answered = (row[k].encode("utf-8") for k in ("request", "response"))
    require(not any(ch in line for ch in (b"\n", b"\r") for line in (requested, answered)),
            "expected one JSON line per event")
    req, resp = c1.parse(requested), c1.parse(answered)
    expected_keys = {"op", "index"} | (
        {"binding", "limits"} if operation == "init" else
        {"context"} if operation == "flush" else set()
    )
    require(set(req) == expected_keys and req["op"] == operation and type(req["index"]) is int
            and req["index"] == index, "operation order or index")
    require(resp["ok"] is True and resp["request_sha256"] == digest(requested), "request/response binding")
    require_key(resp["sha256"])
    points = [row["sent_ns"], resp["started_ns"], resp["finished_ns"], row["ack_ns"]]
    require(all(type(n) is int and n > 0 for n in points)
            and points == sorted(points) and points[1] < points[2], "event timestamps")
    return req, resp, points


def checked_journal(folder, path, sha256, index):
    # The paths are generated from the required roster, never accepted from the input.
    target = folder / path
    require(not target.parent.is_symlink(), "linked block directory")
    journal = pinned(target, sha256)
    ops = ("init",) if index == 0 else ("before", "after", "flush")
    require(journal["schema_version"] == 1 and journal["error"] is None
            and len(journal["events"]) == len(ops), "incomplete controller journal")
    return [checked_event(row, op, index) for row, op in zip(journal["events"], ops, strict=True)]


def verify_preflight(preflight, binding, response, limits):
    require(preflight["started_ns"] == response["started_ns"]
            and preflight["finished_ns"] == response["finished_ns"], "preflight timing")
    a, z = preflight["started_ns"], preflight["finished_ns"]
    embedded = {"schema_version": 1, "side": "before", "binding_sha256": signature(binding),
                "snapshot": preflight}
    # The preflight has its own interval. It is not a measurement boundary.
    sandbox = dict(binding=binding, connected_ns=a, start_ns=z, bridge_ns=z,
                   **limits)
    tasks = check_snapshot(sandbox, "before", embedded)
    require(all(row[f] is not None for _, _, row in tasks.values() for f in FIELDS),
            "missing preflight counter")
    groups = {group for _, group, _ in tasks.values()}
    for group in groups:
        if group == "client" or group.endswith("/grid"):
            scoped = [row for _, g, row in tasks.values() if g == group]
            require(sum(r["cpu_ns"] for r in scoped) > 0
                    and sum(r["timeslices"] for r in scoped) > 0, "inactive preflight group")


def verify_block(folder, journal, index, initial, expected_context, previous, last_connection=None):
    before, after, flush = journal
    ctx = flush[0]["context"]
    binding, limits = initial["binding"], initial["limits"]
    require(ctx["binding"] == dict(binding, index=index)
            and {key: ctx[key] for key in limits} == limits, "foreign block context")
    if expected_context is not None:
        require(ctx == expected_context, "CPU context differs from verified fixture")
    require(previous <= before[2][0] and ctx["connected_ns"] <= before[2][0]
            and before[2][3] <= ctx["bridge_ns"]
            and ctx["drain_ns"] <= after[2][0] and after[2][3] <= ctx["gate_ns"]
            and after[2][3] <= flush[2][0], "controller crosses boundary")
    require(ctx["after_ns"] <= flush[2][0]
            and (last_connection is None or last_connection <= flush[2][0]),
            "flush starts before connection observations finish")
    require(not folder.is_symlink(), "linked pair directory")
    for (req, resp, _), name in zip((before, after), ("before.json", "after.json"), strict=True):
        receipt = pinned(folder / name, resp["sha256"])
        state = receipt["snapshot"]
        require(req["op"] == receipt["side"] and all(state[k] == resp[k] for k in ("started_ns", "finished_ns")),
                "response differs from stored receipt")
        require(all(t[f] is not None for p in state["processes"].values() for t in p["tasks"] for f in FIELDS),
                "missing snapshot counter")
    result = import_pair(folder, flush[1]["sha256"], signature(ctx))
    require(all(g["complete_and_moving"] for group, g in result["groups"].items()
                if group == "client" or group.endswith("/grid")), "unusable client or grid group")
    return result, flush[2][3]


def import_run(folder, index_sha256, init_sha256, kind, evidence=None):
    require_key(init_sha256)
    block_ids = range(1, 9)
    index = pinned(folder / "index.json", index_sha256)
    expected_names = {"init.json"} | {f"{i:03}/controller.json" for i in block_ids}
    require(set(index) == expected_names, "controller index inventory")
    initial, resp, first = checked_journal(folder, "init.json", index["init.json"], 0)[0]
    require(resp["request_sha256"] == init_sha256 and initial["binding"]["index"] == 1
            and initial["binding"]["kind"] == kind, "independent init pin or kind")
    limits = initial["limits"]
    require(set(limits) == {"max_sweep_ns", "max_extra_ns"}
            and all(type(n) is int and n > 0 for n in limits.values()), "invalid limits")
    require(folder.is_dir() and not folder.is_symlink(), "invalid CPU export directory")
    preflight = pinned(folder / "preflight.json", resp["sha256"])
    verify_preflight(preflight, initial["binding"], resp, limits)
    contexts = {}
    last_connections = {}
    replay = None
    if evidence is not None:
        root, diag, series_sha, server_sha, fixture_sha, placement_sha = evidence
        replay = c1.series_run(root, diag, series_sha, server_sha, fixture_sha)
        require(replay["position"] == "aa", "ordinary C1 A/A series required")
        series = pinned(root / "h6-series.json", series_sha)
        require(series["cpu198_index_sha256"] == index_sha256, "fixture CPU index pin")
        grid = pinned(root / "grid.json", series["base_files"]["grid.json"])
        placement = pinned(root / "placement.json", placement_sha)
        contexts = {b["index"]: fixture_context(root, diag, b, series, grid, placement, limits)
                    for b in replay["blocks"]}
        for ref in series["blocks"]:
            i = ref["index"]
            block = pinned(root / f"block-{i:03}" / "c1-off" / "h6-block.json", ref["sha256"])
            last_connections[i] = max(row["sampled_mono_ns"] for row in block["connections_after"])
    require(kind == "synthetic" and not contexts or kind == "diagnostic" and len(contexts) == 8,
            "missing independently verified fixture")
    reports = []
    previous = first[3]
    for i in block_ids:
        path = f"{i:03}/controller.json"
        journal = checked_journal(folder, path, index[path], i)
        result, previous = verify_block(folder / f"{i:03}" / "pair", journal, i, initial,
                                        contexts.get(i), previous, last_connections.get(i))
        reports.append(result)
    return dict(schema_version=1, valid=True, kind=kind, release_eligible=False,
                new_load_admitted=False, aa_passed=None if replay is None else replay["passed"],
                index_sha256=index_sha256, init_sha256=init_sha256, blocks=reports)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    for name in ("synthetic", "live"):
        cli = modes.add_parser(name)
        cli.add_argument("folder", type=Path)
        cli.add_argument("--index-sha256", required=True)
        cli.add_argument("--init-sha256", required=True)
        if name == "live":
            cli.add_argument("--evidence", type=Path, required=True)
            cli.add_argument("--diag", type=Path, required=True)
            for key in ("series", "server", "fixture", "placement"):
                cli.add_argument(f"--{key}-sha256", required=True)
    args = parser.parse_args()
    evidence = None if args.mode == "synthetic" else (
        args.evidence, args.diag, args.series_sha256, args.server_sha256,
        args.fixture_sha256, args.placement_sha256)
    try:
        result = import_run(args.folder, args.index_sha256, args.init_sha256,
                            "synthetic" if evidence is None else "diagnostic", evidence)
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError) as error:
        print(json.dumps({"valid": False, "error": str(error), "new_load_admitted": False}))
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())

