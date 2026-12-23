"""Read local Linux observations. Record a refusal for each unissued stand position.

No daemon, socket, command execution or positive launch path. The observation process
is never counted as a participant. It cannot provide a quorum or certify a network.
"""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import time

from register import DATA, matrix, read, encode, emit, equal, need, digest

ABSENT = (
    "member_processes", "generator_process", "reactor_placement", "timer_placement",
    "live_owner_map", "member_generations", "leader_and_term", "six_shaped_routes",
    "participant_clocks", "member_storage", "fresh_calibration", "issue_grant",
)


def snapshot(folder, temp):
    fields = Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()
    mounts = {}
    for key, path in (("evidence", folder), ("temporary", temp), ("persistent", DATA)):
        st = os.statvfs(path)
        mounts[key] = dict(device=path.stat().st_dev, available=st.f_bavail * st.f_frsize,
                           total=st.f_blocks * st.f_frsize, allocated=path.stat().st_blocks * 512)
    return dict(scope="controller_only", clock_ns=time.monotonic_ns(), pid=os.getpid(),
                start_ticks=int(fields[19]), user_ticks=int(fields[11]), system_ticks=int(fields[12]),
                clk_tck=os.sysconf("SC_CLK_TCK"), allowed=sorted(os.sched_getaffinity(0)),
                netns=Path("/proc/self/ns/net").stat().st_ino, volumes=mounts)


def local_errors(spec, obs):
    errors = []
    if not spec.get("scope") == "expected_only" or spec.get("execution_authorized") is not False:
        errors.append("scope")
    if obs.get("scope") != "controller_only":
        errors.append("observation scope")
    for key in ("pid", "start_ticks", "clock_ns", "netns"):
        if type(obs.get(key)) is not int or obs[key] <= 0:
            errors.append(key)
    for key in ("user_ticks", "system_ticks"):
        if type(obs.get(key)) is not int or obs[key] < 0:
            errors.append(key)
    if type(obs.get("clk_tck")) is not int or [obs["clk_tck"]] * 4 != spec["clk_tck"]:
        errors.append("local clock")
    if not set(spec["reactors"] + spec["background"] + [spec["reserved_pacer"]]).issubset(obs.get("allowed", [])):
        errors.append("local CPU set")
    for key in spec["storage"]:
        data = obs.get("volumes", {}).get(key, {})
        free = data.get("available")
        if (type(free) is not int or free < spec["free_floor"] or
                type(data.get("total")) is not int or data["total"] < free or
                type(data.get("device")) is not int):
            errors.append("local volume " + key)
    return errors


def cancelled(marker):
    try:
        marker.lstat()
    except FileNotFoundError:
        return not stat.S_ISDIR(marker.parent.lstat().st_mode)
    return True


def refuse(parent, spec, marker, temp, *, prepare=None):
    """Claim once before doing work. Persist both sides of the last stop check."""
    target = parent / spec["position"]
    target.mkdir()
    claim = sha256(encode(spec)).hexdigest()
    chain = "0" * 64
    step = "registration"
    with (target / "events.jsonl").open("xb") as stream:
        def record(**fields):
            nonlocal chain
            raw = encode(dict(position=spec["position"], specification=claim, edge=step,
                              previous=chain, **fields))
            stream.write(raw + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
            chain = sha256(raw).hexdigest()

        try:
            record(scope="no_issue")
            step = "before_warmup"
            first = snapshot(target, temp)
            stop = cancelled(marker)
            record(observed=first, stop=stop)
            reasons = ["STOP"] if stop else local_errors(spec, first)
            if not reasons:
                # Prepare only the first local descriptor. No warmup or measurement is executed.
                step = "preparing_first_warmup"
                if prepare:
                    prepare(marker)
                last = snapshot(target, temp)
                stop = cancelled(marker)
                record(observed=last, stop=stop, slot=spec["primary"][spec["first_partition"]])
                reasons = ["STOP"] if stop else local_errors(spec, last)
                if (last["clock_ns"] <= first["clock_ns"] or
                        (last["pid"], last["start_ticks"]) != (first["pid"], first["start_ticks"])):
                    reasons.append("chronology")
        except (OSError, ValueError, KeyError, TypeError, IndexError) as exc:
            reasons = ["unavailable " + type(exc).__name__]
        reasons += list(ABSENT)
        record(reasons=reasons, state="refused")
    result = dict(position=spec["position"], specification=claim, state="refused",
                  reasons=reasons, checkpoint=step, event_hash=chain,
                  issued_gets=0, execution_authorized=False)
    emit(target / "receipt.json", result)
    return result


def recheck(parent, spec):
    target = parent / spec["position"]
    events = (target / "events.jsonl").read_bytes().splitlines()
    pin = sha256(encode(spec)).hexdigest()
    chain = "0" * 64
    for raw in events:
        event = json.loads(raw)
        equal([event["position"], event["specification"], event["previous"]],
              [target.name, pin, chain], "event binding")
        chain = sha256(raw).hexdigest()
    need(event["state"] == "refused" and event["reasons"][-len(ABSENT):] == list(ABSENT), "refusal")
    expected = dict(position=target.name, specification=pin, state="refused", reasons=event["reasons"],
                    checkpoint=event["edge"], event_hash=chain, issued_gets=0, execution_authorized=False)
    equal(read(target / "receipt.json"), expected, "terminal receipt")
    return expected


def run(config, registration, expected, out):
    need(sys.platform == "linux", "Linux observations required")
    out.mkdir()
    try:
        requested = read(registration, expected)
        equal(requested, matrix(read(config)), "registration or build changed")
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError) as exc:
        emit(out / "refused.json", dict(state="refused", checkpoint="registration",
             error=type(exc).__name__, reason=str(exc), issued_gets=0, execution_authorized=False))
        raise
    results = []
    with tempfile.TemporaryDirectory(prefix="od7-184-observe-") as work:
        for branch in requested["branches"].values():
            for spec in branch["positions"]:
                args = (out, spec, out / "STOP", Path(work))
                result = refuse(*args)
                equal(result, recheck(out, spec), "replay")
                try:
                    refuse(*args)
                except FileExistsError:
                    results.append(result)
                else:
                    raise ValueError("used position reopened")
    emit(out / "refusals.json", results)
    print("unissued", len(results), "repeat refused", len(results), digest(out / "refusals.json"))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("config", type=Path)
    cli.add_argument("registration", type=Path)
    cli.add_argument("sha256")
    cli.add_argument("output", type=Path)
    args = cli.parse_args()
    run(args.config, args.registration, args.sha256, args.output)
