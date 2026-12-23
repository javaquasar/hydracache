"""Publish the one-shot placement receipt before the local §195 C1 barrier."""

import argparse
import json
import os
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "local194"))
from reader import R11, hex_digest, read, require, role_hash, verify_connect

CPUS = set(range(8))
GRID_COMM = "hydracache-grid"


def publish(path, payload):
    with path.open("x", encoding="utf-8", newline="\n") as out:
        json.dump(payload, out, indent=2)
        out.write("\n")


def wait_for_controller(root, deadline, controller_pid):
    while time.monotonic() < deadline:
        try:
            pid = int((root / "controller.pid").read_text())
        except (FileNotFoundError, ValueError):
            pid = None
        if pid is not None and (root / "grid.json").is_file():
            return pid
        if controller_pid is not None:
            os.kill(controller_pid, 0)
        time.sleep(0.025)
    raise TimeoutError("no controller placement request")


def registration(root, now):
    grid = read(root / "grid.json")
    role = read(root / "role.json")
    require(grid["schema_version"] == 1 and grid["leader_slot"] == 2 and grid["term"] == 1
            and grid["quorum_ok"] is True, "expected leader 2 in term 1")
    require(role["release_eligible"] is False and role["leader_slot"] == 2
            and role["diagnostic_role_sha256"] == role["r11_projection_sha256"]
            == grid["map_sha256"] == role_hash(grid, 2) == R11, "expected R11 role and map")
    run_id = grid["registration_sha256"]
    require(hex_digest(run_id) and hex_digest(grid["build_sha256"]), "invalid grid identity")
    members = verify_connect(root, grid, now)
    for slot, member in members.items():
        require(grid["members"][slot]["slot"] == slot
                and type(member["pid"]) is int and member["pid"] > 1
                and member["connection_generation"] == 75001 + slot
                and member["quickack_variant"] == "E" and member["hc2_connections"] == 1,
                "unexpected slot, generation or connection count")
    return grid, members


def stat(path):
    _, fields = path.read_text().rsplit(")", 1)
    fields = fields.split()
    return {"state": fields[0], "ppid": int(fields[1]), "start_ticks": int(fields[19])}


def grid_tasks(process):
    result = {}
    for task in (process / "task").iterdir():
        try:
            if (task / "comm").read_text().rstrip("\n") == GRID_COMM:
                status = stat(task / "stat")
                require(status["state"] not in ("Z", "X") and status["start_ticks"] > 0,
                        "grid task is not live")
                result[int(task.name)] = status["start_ticks"]
        except FileNotFoundError:
            continue
    return result


def prepare(root, controller, *, proc=Path("/proc"), get_affinity=None, set_affinity=None,
            now=None):
    get_affinity = get_affinity or os.sched_getaffinity
    set_affinity = set_affinity or os.sched_setaffinity
    now = now or time.monotonic_ns
    require(controller > 1 and not (root / "placed").exists(), "invalid placement request")
    grid, members = registration(root, now())
    controller_path = proc / str(controller)
    controller_stat = stat(controller_path / "stat")
    require(controller_stat["state"] not in ("Z", "X"), "controller is not live")
    require(get_affinity(0) == CPUS and get_affinity(controller) == CPUS,
            "expected guest and controller CPU masks 0-7")
    require(controller not in {row["pid"] for row in members.values()}, "controller is a member")
    planned = []
    for slot, member in members.items():
        pid = member["pid"]
        process = proc / str(pid)
        identity = stat(process / "stat")
        require(identity["ppid"] == controller and identity["state"] not in ("Z", "X"),
                "member is not a live child of the controller")
        witness = read(root / "traces" / f"member-{slot}" / "grid-drive-thread.json")["Ok"]
        require(witness["schema_version"] == 1 and witness["event"] == "grid_drive_completed"
                and witness["pid"] == pid and witness["comm"] == GRID_COMM
                and type(witness["tid"]) is int and witness["tid"] > 1
                and type(witness["start_ticks"]) is int and witness["start_ticks"] > 0
                and 0 < witness["observed_monotonic_ns"] <= now(), "wrong grid-task witness")
        tasks = grid_tasks(process)
        require(tasks.get(witness["tid"]) == witness["start_ticks"], "grid-task witness is stale")
        planned.append((slot, member, process, identity["start_ticks"], witness, tasks))

    set_affinity(0, {7})
    require(get_affinity(0) == {7}, "observer affinity failed")
    rows = []
    for slot, member, process, start, witness, tasks in planned:
        target = {slot + 2}
        before = {tid: sorted(get_affinity(tid)) for tid in tasks}
        for tid, ticks in tasks.items():
            task = process / "task" / str(tid)
            require((task / "comm").read_text().rstrip("\n") == GRID_COMM
                    and stat(task / "stat")["start_ticks"] == ticks, "grid task changed before pin")
            set_affinity(tid, target)
        require(grid_tasks(process) == tasks, "grid task group changed during pin")
        after = {tid: sorted(get_affinity(tid)) for tid in tasks}
        require(all(mask == sorted(target) for mask in after.values()), "grid-task mask differs")
        current = stat(process / "stat")
        require(current["ppid"] == controller and current["start_ticks"] == start
                and current["state"] not in ("Z", "X"), "member identity changed")
        rows.append({"slot": slot, "pid": member["pid"], "pid_start_ticks": start,
                     "connection_generation": member["connection_generation"],
                     "grid_witness": witness, "grid_group": [
                         {"tid": tid, "start_ticks": tasks[tid], "before_cpu": before[tid],
                          "after_cpu": after[tid]} for tid in sorted(tasks)]})
    current = stat(controller_path / "stat")
    require(current["state"] not in ("Z", "X")
            and current["start_ticks"] == controller_stat["start_ticks"]
            and get_affinity(controller) == CPUS, "controller changed during placement")
    receipt = {"schema_version": 1, "variant": "C", "leader": 2, "term": 1,
               "registration_sha256": grid["registration_sha256"],
               "map_sha256": R11, "controller_pid": controller, "observer_cpu": [7],
               "controller_start_ticks": controller_stat["start_ticks"],
               "controller_cpu": sorted(CPUS), "members": rows, "prepared_mono_ns": now()}
    publish(root / "placement.json", receipt)
    (root / "placed").touch(exist_ok=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--controller-pid", type=int)
    args = parser.parse_args()
    if not args.root.is_absolute() or not args.root.is_dir():
        parser.error("attempt root must be an existing absolute directory")
    if args.controller_pid is not None and args.controller_pid <= 1:
        parser.error("invalid expected controller PID")
    phase = "wait"
    try:
        require(os.environ.get("OD7_LOCAL_191_LEADER") == "2", "expected C leader selection")
        controller = wait_for_controller(args.root, time.monotonic() + 90, args.controller_pid)
        require(args.controller_pid is None or args.controller_pid == controller,
                "controller PID differs from launcher")
        phase = "place"
        prepare(args.root, controller)
    except (OSError, KeyError, TypeError, IndexError, ValueError) as error:
        publish(args.root / "placement-failure.json",
                {"schema_version": 1, "phase": phase, "issue": str(error)})
        print(f"placement {phase}: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
