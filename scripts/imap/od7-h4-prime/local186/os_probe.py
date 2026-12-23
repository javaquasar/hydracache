"""Collect and replay local Linux observations for §186 without issuing GETs."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import selectors
import subprocess
import sys
import time


POINTS = ("prewarm", "between", "first_id", "recheck")
ROLES = ("local_peer_1", "local_peer_2", "local_peer_3", "local_generator")
VOLUMES = ("evidence", "temporary", "persistent")
FLOOR = 64 * 1024 * 1024
MISSING_STAND = (
    "live_s2_processes",
    "live_s2_storage",
    "live_s2_memory",
    "reactor_placement",
    "timer_placement",
    "isolated_shaped_routes",
    "drain_quota",
)
RAW_FILES = ("claim.json", *(f"raw/{point}.json" for point in POINTS), "raw/lifecycle.json")
WORKER = """
import _thread, json, os, sys, time
print(json.dumps(dict(pid=os.getpid(), tid=_thread.get_native_id(), clk_tck=os.sysconf("SC_CLK_TCK"),
                      affinity=sorted(os.sched_getaffinity(0)), ready_ns=time.monotonic_ns())),
      flush=True)
sys.stdin.buffer.read(1)
"""


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def encoded(value):
    return (json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":")) + "\n").encode()


def digest(raw):
    return sha256(raw).hexdigest()


def write(path, value):
    with path.open("xb") as stream:
        stream.write(encoded(value))
        stream.flush()
        os.fsync(stream.fileno())


def binding(attempt, position, specification):
    for label in (attempt, position):
        require(isinstance(label, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", label),
                "invalid attempt or position")
    require(isinstance(specification, str) and re.fullmatch(r"[0-9a-f]{64}", specification),
            "expected lowercase SHA-256 specification")
    return dict(attempt=attempt, position=position, specification=specification)


def observe(operation):
    try:
        return operation()
    except OSError:
        return None


def netns(proc):
    path = proc / "ns/net"
    return dict(link=os.readlink(path), inode=path.stat().st_ino)


def volume(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        stats = os.fstat(fd)
        space = os.fstatvfs(fd)
        return dict(device=stats.st_dev, inode=stats.st_ino, fsid=space.f_fsid,
                    frsize=space.f_frsize, blocks=space.f_blocks,
                    bfree=space.f_bfree, bavail=space.f_bavail)
    finally:
        os.close(fd)


def process_sample(child, ready):
    proc = Path("/proc") / str(child.pid)
    tasks = {}
    entries = observe(lambda: list((proc / "task").iterdir()))
    for entry in entries or ():
        tid = int(entry.name)
        tasks[entry.name] = dict(
            stat=observe((entry / "stat").read_text),
            status=observe((entry / "status").read_text),
            affinity=observe(lambda: sorted(os.sched_getaffinity(tid))),
        )
    return dict(pid=child.pid, ready=ready, exit_code=child.poll(),
                netns=observe(lambda: netns(proc)), tasks=tasks)


def snapshot(claim, point, children, ready, paths):
    proc = Path("/proc/self")
    generator = children.get("local_generator")
    loopback = Path("/sys/class/net/lo")
    return dict(
        binding=claim, point=point, monotonic_ns=time.monotonic_ns(),
        boottime_ns=time.clock_gettime_ns(time.CLOCK_BOOTTIME), collector_pid=os.getpid(),
        clk_tck=observe(lambda: os.sysconf("SC_CLK_TCK")),
        online=observe(Path("/sys/devices/system/cpu/online").read_text),
        collector_netns=observe(lambda: netns(proc)),
        meminfo=observe(Path("/proc/meminfo").read_text),
        network_dev=observe(
            (Path("/proc") / str(generator.pid) / "net/dev").read_text
        ) if generator else None,
        loopback={name: observe((loopback / name).read_text)
                  for name in ("ifindex", "flags", "operstate")},
        processes={role: process_sample(children[role], ready.get(role)) if role in children else None
                   for role in ROLES},
        volumes={role: observe(lambda: volume(path)) for role, path in paths.items()},
    )


def read_ready(child):
    with selectors.DefaultSelector() as selector:
        selector.register(child.stdout, selectors.EVENT_READ)
        if selector.select(timeout=5):
            try:
                return json.loads(child.stdout.readline())
            except (OSError, ValueError):
                return None
    return None


def end_child(child):
    try:
        observe(child.stdin.close)
        try:
            return child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            return child.wait()
    finally:
        child.stdout.close()


def collect(folder, attempt, position, specification):
    claim = binding(attempt, position, specification)
    require(sys.platform == "linux" and sys.version_info >= (3, 11), "Linux with Python 3.11+ required")
    folder.mkdir()
    (folder / "raw").mkdir()
    write(folder / "claim.json", claim)
    paths = dict(evidence=folder, temporary=Path("/tmp"), persistent=Path(__file__).resolve().parents[4])
    children = {}
    ready = {}
    exit_codes = {}
    try:
        for role in ROLES:
            # The worker waits on a pipe. It opens no connection and never issues work.
            child = observe(lambda: subprocess.Popen(
                [sys.executable, "-I", "-S", "-B", "-c", WORKER],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            ))
            if child is not None:
                children[role] = child
                ready[role] = read_ready(child)
        for point in POINTS:
            write(folder / f"raw/{point}.json", snapshot(claim, point, children, ready, paths))
    finally:
        for role in ROLES:
            exit_codes[role] = observe(lambda: end_child(children[role])) if role in children else None
        write(folder / "raw/lifecycle.json",
              dict(binding=claim, finished_ns=time.monotonic_ns(), exits=exit_codes))
    raw_bytes = read_raw(folder)
    inventory = {name: dict(bytes=len(data), sha256=digest(data)) for name, data in raw_bytes.items()}
    write(folder / "inventory.json", inventory)
    result = reconstruct(raw_bytes, claim, digest(encoded(inventory)))
    write(folder / "report.json", result)
    return verify(folder, attempt, position, specification)


def read_raw(folder):
    require(not folder.is_symlink() and (folder / "raw").is_dir() and not (folder / "raw").is_symlink(),
            "invalid OS evidence directory")
    require({path.name for path in (folder / "raw").iterdir()} == {Path(x).name for x in RAW_FILES[1:]},
            "OS raw file set changed")
    files = {}
    for name in RAW_FILES:
        path = folder / name
        require(path.is_file() and not path.is_symlink(), f"missing or invalid {name}")
        files[name] = path.read_bytes()
    return files


def verify(folder: Path, attempt, position, specification):
    """Reconstruct the report from raw observations using only portable file reads."""
    claim = binding(attempt, position, specification)
    try:
        require({path.name for path in folder.iterdir()} == {"raw", "claim.json", "inventory.json", "report.json"},
                "OS evidence file set changed")
        for name in ("inventory.json", "report.json"):
            path = folder / name
            require(path.is_file() and not path.is_symlink(), f"invalid {name}")
        raw_bytes = read_raw(folder)
        inventory = (folder / "inventory.json").read_bytes()
        expected = {name: dict(bytes=len(data), sha256=digest(data)) for name, data in raw_bytes.items()}
        require(inventory == encoded(expected), "OS inventory mismatch")
        report = reconstruct(raw_bytes, claim, digest(inventory))
        require((folder / "report.json").read_bytes() == encoded(report), "OS report mismatch")
        return report
    except (OSError, KeyError, TypeError, IndexError, AttributeError) as exc:
        raise ValueError(f"unreadable OS evidence: {type(exc).__name__}") from exc


def cpu_set(raw):
    result = set()
    for piece in raw.strip().split(","):
        require(re.fullmatch(r"\d+(?:-\d+)?", piece), "invalid CPU list")
        limits = [int(value) for value in piece.split("-")]
        require(limits[0] <= limits[-1] <= 65535, "invalid CPU range")
        result.update(range(limits[0], limits[-1] + 1))
    return sorted(result)


def process_status(raw):
    return dict(line.split(":", 1) for line in raw.splitlines() if ":" in line)


def kilobytes(raw):
    number, unit = raw.split()
    require(unit == "kB" and number.isdecimal(), "invalid memory unit or value")
    return int(number) * 1024


def namespace(value):
    if value is None:
        return None
    inode = value["inode"]
    require(type(inode) is int and inode > 0 and value["link"] == f"net:[{inode}]",
            "inconsistent network namespace")
    return inode


def thread_evidence(raw, tid, pid, collector):
    if any(raw[key] is None for key in ("stat", "status", "affinity")):
        return None
    prefix, fields = raw["stat"].rsplit(")", 1)
    require(prefix.startswith(f"{tid} ("), "thread stat identity mismatch")
    fields = fields.split()
    status = process_status(raw["status"])
    require(int(status["Pid"]) == tid and int(status["Tgid"]) == pid
            and int(status["PPid"]) == collector and int(fields[1]) == collector,
            "thread status identity mismatch")
    allowed = cpu_set(status["Cpus_allowed_list"])
    from_mask = int(status["Cpus_allowed"].replace(",", ""), 16)
    affinity = raw["affinity"]
    require(allowed == affinity and from_mask == sum(1 << cpu for cpu in allowed),
            "thread CPU mask mismatch")
    start, user, system = (int(fields[index]) for index in (19, 11, 12))
    require(start > 0 and user >= 0 and system >= 0, "invalid process ticks")
    return dict(tid=tid, start_ticks=start, user_ticks=user, system_ticks=system,
                affinity=affinity, state=fields[0], rss_bytes=kilobytes(status["VmRSS"]))


def summarize_process(raw, point, collector, clk_tck, monotonic_ns, boottime_ns, missing):
    if raw is None:
        missing.add(point)
        return None
    pid = raw["pid"]
    require(type(pid) is int and pid > 0 and pid != collector, "invalid child PID")
    threads = [thread_evidence(value, int(tid), pid, collector) for tid, value in raw["tasks"].items()]
    main = [thread for thread in threads if thread is not None and thread["tid"] == pid]
    ready = raw["ready"]
    ns = namespace(raw["netns"])
    if (len(main) != 1 or None in threads or ready is None or raw["exit_code"] is not None or ns is None):
        missing.add(point)
        return None
    require(ready["pid"] == pid and ready["tid"] == pid, "child readiness identity mismatch")
    if (ready["clk_tck"] != clk_tck or ready["affinity"] != main[0]["affinity"] or
            not 0 < ready["ready_ns"] <= monotonic_ns):
        missing.add(point + ".readiness")
    for thread in threads:
        if (clk_tck is None or thread["start_ticks"] * 1_000_000_000 > boottime_ns * clk_tck
                or thread["state"] in {"X", "Z"}):
            missing.add(point + ".live_ticks")
    return dict(pid=pid, netns=ns, ready_ns=ready["ready_ns"], clk_tck=ready["clk_tck"],
                threads=sorted(threads, key=lambda x: x["tid"]))


def summarize_volumes(raw, point, missing):
    groups = {}
    for role in VOLUMES:
        stats = raw[role]
        if stats is None:
            missing.add(f"{point}.volume.{role}")
            continue
        device, inode, fsid, frsize, blocks, bfree, bavail = (
            stats[key] for key in ("device", "inode", "fsid", "frsize", "blocks", "bfree", "bavail")
        )
        require(all(type(v) is int for v in (device, inode, fsid, frsize, blocks, bfree, bavail))
                and device >= 0 and inode > 0 and frsize > 0 and blocks >= bfree >= bavail >= 0,
                "invalid statvfs values")
        group = groups.setdefault(device, dict(device=device, fsid=fsid, total_bytes=blocks * frsize,
                                               available_bytes=bavail * frsize, roles={}, protected_bytes=FLOOR))
        if group["fsid"] != fsid or group["total_bytes"] != blocks * frsize:
            missing.add(f"{point}.volume_identity")
        group["roles"][role] = inode
        group["available_bytes"] = min(group["available_bytes"], bavail * frsize)
    for group in groups.values():
        group["headroom_bytes"] = group["available_bytes"] - FLOOR
        if group["headroom_bytes"] < 0:
            missing.add(f"{point}.volume_floor." + "+".join(group["roles"]))
    return list(groups.values())


def summarize_memory(raw, point, missing):
    if raw is None:
        missing.add(point + ".memory")
        return None
    status = process_status(raw)
    if "MemTotal" not in status or "MemAvailable" not in status:
        missing.add(point + ".memory")
        return None
    total, available = (kilobytes(status[key]) for key in ("MemTotal", "MemAvailable"))
    require(total > 0 and total >= available, "invalid system memory")
    return dict(total_bytes=total, available_bytes=available)


def summarize_network(raw, point, missing):
    ns = namespace(raw["collector_netns"])
    link = raw["loopback"]
    if ns is None or raw["network_dev"] is None or any(link[key] is None for key in ("ifindex", "flags", "operstate")):
        missing.add(point + ".local_interface")
        return None
    interfaces = {}
    for line in raw["network_dev"].splitlines()[2:]:
        name, counters = line.split(":", 1)
        values = [int(value) for value in counters.split()]
        require(len(values) == 16 and min(values) >= 0, "invalid /proc/net/dev counters")
        interfaces[name.strip()] = values
    if "lo" not in interfaces:
        missing.add(point + ".local_interface")
        return None
    ifindex, flags = int(link["ifindex"]), int(link["flags"], 16)
    require(ifindex > 0 and flags & 8, "invalid loopback identity")
    counters = interfaces["lo"]
    return dict(netns=ns, interface="lo", ifindex=ifindex, flags=flags,
                operstate=link["operstate"].strip(), rx_bytes=counters[0], tx_bytes=counters[8])


def summarize_point(raw, claim, point, missing):
    require(raw["binding"] == claim and raw["point"] == point, "OS checkpoint binding mismatch")
    collector, clk_tck, monotonic, boottime = (
        raw[key] for key in ("collector_pid", "clk_tck", "monotonic_ns", "boottime_ns")
    )
    require(all(type(v) is int and v > 0 for v in (collector, monotonic, boottime))
            and (clk_tck is None or type(clk_tck) is int), "invalid checkpoint clock")
    if clk_tck != 100:
        missing.add(point + ".clk_tck_100")
    online = cpu_set(raw["online"]) if raw["online"] is not None else []
    if not set(range(8)).issubset(online):
        missing.add(point + ".cpu_online")
    processes = {role: summarize_process(raw["processes"][role], point + "." + role, collector,
                                         clk_tck, monotonic, boottime, missing) for role in ROLES}
    pids = [proc["pid"] for proc in processes.values() if proc is not None]
    require(len(pids) == len(set(pids)), "duplicate child PID")
    network = summarize_network(raw, point, missing)
    if network is not None and any(proc and proc["netns"] != network["netns"] for proc in processes.values()):
        missing.add(point + ".shared_local_namespace")
    return dict(monotonic_ns=monotonic, boottime_ns=boottime, collector_pid=collector,
                clk_tck=clk_tck, online=online, processes=processes, network=network,
                memory=summarize_memory(raw["meminfo"], point, missing),
                volumes=summarize_volumes(raw["volumes"], point, missing))


def recheck_points(before, after, point, missing):
    require(before["monotonic_ns"] < after["monotonic_ns"] and before["boottime_ns"] < after["boottime_ns"],
            "OS checkpoint clock order")
    for key in ("collector_pid", "clk_tck", "online"):
        if before[key] != after[key]:
            missing.add(f"{point}.{key}_changed")
    for role in ROLES:
        first, last = before["processes"][role], after["processes"][role]
        if first is None or last is None:
            continue
        for key in ("pid", "netns", "ready_ns", "clk_tck"):
            if first[key] != last[key]:
                missing.add(f"{point}.{role}.{key}_changed")
        first_ids = [(t["tid"], t["start_ticks"], t["affinity"]) for t in first["threads"]]
        last_ids = [(t["tid"], t["start_ticks"], t["affinity"]) for t in last["threads"]]
        if first_ids != last_ids:
            missing.add(f"{point}.{role}.threads_changed")
        elif any(a["user_ticks"] > b["user_ticks"] or a["system_ticks"] > b["system_ticks"]
                 for a, b in zip(first["threads"], last["threads"])):
            missing.add(f"{point}.{role}.ticks_decreased")
    if before["network"] and after["network"]:
        if any(before["network"][key] != after["network"][key] for key in ("netns", "interface", "ifindex")):
            missing.add(point + ".local_interface_changed")
    before_volumes = [(v["device"], v["fsid"], v["roles"]) for v in before["volumes"]]
    after_volumes = [(v["device"], v["fsid"], v["roles"]) for v in after["volumes"]]
    if before_volumes != after_volumes:
        missing.add(point + ".volume_identity_changed")


def reconstruct(raw_bytes, claim, inventory_hash):
    require(raw_bytes["claim.json"] == encoded(claim), "OS claim mismatch")
    missing = set(MISSING_STAND)
    checkpoints = {}
    previous = None
    for point in POINTS:
        current = summarize_point(json.loads(raw_bytes[f"raw/{point}.json"]), claim, point, missing)
        if previous is not None:
            recheck_points(previous, current, point, missing)
        checkpoints[point] = previous = current
    life = json.loads(raw_bytes["raw/lifecycle.json"])
    require(life["binding"] == claim and life["finished_ns"] > previous["monotonic_ns"],
            "OS lifecycle binding or clock order")
    for role in ROLES:
        if type(life["exits"][role]) is not int or life["exits"][role] != 0:
            missing.add("lifecycle." + role)
    return dict(**claim, scope="local_os", issued_gets=0, execution_authorized=False,
                inventory_sha256=inventory_hash, checkpoints=checkpoints,
                finished_ns=life["finished_ns"], missing=sorted(missing))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("outdir", type=Path)
    cli.add_argument("--attempt", required=True)
    cli.add_argument("--position", required=True)
    cli.add_argument("--specification", required=True)
    args = cli.parse_args()
    try:
        result = collect(args.outdir, args.attempt, args.position, args.specification)
    except (OSError, ValueError) as exc:
        cli.exit(1, f"OS evidence: {exc}\n")
    print(result["inventory_sha256"])
