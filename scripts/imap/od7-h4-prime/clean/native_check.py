"""Check the §174 schedules using the archived Rust registration test in WSL.

Use unshare --user --map-root-user --mount --net --propagation private.
The runner accepts only the Rust test which writes a registration.
"""
import argparse
from collections import Counter, defaultdict
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

import controller

WORK = Path("target/od7-pipeline-075")
BINARIES = WORK / "section-162/binaries/plain01.tar.gz"
PREVIOUS = WORK / "section-161"
ACCOUNTING = Path("docs/testing/imap/0.75/od7-local-161/accounting.json")
DAEMON = "target/release/hydracache-server"
NET = Path("/proc/self/ns/net")
MOUNT = Path("/proc/self/ns/mnt")
TEST = "od7_fixed_owners_register"
MAP = controller.MAP
PORTS = [18525, 26211, 24747, *range(24611, 24620)]
BLOCK = ("name", "phase", "count", "prefix", "dispatch")
SLOT = ("id", "owner", "endpoint", "partitions", "operation", "use_index", "predecessors")
SHA = controller.file_sha


def require(condition, message):
    if not condition:
        raise ValueError(message)


def write_json(path, value):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, sort_keys=True, indent=2)
        stream.write("\n")


def compact_digest(value):
    encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def take_binaries(root):
    import tarfile

    receipt = read(BINARIES.with_suffix("").with_suffix(".json"))
    require(BINARIES.stat().st_size == receipt["bytes"] and SHA(BINARIES) == receipt["archive_sha256"],
            "binary archive differs from receipt")
    files = receipt["files"]
    harnesses = [n for n in files if re.fullmatch(r"target/release/deps/hc2_daemon_process-[0-9a-f]+", n)]
    require(len(harnesses) == 1 and set(files) == {DAEMON, *harnesses}, "unexpected binary roster")
    harness_name = harnesses[0]
    with tarfile.open(BINARIES) as t:
        require(Counter(m.name for m in t) == Counter(files.keys()), "unexpected binary archive members")
        bodies = {}
        for name in files:
            member = t.getmember(name)
            require(member.isfile(), "archive binary is not a regular file")
            bodies[name] = t.extractfile(member).read()
            require(hashlib.sha256(bodies[name]).hexdigest() == files[name], "archive binary SHA differs")
    match = re.findall(rb"/var/tmp/[a-zA-Z0-9._/-]{5,200}/release/hydracache-server", bodies[harness_name])
    require(len(set(match)) == 1, "cannot identify the embedded daemon path")
    daemon = Path(match[0].decode("ascii"))
    harness = root / "hc2_daemon_process"
    require(daemon.is_relative_to("/var/tmp") and ".." not in daemon.parts and not daemon.exists(),
            "private daemon path is invalid or already occupied")
    for path, body in ((daemon, bodies[DAEMON]), (harness, bodies[harness_name])):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as stream:
            stream.write(body)
        path.chmod(0o500)
    return harness, daemon, dict(harness_sha256=files[harness_name], daemon_sha256=files[DAEMON])


def historical(count, ledger):
    import tarfile

    names = {1024: ("rshort-02-p", "short-e-linux-both-1-p"),
             12288: ("rplain-01-p", "plain-e-linux-both-1-p"),
             16384: ("rplain-01-p", "plain-e-c1-both-1-p")}
    scope, attempt = names[count]
    pin = ledger[scope, attempt]
    base = PREVIOUS / scope / "attempts" / attempt / "archive"
    raw = base / "evidence.tar.gz"
    ticket = read(base / "verified-transfer.json")
    require(SHA(raw) == ticket["archive_sha256"] == pin, "historical archive pin differs")
    required = ("evidence/plan.json", "evidence/owners-reference.json")
    with tarfile.open(raw) as t:
        manifest = t.extractfile("export-receipt.json").read()
        require(hashlib.sha256(manifest).hexdigest() == ticket["manifest_sha256"],
                "historical export manifest differs")
        records = json.loads(manifest)["files"]
        values = []
        for name in required:
            body = t.extractfile(name).read()
            require(hashlib.sha256(body).hexdigest() == records[name]["sha256"], "historical data differs")
            values.append(json.loads(body))
    plan, wrapped = values
    reference = wrapped["reference"]
    require(reference["map_sha256"] == MAP and reference["leader_slot"] == 2
            and len(reference["owners"]) == 271 and reference["quickack_variant"] == "E",
            "historical map or policy differs")
    require(plan["family"] == "read" and plan["route"] == "owner" and plan["seed"] == 75007
            and plan["payload_bytes"] == 128 and plan["phase"] == "h4-ax42"
            and len(plan["keys"]) == 271 and len(plan["slots"]) == count, "historical workload differs")
    slots = [{key: value[key] for key in SLOT} for value in plan["slots"]]
    require(all(row["id"] == index and row["owner"] == row["endpoint"]
                and len(row["partitions"]) == 1
                and row["owner"] == reference["owners"][row["partitions"][0]]["primary"]
                and row["operation"] == "get" and not row["predecessors"]
                for index, row in enumerate(slots)), "invalid historical GET plan")
    return reference, slots, dict(attempt=attempt, archive_sha256=pin)


def config(folder, row):
    files = ("stop_file", "placement_request", "placement_ready",
             "placement_post_request", "placement_post_ready")
    control = {name: str(folder / (name + ".json")) for name in files}
    stage = "policy_comparison" if row["phase"] == "comparison" else row["phase"]
    return dict(schema_version=2, quickack_variant=row["policy"], kind="owner_get",
                observation_sensors="off", arm_a=row["arm_a"], arm_b=row["arm_b"],
                order=row["order"], stage=stage, operations_per_block=row["ops"],
                warmup_operations=row["warmup"], evidence_dir=str(folder / "evidence"),
                private_root=str(folder / "private"), network={"kind": "local_loopback"},
                control=dict(pacer_cpu=4, **control))


def rust_block(value):
    block = {k: value[k] for k in BLOCK}
    block["dispatch"] = dict(sorted(value["dispatch"].items()))
    block["dispatch"]["arm"] = dict(sorted(block["dispatch"]["arm"].items()))
    return block


def verified_reference(ref, previous, slots, row, build):
    require(ref["schema_version"] == 2 and ref["quickack_variant"] == row["policy"]
            and ref["build"] == build and ref["leader_slot"] == 2
            and ref["map_sha256"] == MAP and ref["owners"] == previous["owners"]
            and ref["roster"] == previous["roster"] and ref["roster"]["ports"] == PORTS
            and ref["cpu"] == previous["cpu"], "native reference identity differs")
    roster = {key: ref["roster"][key] for key in ("ports", "identities")}
    owners = [{key: p[key] for key in ("primary", "backup")} for p in ref["owners"]]
    require(compact_digest(["od7-fixed-owners-v1", roster, 2, owners]) == MAP, "map SHA differs")
    cfg = config(Path("/tmp"), row)
    blocks = ref["blocks"]
    require(len(blocks) == 2 * len(row["order"]) and set(ref["plans"]) == {b["name"] for b in blocks},
            "native schedule coverage differs")
    for i, block in enumerate(blocks):
        phase = "warmup" if i % 2 == 0 else "measurement"
        name = f"block-{i // 2:03}-{phase}"
        prior = previous["plans"][name]
        closed = row["mode"] == "c1"
        expected = dict(name=name, phase="h4-ax42", count=cfg["warmup_operations"] if i % 2 == 0
                        else cfg["operations_per_block"], prefix=i % 2 == 0,
                        dispatch=dict(kind="owner_get", stage=cfg["stage"], arm=cfg["arm_a"],
                                      label=row["order"][i // 2], mode="closed" if closed else "paced",
                                      limit=1 if closed else 1024, rate=None if closed else 1745.185762579507,
                                      pacer_cpu=4, grid_cpus=["1", "2", "3"], namespace_isolated=False,
                                      observation_sensors="off", sdk_request_stages_observed=False,
                                      server_request_events_observed=False))
        require(block == expected, f"plan dimensions or observation state differs in {name}")
        hashes = ref["plans"][name]
        require(hashes.keys() == prior.keys() and all(hashes[key] == prior[key] for key in hashes
                if key != "schedule_sha256"), f"key sequence, endpoints or gap histogram differs in {name}")
        for plan, item in ((hashes, block), (prior, previous["blocks"][i])):
            require(compact_digest([rust_block(item), slots[:item["count"]]]) == plan["schedule_sha256"],
                    f"ordered Rust schedule SHA differs in {name}")


def invoke(out, test_root, row, harness, negative=None):
    out.mkdir()
    folder = test_root / row["attempt_id"]
    folder.mkdir()
    cfg = config(folder, row)
    variant = row["policy"]
    message = None
    if negative == "order":
        cfg["order"] = "ABABABAB"
        message = b"unregistered AX42 block plan"
    elif negative == "mask":
        cfg["observation_sensors"] = "server"
        message = b"unregistered repeat observation mask"
    elif negative == "count":
        cfg["operations_per_block"] = 12288
        message = b"unregistered AX42 block plan"
    elif negative == "variant":
        variant = "E" if variant == "B" else "B"
        message = b"unregistered or mismatched paired QUICKACK variant"
    elif negative is not None:
        raise ValueError("unknown negative case")
    cfg_path = out / "config.json"
    write_json(cfg_path, cfg)
    target = out / "reference.json"
    env = dict(PATH="/usr/bin:/bin", LANG="C.UTF-8", TMPDIR=str(folder),
               HYDRACACHE_RUN_DAEMON_PROCESS_E2E="1", HC_OD7_LOCAL_162="local_loopback",
               HC_OD7_REPEAT_OBSERVATION=cfg["observation_sensors"],
               HYDRACACHE_OD7_QUICKACK_VARIANT=variant, HYDRACACHE_OD7_FIXED_OWNERS="1",
               HYDRACACHE_OD7_FIXED_OWNERS_PORTS=",".join(map(str, PORTS)),
               HYDRACACHE_OD7_FIXED_OWNERS_REFERENCE=str(target),
               HYDRACACHE_OD7_FIXED_OWNERS_AX42_CONFIG=str(cfg_path))
    command = ["/usr/bin/taskset", "--cpu-list", "0,5-7", str(harness),
               "--ignored", "--nocapture", "--test-threads=1", "--exact", TEST]
    write_json(out / "invocation.json", {"argv": command, "env": env, "negative": negative})
    proc = subprocess.run(command, env=env, cwd=folder, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, timeout=60, check=False)
    (out / "registration.log").write_bytes(proc.stdout)
    (out / "registration.exit").write_text(f"{proc.returncode}\n")
    require(b"running 1 test" in proc.stdout, "Rust selected an unexpected test")
    if negative is None:
        require(proc.returncode == 0 and b"test result: ok. 1 passed" in proc.stdout and target.is_file(),
                f"Rust registration failed in {row['attempt_id']}")
        return read(target)
    require(proc.returncode == 101 and message in proc.stdout and not target.exists(),
            f"Rust did not produce the expected refusal for {negative}")
    return None


def calibration_rows():
    for policy, mode in controller.CELLS:
        arm = dict(generator=mode, marked=False)
        yield dict(attempt_id=f"calibration-{policy.lower()}-{mode}", phase="calibration", policy=policy,
                   mode=mode, order="ABBA", ops=1024, warmup=271, arm_a=arm, arm_b=arm)


def verify_namespaces():
    import fcntl

    uid_map = Path("/proc/self/uid_map").read_text().split()
    require(len(uid_map) == 3 and uid_map[0] == "0" and uid_map[2] == "1",
            "an isolated single-user namespace is required")
    current_user = Path("/proc/self/ns/user").stat()
    # NS_GET_USERNS returns an fd for the user namespace that owns this namespace.
    for path in (MOUNT, NET):
        with path.open("rb") as namespace:
            owner_fd = fcntl.ioctl(namespace, 0xb701)
            try:
                owner = os.fstat(owner_fd)
                require(os.path.samestat(owner, current_user), f"{path.name} namespace is shared")
            finally:
                os.close(owner_fd)


def run(out):
    verify_namespaces()
    require({0, 5, 6, 7}.issubset(os.sched_getaffinity(0)), "fixture affinity unavailable")
    sources = {p.as_posix(): SHA(p) for p in (ACCOUNTING, BINARIES, BINARIES.with_suffix("").with_suffix(".json"),
               Path(__file__).resolve().relative_to(Path.cwd()), Path(controller.HERE).relative_to(Path.cwd()))}
    plan = controller.make_plan("native-174", SHA(Path(controller.PROTOCOL)), SHA(BINARIES), sources)
    write_json(out / "plan.json", plan)
    ledger = {(r["scope"], r["attempt"]): r.get("archive_sha256") for r in read(ACCOUNTING)["details"]}
    prior = {n: historical(n, ledger) for n in (1024, 12288, 16384)}
    records, groups = [], defaultdict(dict)
    rows = [*calibration_rows(), *plan["slots"]]
    with tempfile.TemporaryDirectory(prefix="od7-174-", dir="/tmp") as name:
        work = Path(name)
        backing = work / "var-tmp"
        backing.mkdir()
        mount = subprocess.run(["/usr/bin/mount", "--bind", str(backing), "/var/tmp"],
                               capture_output=True, check=False)
        (out / "mount.log").write_bytes(mount.stdout + mount.stderr)
        mount.check_returncode()
        try:
            harness, daemon, build = take_binaries(work)
            for row in rows:
                identity = row["attempt_id"]
                ref = invoke(out / identity, work, row, harness)
                old, slots, _ = prior[row["ops"]]
                verified_reference(ref, old, slots, row, build)
                key = row["phase"], row["mode"], row["order"]
                normalized = {k: v for k, v in ref.items() if k != "quickack_variant"}
                peers = groups[key]
                require(all(normalized == value for value in peers.values()),
                        "matched reference changed across policy or repeat")
                peers[row["policy"]] = normalized
                records.append(dict(row=row, windows=len(ref["blocks"]),
                                    reference_sha256=SHA(out / identity / "reference.json")))
                print(f"{identity}: {len(ref['blocks'])} registered windows", flush=True)
            require(all(set(group) == {"B", "E"} for group in groups.values()), "unpaired B/E reference")
            for negative in ("order", "mask", "count", "variant"):
                row = {"attempt_id": f"reject-{negative}", **{k: v for k, v in
                       next(r for r in plan["slots"] if r["mode"] == "c1").items() if k != "attempt_id"}}
                invoke(out / row["attempt_id"], work, row, harness, negative)
                print(f"{row['attempt_id']}: expected refusal", flush=True)
            require(SHA(daemon) == build["daemon_sha256"] and SHA(harness) == build["harness_sha256"],
                    "fixture binary changed during registration")
        finally:
            unmount = subprocess.run(["/usr/bin/umount", "/var/tmp"], capture_output=True, check=False)
            (out / "unmount.log").write_bytes(unmount.stdout + unmount.stderr)
            unmount.check_returncode()
    write_json(out / "summary.json", dict(phase="rust-offline-registration", baseline=[a[2] for a in prior.values()],
               rounds=len(plan["slots"]), calibrations=4, negatives=4, matched_groups=len(groups),
               records=records, checked_windows=sum(r["windows"] for r in records), build=build,
               emitted_gets=0, execution_authorized=False, qualification=False))
    with (out / "SHA256SUMS").open("x", encoding="ascii") as stream:
        for path in sorted(p for p in out.rglob("*") if p.is_file() and p.name != "SHA256SUMS"):
            stream.write(f"{SHA(path)}  {path.relative_to(out).as_posix()}\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path, help="new output directory below the §174 native work area")
    args = parser.parse_args()
    base = (WORK / "section-174/native").resolve()
    out = args.out.resolve()
    require(out.parent == base, "output must be a new direct child of the §174 native work area")
    out.mkdir(parents=True)
    run(out)


if __name__ == "__main__":
    main()
