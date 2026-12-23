"""Run §159 locally on isolated loopback. No remote or qualification entry point."""
from __future__ import annotations

import argparse
import collections
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

VARIANTS = "ABCDE"
PORTS = [18525, 26211, 24747, *range(24611, 24620)]
MAP = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"
RESERVE = 64 * 1024**2
TEST = {"register": "od7_fixed_owners_register", "restarts": "od7_fixed_owners_restarts",
        "smoke": "od7_h4_owner_get_smoke", "calibration": "od7_h4_ax42_pair"}


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write(path, data):
    with path.open("x", encoding="utf-8") as out:
        json.dump(data, out, sort_keys=True, indent=2, allow_nan=False)
        out.write("\n")


def load(path):
    return json.loads(path.read_bytes())


def identity(harness, daemon, profile):
    require(harness.is_file() and daemon.is_file() and harness.parent.name == "deps"
            and harness.parent.parent == daemon.parent and daemon.parent.name == profile
            and daemon.name == "hydracache-server"
            and re.fullmatch("hc2_daemon_process-[0-9a-f]+", harness.name), "unmatched build paths")
    return {"harness_sha256": digest(harness), "daemon_sha256": digest(daemon)}


def calibration(folder, variant, marked):
    """Same policy for both labels. B optionally adds measurement-only observers."""
    return dict(schema_version=2, kind="owner_get", stage="calibration", quickack_variant=variant,
                arm_a=dict(generator="linux", marked=False), arm_b=dict(generator="linux", marked=marked),
                order="ABBA", operations_per_block=1024, warmup_operations=271,
                network=dict(kind="local_loopback"), evidence_dir=str(folder / "calibration"),
                private_root=str(folder / "private"))


def check_ref(ref, variant, build, mode):
    require(ref["schema_version"] == 2 and ref["quickack_variant"] == variant, "variant mismatch")
    require(ref["build"] == build and ref["roster"]["ports"] == PORTS and ref["leader_slot"] == 2
            and ref["map_sha256"] == MAP, "build or map mismatch")
    pairs = ref["owners"]
    for role in ("primary", "backup"):
        require(collections.Counter(p[role] for p in pairs) == {0: 91, 1: 90, 2: 90}, "role totals")
    require(all(p["primary"] != p["backup"] for p in pairs), "duplicate replica")
    names = ({"c1", "paced"} if mode == "smoke" else
             {f"block-{i:03}-{phase}" for i in range(4) for phase in ("warmup", "measurement")})
    require(set(ref["plans"]) == names, "incomplete registered plans")
    return {k: ref[k] for k in ("roster", "owners", "leader_slot", "map_sha256", "cpu", "plans", "build")}


def check_deadline(root, variant, ref_hash):
    """Continue independent arms only for a sealed, fully issued deadline-only failure."""
    files = load(root / "manifest.json")["files"]
    require(set(files) == {p.name for p in root.iterdir() if p.name != "manifest.json"}
            and all((root / k).is_file() and not (root / k).is_symlink()
                    and digest(root / k) == val for k, val in files.items()), "bad deadline seal")
    stamp = dict(schema_version=2, quickack_variant=variant, reference_sha256=ref_hash, map_sha256=MAP)

    def stamped(name):
        row = load(root / name)
        require(all(row[k] == v for k, v in stamp.items()), "deadline identity mismatch")
        return row

    verdict = stamped("verdict.json")
    stamped("run.json")
    saved_ref = load(root / "owners-reference.json")
    require(saved_ref["sha256"] == ref_hash and saved_ref["reference"] == load(root.parent / "reference.json")
            and digest(root.parent / "reference.json") == ref_hash, "wrong reference copy")
    phases = verdict["phases"]
    require(verdict["passed"] is False and [p["name"] for p in phases] in (["c1"], ["c1", "paced"]),
            "invalid failed phase order")
    for step in ("initial", "stable"):
        require(stamped(f"owners-{step}.json")["passed"] is True, "owner setup failed")
    prior = None
    for p in phases:
        phase = p["name"]
        last = p is phases[-1]
        plan = load(root / f"{phase}-plan.json")
        issued = load(root / f"{phase}.json")
        before = load(root / f"{phase}-admission.json")
        after = load(root / f"{phase}-placement-after.json")
        require(p["passed"] is (not last) and issued["passed"] is (not last)
                and p["placement_stable"] is True and p["write_counters_unchanged"] is True
                and before["placement"] == after["placement"]
                and before["write_counters"] == after["write_counters"]
                and digest(root / f"{phase}-plan.json") == before["plan_sha256"]
                == after["plan_sha256"] == p["plan_sha256"], "deadline plus placement or write drift")
        for stage in ("before-preload", "before-issue", "after"):
            require(stamped(f"owners-{phase}-{stage}.json")["passed"] is True, "owner boundary failed")
        rows = issued["phase"]["attempts"]
        require(p["attempts"] == issued["phase"]["planned"] == len(rows) == len(plan["slots"]) == 1024
                and [r["id"] for r in rows] == list(range(1024))
                and sorted(r["id"] for r in issued["reaps"]) == list(range(1024)), "incomplete drain")
        failed = set()
        successes = [0, 0, 0]
        for a, slot in zip(rows, plan["slots"]):
            s = a["endpoint_slot"]
            require(a["issue"] is None and a["restore"] is None and s == a["owner_slot"] == slot["owner"]
                    == slot["endpoint"] and s in range(3), "unrelated operation failure")
            cause = a["primary"]["issue"]
            if cause is None:
                require(a["observed_value_sha256"] == before["expected_value_sha256"], "bad GET result")
                successes[s] += 1
            else:
                require(cause["code"] == "DeadlineExceeded", "non-deadline failure")
                failed.add(a["id"])
        first = next((r["id"] for r in sorted(issued["reaps"], key=lambda r: r["sequence"])
                      if r["id"] in failed), None)
        require(last == bool(failed) and p["first_failure_id"] == first == issued["phase"]["first_failure_id"],
                "inconsistent first failure")
        if last:
            require(verdict["error"].startswith(f"owner GET {phase} failed: first failed slot Some({first}):")
                    and "DeadlineExceeded" in verdict["error"], "unexpected primary error")
        poll = load(root / f"owners-{phase}-poll-successors.json")
        require(poll["repeated_stages"] == 0 and len(poll["rows"]) == 1024
                and all(re.fullmatch(r"poll present but SDK stage chain incomplete for id \d+", issue)
                        and int(issue.split()[-1]) in failed for issue in poll["issues"]),
                "unrelated poll failure")
        ack = stamped(f"quickack-{phase}.json")
        require(ack["window"] == phase and [s["slot"] for s in ack["slots"]] == [0, 1, 2],
                "incorrect counter window")
        for j, s in enumerate(ack["slots"]):
            require(s["variant"] == variant, "different live policy")
            for key in ("value", "window_update"):
                a, b = s["before"][key], s["after"][key]
                require(all(t["failures"] == t["unbound"] == 0 and t["attempts"] == t["successes"]
                            for t in (a, b)) and all(b[k] >= a[k] >= 0 for k in a),
                        "failed or unsettled option")
                if prior:
                    prev = prior[j]["after"][key]
                    require(a == prev if key == "value" else all(a[k] >= prev[k] for k in a),
                            "counter discontinuity")
                if variant == "A":
                    require(not any(b.values()), "unexpected observation on Standard")
                if key == "value":
                    calls = successes[j] if variant in "CE" else 0
                    skips = successes[j] if variant in "BD" else 0
                    require(b["successes"] - a["successes"] == calls and b["skipped"] - a["skipped"] == skips,
                            "unreconciled delivered Values")
                elif variant in "ABC":
                    require(b["attempts"] == 0, "inactive control calls")
        prior = ack["slots"]


def execute(args, folder, variant, step, build, expected=None):
    require(shutil.disk_usage(folder).free > RESERVE, "insufficient local reserve")
    require(identity(args.harness, args.daemon, args.profile) == build, "binary changed during series")
    reference = folder / "reference.json"
    values = {k: v for k, v in os.environ.items() if not k.startswith(("HYDRACACHE_", "HC2_"))}
    values.update(HYDRACACHE_RUN_DAEMON_PROCESS_E2E="1", HYDRACACHE_OD7_FIXED_OWNERS="1",
                  HYDRACACHE_OD7_FIXED_OWNERS_REFERENCE=str(reference),
                  HYDRACACHE_OD7_FIXED_OWNERS_PORTS=",".join(map(str, PORTS)),
                  HYDRACACHE_OD7_QUICKACK_VARIANT=variant)
    if args.mode == "calibration":
        name = "HYDRACACHE_OD7_FIXED_OWNERS_AX42_CONFIG" if step == "register" else "HYDRACACHE_OD7_H4_AX42_CONFIG"
        values[name] = str(folder / "config.json")
    paths = [args.harness, args.daemon]
    if step != "register":
        require(digest(reference) == expected, "registration changed before launch")
        paths.append(reference)
        (folder / step).mkdir()
        values["HYDRACACHE_OD7_RUN_DIR"] = str(folder / step)
        if step == "smoke":
            values["HYDRACACHE_OD7_H4_LOCAL"] = "1"
    log = folder / f"{step}.log"
    test = TEST[step]
    with log.open("x", encoding="utf-8") as stream:
        for path in paths:
            print(digest(path), path, sep="  ", file=stream)
        print("outer-ns", os.readlink("/proc/self/ns/net"), sep="\n", file=stream, flush=True)
        cmd = ["unshare", "-Urn", "--", "bash", "-ec",
               'ip link set lo up; echo inner-ns; readlink /proc/self/ns/net; ip -br link; exec "$@"',
               "local", str(args.harness), "--ignored", "--exact", test, "--nocapture", "--test-threads=1"]
        tick = time.monotonic_ns()
        rc = subprocess.run(cmd, env=values, stdout=stream, stderr=subprocess.STDOUT, check=False).returncode
    result = dict(test=test, exit=rc, elapsed_ns=time.monotonic_ns()-tick, log_sha256=digest(log))
    write(folder / f"{step}-exit.json", result)
    print(variant, step, rc, flush=True)
    data = log.read_text(encoding="utf-8")
    require(f"test {test} ..." in data and "running 1 test" in data and "SKIP" not in data,
            f"{variant}/{step}: exact test missing")
    if step != "register":
        require(digest(reference) == expected, "registration changed in test")
    if rc == 0:
        require("test result: ok. 1 passed; 0 failed; 0 ignored;" in data, "test summary missing")
        if step != "register":
            require(load(folder / step / "verdict.json")["passed"] is True, "missing success verdict")
        return True
    # Keep an isolated, failed diagnostic arm. Only continue on actual operation deadlines.
    if step == "smoke" and rc == 101:
        root = folder / step
        check_deadline(root, variant, expected)
        return False
    raise ValueError(f"{variant}/{step}: unexpected failure, see {log}")


def run(args):
    require(sys.platform.startswith("linux"), "Linux loopback is required")
    root = args.output.resolve()
    require(not root.exists(), "preserve previous attempts, use a fresh output directory")
    args.harness = args.harness.resolve(strict=True)
    args.daemon = args.daemon.resolve(strict=True)
    build = identity(args.harness, args.daemon, args.profile)
    root.mkdir(parents=True, mode=0o700)
    require(subprocess.check_output(["stat", "-f", "-c", "%T", "--", root], text=True).strip()
            not in {"tmpfs", "ramfs"}, "persistent output required")
    write(root / "design.json", dict(profile=args.profile, variants=VARIANTS, build=build,
          mode=args.mode, marked=args.marked, map_sha256=MAP, ports=PORTS, qualification=False,
          controller_sha256=digest(Path(__file__))))
    hashes = {}
    common = None
    for v in VARIANTS:
        folder = root / v
        folder.mkdir()
        if args.mode == "calibration":
            (folder / "private").mkdir()
            write(folder / "config.json", calibration(folder, v, args.marked))
        execute(args, folder, v, "register", build)
        ref = folder / "reference.json"
        current = check_ref(load(ref), v, build, args.mode)
        if common is None:
            common = current
        require(current == common, "variant registrations disagree")
        hashes[v] = digest(ref)
    write(root / "registrations.json", hashes)
    if args.mode == "smoke":
        execute(args, root / "E", "E", "restarts", build, hashes["E"])
    outcomes = {v: execute(args, root / v, v, args.mode, build, hashes[v]) for v in VARIANTS}
    write(root / "outcomes.json", {"passed": all(outcomes.values()), "series": outcomes,
                                  "qualification": False, "independent_replay_required": True})
    return 0 if all(outcomes.values()) else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("output", "harness", "daemon"):
        parser.add_argument("--"+name, type=Path, required=True)
    parser.add_argument("--profile", choices=["debug", "release"], required=True)
    parser.add_argument("--mode", choices=["smoke", "calibration"], default="smoke")
    parser.add_argument("--marked", action="store_true", help="mark label B in calibration")
    args = parser.parse_args()
    if args.marked and args.mode != "calibration":
        parser.error("--marked requires --mode calibration")
    try:
        return run(args)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        print(f"STOP: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
