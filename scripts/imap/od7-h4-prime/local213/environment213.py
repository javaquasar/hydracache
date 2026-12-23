"""Read-only Linux preflight and model-based capacity lower bounds for OD-7 §213."""
from __future__ import annotations

import argparse
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
from zipfile import BadZipFile, ZipFile


SECOND = 1_000_000_000
WINDOW_NS = 32 * SECOND  # 2 s warmup, 30 s scored interval.
SLOT_LIMIT = 100_000
JOURNAL_PROBE_BYTES = 10_000 * 4096
RESERVE_BYTES = 64 * 1024**2
OUTPUTS = ("d1", "get", "r9", "journal")
ROLES = ("generator", "grid0", "grid1", "grid2", "background", "d1", "r8")
LADDERS = ("read_128", "read_4096", "write_128")
TIMING = ("preparation", "d1", "journal", "ladder_read_128", "ladder_read_4096",
          "ladder_write_128", "drain")
# Single-device filesystems. Other storage needs a separate capacity accounting method.
BLOCK_FILESYSTEMS = {"ext4", "xfs"}
ARCHIVE_ANCHORS = (
    "d1/plan.json", "d1/completed.json", "process/manifest.json",
    "journal.json", "virtual.json.gz",
)


def _read(path):
    try:
        return Path(path).read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return None


def _identity(path):
    value = _read(path)
    if value and re.fullmatch(r"[a-fA-F0-9-]{32,36}", value):
        # Match the raw-file digest used in the §212 passport.
        try:
            return hashlib.sha256(Path(path).read_bytes()).hexdigest()
        except OSError:
            pass
    return None


def _cpus(value):
    if value is None:
        return None
    result = set()
    for item in value.split(",") if value else ():
        if not re.fullmatch(r"[0-9]{1,6}(?:-[0-9]{1,6})?", item):
            return None
        low, _, high = item.partition("-")
        first, last = int(low), int(high or low)
        if not first <= last < 65_536:
            return None
        result.update(range(first, last + 1))
    return sorted(result)


def _mount_path(value):
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match.group(1), 8)), value)


def _mounts(value):
    mounts = []
    for line in (value or "").splitlines():
        left, separator, right = line.partition(" - ")
        fields, fs = left.split(), right.split()
        if separator and len(fields) >= 6 and len(fs) == 3:
            mounts.append({"device": fields[2], "root": Path(_mount_path(fields[3])),
                           "point": Path(_mount_path(fields[4])), "fs": fs[0],
                           "read_only": "ro" in fields[5].split(",") or "ro" in fs[2].split(",")})
    return mounts


def _cgroup(mounts):
    value = _read("/proc/self/cgroup") or ""
    relative = next((line[3:] for line in value.splitlines() if line.startswith("0::")), None)
    if not relative:
        return None
    group = Path(relative)
    candidates = [m for m in mounts if m["fs"] == "cgroup2" and group.is_relative_to(m["root"])]
    if not group.is_absolute() or ".." in group.parts or not candidates:
        return None
    # Prefer the mount which exposes the greatest extent of the hierarchy.
    mount = min(candidates, key=lambda row: len(row["root"].parts))
    root = mount["point"]
    directory = root / group.relative_to(mount["root"])
    quotas = []
    for node in (directory, *directory.parents):
        quota = _read(node / "cpu.max")
        if node != root or quota is not None:
            quotas.append(quota if quota and re.fullmatch(r"(?:max|[0-9]+) [0-9]+", quota) else None)
        if node == root:
            break
    partition = _read(directory / "cpuset.cpus.partition")
    return {"scope_sha256": hashlib.sha256(relative.encode()).hexdigest(),
            "hierarchy_root_visible": mount["root"] == Path("/"),
            "at_mount_root": directory == root,
            "effective_cpus": _cpus(_read(directory / "cpuset.cpus.effective")),
            "exclusive_cpus": _cpus(_read(directory / "cpuset.cpus.exclusive.effective")),
            "partition": partition if partition in {"member", "root", "isolated"} else None,
            "cpu_max_hierarchy": quotas}


def _open_directory(path):
    """Open by components so a symlink cannot redirect a local filesystem probe."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    try:
        for component in path.parts[1:]:
            child = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except OSError:
        os.close(fd)
        raise


def _volume(path, mounts):
    if path is None:
        return {"error": "destination_missing"}
    path = Path(os.path.abspath(path))
    candidates = [row for row in mounts if path.is_relative_to(row["point"])]
    if not candidates:
        return {"error": "mount_unavailable"}
    # Reject remote/pseudo targets before opening the destination. For a stacked
    # mount the stat device must also agree with the selected mountinfo entry.
    mount = max(reversed(candidates), key=lambda row: len(row["point"].parts))
    fs = mount["fs"]
    if fs not in BLOCK_FILESYSTEMS:
        return {"filesystem": fs, "error": "unsupported_filesystem"}
    device = mount["device"]
    if not re.fullmatch(r"[0-9]+:[0-9]+", device) or not Path("/sys/dev/block", device).exists():
        return {"filesystem": fs, "error": "block_device_unavailable"}
    try:
        fd = _open_directory(path)
        try:
            stat = os.fstat(fd)
            usage = os.fstatvfs(fd)
        finally:
            os.close(fd)
    except OSError:
        return {"filesystem": fs, "error": "directory_unavailable"}
    if device != f"{os.major(stat.st_dev)}:{os.minor(stat.st_dev)}":
        return {"filesystem": fs, "error": "mount_device_changed"}
    return {"filesystem": fs, "volume": device,
            "directory_sha256": hashlib.sha256(f"{device}:{stat.st_ino}".encode()).hexdigest(),
            "available_bytes": usage.f_bavail * usage.f_frsize,
            "allocation_unit_bytes": usage.f_frsize,
            "read_only": mount["read_only"] or bool(usage.f_flag & os.ST_RDONLY),
            "directory_writable": os.access(path, os.W_OK | os.X_OK)}


def collect_inventory(destinations):
    """Observe Linux only. Destination directories must already exist."""
    result = {"platform": sys.platform, "kernel": None, "machine_id_sha256": None,
              "boot_id_sha256": None, "observed_monotonic_ns": None, "observed_realtime_ns": None,
              "affinity": None, "topology": {}, "cgroup": None, "clock": None,
              "volumes": {}, "unavailable": []}
    if sys.platform != "linux":
        result["unavailable"].append("linux_required")
        return result
    cpu = Path("/sys/devices/system/cpu")
    mounts = _mounts(_read("/proc/self/mountinfo"))
    try:
        affinity = sorted(os.sched_getaffinity(0))
    except OSError:
        affinity = None
    topology = {str(n): _cpus(_read(cpu / f"cpu{n}/topology/thread_siblings_list"))
                for n in affinity or ()}
    clock = time.get_clock_info("monotonic")
    source = _read("/sys/devices/system/clocksource/clocksource0/current_clocksource")
    result.update(kernel=os.uname().release, machine_id_sha256=_identity("/etc/machine-id"),
                  boot_id_sha256=_identity("/proc/sys/kernel/random/boot_id"),
                  affinity=affinity, topology=topology, cgroup=_cgroup(mounts),
                  clock={"implementation": clock.implementation, "monotonic": clock.monotonic,
                         "adjustable": clock.adjustable, "resolution_s": clock.resolution,
                         "clocksource": source},
                  volumes={name: _volume(destinations.get(name), mounts) for name in OUTPUTS},
                  observed_monotonic_ns=time.clock_gettime_ns(time.CLOCK_MONOTONIC),
                  observed_realtime_ns=time.time_ns())
    return result


def _archive_bucket(name):
    if name.startswith(("build/", "d1/")):
        return "d1"
    if name.startswith("process/i5-native/"):
        return "get"
    if name.startswith("process/") or name in {"virtual.json.gz", "control.json"}:
        return "r9"
    if name == "journal.json":
        return "journal"
    raise ValueError("unexpected_archive_member")


def estimate_native_archive(zip_path):
    """Account for the §212 primary ZIP using payload sizes, with zero extraction."""
    size = dict.fromkeys(OUTPUTS, 0)
    count = dict.fromkeys(OUTPUTS, 0)
    seen = set()
    with ZipFile(zip_path) as archive:
        for member in archive.infolist():
            if member.is_dir():
                continue
            name = member.filename
            if (name in seen or "\\" in name
                    or any(part in {"", ".", ".."} for part in name.split("/"))):
                raise ValueError("invalid_archive_member")
            bucket = _archive_bucket(name)
            seen.add(name)
            size[bucket] += member.file_size
            count[bucket] += 1
    prefixes = ("d1/calibration/", "d1/primary/", "process/i5-native/", "process/results/")
    if (not set(ARCHIVE_ANCHORS) <= seen or not all(size.values())
            or not all(any(name.startswith(prefix) for name in seen) for prefix in prefixes)):
        raise ValueError("incomplete_native_archive")
    return {"source": "section_212_native_03_zip_directory", "member_bytes": size,
            "member_counts": count, "probe_write_bytes": JOURNAL_PROBE_BYTES,
            "total_member_bytes": sum(size.values()), "model_estimate_only": True}


def slot_counts(rate, duration_ns=WINDOW_NS):
    """Count half-open slots both before and after rounding each offset half up."""
    if rate <= 0 or duration_ns <= 0:
        raise ValueError("invalid_slot_input")
    exact = Fraction(rate) * duration_ns / SECOND
    rounded = Fraction(rate) * Fraction(2 * duration_ns - 1, 2 * SECOND)
    return (-(-exact.numerator // exact.denominator),
            -(-rounded.numerator // rounded.denominator))


def _is_int(value, minimum=0):
    return type(value) is int and minimum <= value < 2**64


def _parsed_rates(values):
    if not isinstance(values, dict) or set(values) != set(LADDERS):
        return None
    rates = {}
    for name in LADDERS:
        value = values[name]
        if not _is_int(value, 1) and not (isinstance(value, str) and
                                         re.fullmatch(r"[0-9]{1,20}(?:/[0-9]{1,20})?", value)):
            return None
        try:
            rate = Fraction(value)
        except (ValueError, ZeroDivisionError):
            return None
        if rate <= 0:
            return None
        rates[name] = rate
    return rates


def _slots(values, refusals):
    rates = _parsed_rates(values)
    if rates is None:
        refusals.append("ladder_rates_unavailable")
        return None
    offered = {"write_128_util_50": rates["write_128"] / 2}
    for ladder in LADDERS[:2]:
        offered[f"{ladder}_util_50"] = rates[ladder] / 2
        offered[f"{ladder}_util_80"] = rates[ladder] * Fraction(4, 5)
    result = {}
    for name, rate in offered.items():
        exact, rounded = slot_counts(rate)
        result[name] = {"rate_per_s": str(rate), "ceiling_slots": exact, "rounded_slots": rounded}
    if any(row["ceiling_slots"] > SLOT_LIMIT for row in result.values()):
        refusals.append("slot_ceiling_exceeded")
    if any(row["rounded_slots"] > SLOT_LIMIT for row in result.values()):
        refusals.append("slot_rounded_exceeded")
    return {"limit": SLOT_LIMIT, "window_ns": WINDOW_NS, "profiles": result}


def _cpu_assessment(inventory, roles, refusals):
    if not isinstance(roles, dict) or set(roles) != set(ROLES) or not all(
            _is_int(value) for value in roles.values()):
        refusals.append("cpu_roles_unavailable")
        roles = {}
    group = inventory["cgroup"] or {}
    if not (group.get("hierarchy_root_visible") and not group.get("at_mount_root")
            and group.get("partition") == "isolated" and group.get("exclusive_cpus")):
        refusals.append("exclusive_cgroup_unverified")
    quotas = group.get("cpu_max_hierarchy") or []
    if not quotas or not all(value and re.fullmatch(r"max [1-9][0-9]*", value) for value in quotas):
        refusals.append("unbounded_cpu_quota_unverified")
    affinity = set(inventory["affinity"] or ())
    exclusive = set(group.get("effective_cpus") or ()) & set(group.get("exclusive_cpus") or ())
    topology = inventory["topology"]
    complete_cores = {
        tuple(siblings) for cpu in affinity
        if (siblings := topology.get(str(cpu))) and cpu in siblings and set(siblings) <= affinity
        and all(topology.get(str(sibling)) == siblings for sibling in siblings)
    }
    if len(complete_cores) < len(ROLES):
        refusals.append("cpu_core_capacity_unverified")
    cores = set()
    for assigned in roles.values():
        siblings = topology.get(str(assigned))
        if not siblings or assigned not in siblings:
            refusals.append("smt_topology_unavailable")
            continue
        if not set(siblings) <= affinity:
            refusals.append("smt_siblings_outside_affinity")
        elif tuple(siblings) not in complete_cores:
            refusals.append("smt_topology_unavailable")
        if not set(siblings) <= exclusive:
            refusals.append("smt_core_not_exclusive")
        if cores.intersection(siblings):
            refusals.append("role_smt_collision")
        cores.update(siblings)
    return {"required_distinct_cores": len(ROLES), "complete_sibling_groups": len(complete_cores),
            "groups_inside_exclusive_cpuset": sum(set(core) <= exclusive for core in complete_cores),
            "planned_roles": roles or None}


def _space(inventory, estimate, planned, refusals):
    if estimate is None:
        refusals.append("native_archive_estimate_unavailable")
    if not isinstance(planned, dict) or set(planned) != set(OUTPUTS) or not all(
            _is_int(value, 1) for value in planned.values()):
        planned = {}
        refusals.append("export_byte_plan_unavailable")
    if planned and planned["journal"] < JOURNAL_PROBE_BYTES:
        refusals.append("planned_journal_below_probe_bytes")
    size = estimate["member_bytes"] if estimate else dict.fromkeys(OUTPUTS, 0)
    count = estimate["member_counts"] if estimate else dict.fromkeys(OUTPUTS, 0)
    volumes = inventory["volumes"]
    groups, required = {}, {}
    for name in OUTPUTS:
        observation = volumes.get(name, {})
        model = size[name] + (JOURNAL_PROBE_BYTES if name == "journal" else 0)
        if observation.get("error") or not observation.get("volume"):
            required[name] = max(model, planned.get(name, 0))
            refusals.append(f"{name}_volume_unavailable")
            continue
        if name == "journal" and observation.get("filesystem") != "ext4":
            refusals.append("journal_filesystem_not_ext4")
        if observation["read_only"] or not observation["directory_writable"]:
            refusals.append(f"{name}_destination_not_writable")
        unit = observation["allocation_unit_bytes"]
        # One worst-case partial allocation block per model member.
        required[name] = max(model + count[name] * (unit - 1), planned.get(name, 0))
        group = groups.setdefault(observation["volume"],
                                  {"outputs": [], "available_bytes": observation["available_bytes"],
                                   "required_bytes": RESERVE_BYTES})
        group["outputs"].append(name)
        group["available_bytes"] = min(group["available_bytes"], observation["available_bytes"])
        group["required_bytes"] += required[name]
    for group in groups.values():
        group["fits"] = group["available_bytes"] >= group["required_bytes"]
        if not group["fits"]:
            refusals.append("shared_volume_capacity_exceeded")
    return {"model_member_bytes": size if estimate else None,
            "journal_probe_bytes": JOURNAL_PROBE_BYTES, "reserve_per_volume_bytes": RESERVE_BYTES,
            "planned_payload_bytes": planned or None, "estimated_payload_by_output": required,
            "total_payload_bytes": sum(required.values()),
            "minimum_if_one_volume_bytes": sum(required.values()) + RESERVE_BYTES,
            "by_volume": groups}


def _timing(inventory, plan, refusals):
    timing = plan.get("timing_ns")
    if not isinstance(timing, dict) or set(timing) != set(TIMING) or not all(
            _is_int(value, 1) for value in timing.values()):
        refusals.append("preparation_and_drain_budget_unavailable")
        timing = None
    registration = plan.get("registration")
    now = inventory.get("observed_monotonic_ns")
    if not _is_int(now):
        refusals.append("monotonic_observation_unavailable")
        now = None
    if not inventory["boot_id_sha256"] or plan.get("boot_id_sha256") != inventory["boot_id_sha256"]:
        refusals.append("registration_boot_unverified")
    if not isinstance(registration, dict) or not _is_int(registration.get("valid_from_ns")) or not (
            _is_int(registration.get("expires_ns"), registration["valid_from_ns"] + 1)):
        refusals.append("registration_window_unavailable")
        registration = None
    # Eight standalone GET/C1 windows and eight R9 series. The latter already
    # contain their coincident background. Phase barriers go in the explicit budgets.
    fixed = 16 * WINDOW_NS
    result = {"fixed_windows_ns": fixed, "explicit_budgets_ns": timing,
              "total_budget_ns": None, "remaining_registration_ns": None}
    if timing:
        result["total_budget_ns"] = fixed + sum(timing.values())
    if registration and now is not None:
        remaining = registration["expires_ns"] - max(now, registration["valid_from_ns"])
        result["remaining_registration_ns"] = remaining
        if remaining <= 0:
            refusals.append("registration_expired")
        elif timing and remaining <= result["total_budget_ns"]:
            refusals.append("registration_too_short")
    return result


def assess_environment(inventory, archive_estimate, plan=None):
    """Evaluate the snapshot and plan. A read-only preflight never releases work."""
    refusals = list(inventory["unavailable"])
    if not isinstance(plan, dict):
        refusals.append("environment_plan_unavailable")
        plan = {}
    if not inventory["machine_id_sha256"] or not inventory["boot_id_sha256"]:
        refusals.append("linux_identity_unavailable")
    clock = inventory["clock"] or {}
    if not (clock.get("implementation") == "clock_gettime(CLOCK_MONOTONIC)"
            and clock.get("monotonic") and clock.get("adjustable") is False
            and clock.get("clocksource")):
        refusals.append("monotonic_clock_unverified")
    cpu = _cpu_assessment(inventory, plan.get("roles"), refusals)
    space = _space(inventory, archive_estimate, plan.get("planned_bytes"), refusals)
    timing = _timing(inventory, plan, refusals)
    slots = _slots(plan.get("ladder_rates_per_s"), refusals)
    stop = plan.get("stop")
    if not isinstance(stop, dict) or stop.get("require_terminal_data") is not True or (
            stop.get("allow_killed_with_data") is not False):
        refusals.append("data_stop_policy_unavailable")
    return {"refusals": list(dict.fromkeys(refusals)), "eligible_for_review": not refusals,
            "measurement_allowed": False, "cpu": cpu, "space": space, "timing": timing, "slots": slots,
            "runtime_requirements": ["fresh_isolation_and_affinities", "journal_sync_data_receipt",
                                     "fresh_ladder_rates", "confirmed_terminal_data_before_next_stage"]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--native-zip", type=Path, required=True)
    parser.add_argument("--plan", type=Path)
    for output in OUTPUTS:
        parser.add_argument(f"--{output}-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    inventory = collect_inventory({name: getattr(args, f"{name}_dir") for name in OUTPUTS})
    errors = []
    try:
        estimate = estimate_native_archive(args.native_zip)
    except (OSError, ValueError, BadZipFile):
        estimate = None
        errors.append("native_archive_read_failed")
    try:
        plan = json.loads(args.plan.read_text(encoding="utf-8")) if args.plan else None
    except (OSError, ValueError):
        errors.append("plan_read_failed")
        plan = None
    inventory["unavailable"].extend(errors)
    assessment = assess_environment(inventory, estimate, plan)
    print(json.dumps({"inventory": inventory, "archive_estimate": estimate,
                      "assessment": assessment}, indent=2, allow_nan=False))
    return 0 if assessment["eligible_for_review"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
