"""Run one full S2 request in an already isolated loopback namespace."""
import json
import os
from pathlib import Path
import sys
import time

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
import engine
import netns
from endpoint import validate_bundle, match_scope, read, require, ORDER, PORTS, room, canonical, digest, sha


def main():
    directory = Path(sys.argv[1])
    index, operation = int(sys.argv[2]), sys.argv[3]
    exe = validate_bundle(BASE, {"files": sys.argv[4]})
    require(os.getuid() == directory.stat().st_uid and directory.resolve() == directory, "worker ownership")
    lane = "stand" if directory.parent == Path("/dev/shm") else "local"
    if lane == "stand":
        require(os.getuid() != 0 and sorted(os.sched_getaffinity(0)) == [0,5,6,7], "stand worker identity")
    setup = json.load(sys.stdin)
    inode = os.stat("/proc/self/ns/net").st_ino
    require(setup["ports"] == PORTS and setup["private_inode"] == inode != setup["parent_inode"],
            "wrong profile or private namespace")
    network = dict(setup=setup, private_inode=inode, parent_inode=setup["parent_inode"])
    sample = netns.sample()
    require(netns._check_sample(sample, inode, PORTS, netns._psched(sample["psched"])) > 0,
            "network readback failed")
    require(list(engine.ROWS) == ORDER, "wrong full schedule")
    if operation == "probe":
        require(index == -1, "bad probe")
        print(json.dumps(dict(passed=True, ids=ORDER, network=network, sample=sample, uid=os.getuid(),
                              clock=time.monotonic_ns(), counters=engine.sample(directory, directory, engine.FULL_RESERVE))))
        return
    require(operation == "run" and 0 <= index < 8, "invalid full C4 dispatch")
    registration = read(directory/"registration.json")
    match_scope(registration["authorization"], BASE.name, lane)
    request = registration["requests"][index]
    name = ORDER[index]
    folder = directory/name
    ticket = read(folder/"reservation.json")
    require(ticket["key"] == request["key"] and ticket["ordinal"] == index and request["attempt_id"] == name
            and ticket["request_sha256"] == digest(canonical(request))
            and sha(BASE/"export"/(name+".json")) == request["native_sha256"]
            and sha(directory/"authorization.json") == request["inputs"]["authorization"],
            "reservation does not match the sealed deployment")
    print(json.dumps(dict(start=time.monotonic_ns(), space=room(BASE, directory),
                          key=request["key"], ordinal=index, private_inode=inode)), flush=True)
    engine.execute(BASE, exe, BASE, folder/"work", folder/"raw", request, network=network)
    print(json.dumps(dict(end=time.monotonic_ns(), space=room(BASE, directory), status=0)), flush=True)


if __name__ == "__main__":
    main()
