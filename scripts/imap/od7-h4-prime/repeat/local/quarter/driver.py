"""Run registered §172 quarter-rate controls on the local loopback."""
import argparse
import os
from pathlib import Path
import re
import resource
import shutil
import subprocess
import sys
import time
import traceback

from profile import FORWARD, REVERSE, RATE, TIMEOUT, LAB, binding, derive, timing
from install import WORK, MARKER

from connections.writers import adopt_children, join_group, require_sealed
from observer.driver import seal, stamp
from run import FLOOR, MAP, PORTS, check, config, place, put, read, sha, utc


PROTOCOL = Path("docs/testing/imap/0.75/od7-local-172/PROTOCOL.md")
SECTION = Path("target/od7-pipeline-075/section-172")
MODES = ["baseline"] + ["off_off"] * 4 + ["off_on"] * 4
ORDERS = [FORWARD] + [FORWARD, REVERSE] * 2 + [REVERSE, FORWARD] * 2
MATCHES = ("q01-off-off", "q03-off-off")


def layout():
    base, d = (Path(os.environ[name]).resolve(strict=True) for name in ("W", "D"))
    check(base == WORK and (base / "owned-172").read_text().strip() == MARKER and
          d == SECTION.resolve(), "wrong workspace")
    check(set(range(8)) <= os.sched_getaffinity(0) and os.sysconf("SC_CLK_TCK") == 100,
          "CPU profile")
    check(min(shutil.disk_usage(p).free for p in (base, d)) > 2**31 + FLOOR, "disk floor")
    return base, d


def dependencies():
    names = ("run.py", "observer/driver.py", "connections/writers.py",
             "audit/historical_schedule.py", "audit/local_audit.py",
             "quarter/install.py", "quarter/profile.py")
    return {name: sha(LAB / name) for name in names}


def profile(spec):
    return argparse.Namespace(family="buffer", shape="full", mode="legacy", mask="off",
                              build=spec["build"], tag=spec["tag"],
                              reverse=spec["order"] == REVERSE, barrier=False,
                              delays="0,0,0", omit_tick=False, omit_member=False)


def register():
    base, d = layout()
    file = d / "registration.json"
    check(not file.exists(), "registration already exists")
    schedules = {order: derive(d.parent / "section-161", order)[3]["schedules"]
                 for order in (FORWARD, REVERSE)}
    cases = []
    for index, (mode, order) in enumerate(zip(MODES, ORDERS, strict=True)):
        variant = "obs01" if mode == "baseline" else "obs02"
        _, _, _, pins = stamp(base, d, variant)
        tag = f"q{index:02d}-" + mode.replace("_", "-")
        cases.append(dict(tag=tag, mode=mode, order=order, schedules=schedules[order], **pins))
    doc = dict(section=172, scope="local_loopback", qualification=False, registered=utc(),
               runner_sha256=sha(Path(__file__)), protocol_sha256=sha(PROTOCOL),
               dependencies=dependencies(), cases=cases, mask="off", map_sha256=MAP,
               leader=2, term=1, cpu=[1, 2, 3], pacer=4, cap=1024, generator="linux", hz=100,
               value_bytes=128, rate=RATE, rate_percent=25, timeout_s=TIMEOUT, timing=timing(),
               baseline_comparison=list(MATCHES),
               rule="verified baseline and matching OFF, four verified OFF/OFF before OFF/ON")
    put(file, doc)
    print(file.name, sha(file), flush=True)


def registration(d, pin):
    file = d / "registration.json"
    reg = read(file)
    check(sha(file) == pin and reg["section"] == 172 and reg["scope"] == "local_loopback" and
          reg["qualification"] is False and reg["protocol_sha256"] == sha(PROTOCOL) and
          reg["runner_sha256"] == sha(Path(__file__)) and
          reg["dependencies"] == dependencies(), "registration mismatch")
    check(reg["rate"] == RATE and reg["rate_percent"] == 25 and
          reg["timeout_s"] == TIMEOUT and reg["timing"] == timing(TIMEOUT) and
          reg["leader"] == 2 and reg["term"] == 1 and reg["map_sha256"] == MAP and
          reg["baseline_comparison"] == list(MATCHES), "unregistered profile")
    cases = reg["cases"]
    check([r["mode"] for r in cases] == MODES and [r["order"] for r in cases] == ORDERS and
          [r["build"] for r in cases] == ["obs01"] + ["obs02"] * 8 and
          [r["tag"] for r in cases] == [
              f"q{i:02d}-" + mode.replace("_", "-") for i, mode in enumerate(MODES)
          ], "changed matrix")
    return file, reg


def prepare(base, d, spec, work):
    build, binary, server, pins = stamp(base, d, spec["build"])
    check(all(spec[key] == value for key, value in pins.items()), "build changed")
    for sub in ("control", "evidence", "private", "tmp"):
        (work / sub).mkdir()
    cfg = config(work, profile(spec))
    check(cfg["order"] == spec["order"], "wrong dispatch order")
    put(work / "config.json", cfg)
    name = str(work / "config.json")
    argv = ["taskset", "--cpu-list", "0,5-7", str(binary),
            "--ignored", "--nocapture", "--test-threads=1", "--exact"]
    env = dict(PATH="/usr/bin:/bin", LANG="C.UTF-8", HOME=str(work / "tmp"),
               TMPDIR=str(work / "tmp"), HYDRACACHE_RUN_DAEMON_PROCESS_E2E="1",
               HC_OD7_LOCAL_162="local_loopback", HC_OD7_REPEAT_OBSERVATION="off",
               HC_OD7_RATE_PERCENT="25", HYDRACACHE_OD7_QUICKACK_VARIANT="E",
               HYDRACACHE_OD7_FIXED_OWNERS="1",
               HYDRACACHE_OD7_FIXED_OWNERS_PORTS=",".join(map(str, PORTS)),
               HYDRACACHE_OD7_FIXED_OWNERS_REFERENCE=str(work / "reference.json"))
    with (work / "registration.log").open("xb") as log:
        proc = subprocess.run(argv + ["od7_fixed_owners_register"], cwd=build / "src",
                              env=dict(env, HYDRACACHE_OD7_FIXED_OWNERS_AX42_CONFIG=name),
                              timeout=75, stdout=log, stderr=subprocess.STDOUT)
    check(proc.returncode == 0, "offline owner registration failed")
    ref = read(work / "reference.json")
    check(ref["build"] == dict(daemon_sha256=pins["server_sha256"],
                               harness_sha256=pins["harness_sha256"]),
          "unexpected compiled daemon path")
    put(work / "bound-windows.json", binding(ref, d.parent / "section-161", spec))
    env.update(HYDRACACHE_OD7_H4_AX42_CONFIG=name, HYDRACACHE_OD7_LOCAL_TRACE_BUFFER="0")
    if spec["mode"] != "baseline":
        (work / "observer").mkdir()
        env.update(HYDRACACHE_OD7_LOCAL_PROGRESS_ROOT=str(work / "observer"),
                   HYDRACACHE_OD7_LOCAL_PROGRESS=str(int(spec["mode"] == "off_on")))
    return build, binary, server, argv + ["od7_local_162"], env


def native(base, d, work, build, binary, server, argv, env, out):
    put(work / "launch.json", dict(argv=argv, env=env))
    ctl = work / "control"
    stop = ctl / "stop_file.json"
    handshakes, before = 0, None

    def request_stop():
        if not stop.exists():
            put(stop, {"reason": "local diagnostic stop"})

    with (work / "process.log").open("xb") as log:
        usage = resource.getrusage(resource.RUSAGE_CHILDREN)
        start = next_disk = time.monotonic()
        proc = subprocess.Popen(argv, cwd=build / "src", env=env, stdout=log,
                                stderr=subprocess.STDOUT, start_new_session=True)
        out["native_started"] = utc()
        try:
            while True:
                now = time.monotonic()
                check(now - start < TIMEOUT, "diagnostic timeout")
                if proc.poll() is not None:
                    break
                if handshakes < 2:
                    stem = "placement_post_" if handshakes else "placement_"
                    req = ctl / (stem + "request.json")
                    if req.is_file():
                        before = place(req, ctl / (stem + "ready.json"),
                                       proc.pid, binary, server, before, "0")
                        handshakes += 1
                if now >= next_disk:
                    next_disk = now + 1
                    low = min(shutil.disk_usage(p).free for p in (base, d))
                    out["min_space"] = min(low, out.get("min_space", low))
                    check(low >= FLOOR + 512 * 1024**2, "insufficient space to drain")
                time.sleep(0.02 if not handshakes else 0.1)
        finally:
            out["controller_elapsed_s"] = time.monotonic() - start
            out["writers"] = join_group(proc, request_stop)
            require_sealed(out["writers"])
            used = resource.getrusage(resource.RUSAGE_CHILDREN)
            out.update(native_exit=proc.returncode, placement_handshakes=handshakes,
                       cpu_with_drain=dict(user_s=used.ru_utime - usage.ru_utime,
                                           system_s=used.ru_stime - usage.ru_stime))
    check(not out["writers"]["requested"] and not out["writers"]["sent"], "forced termination")
    verdict = read(work / "evidence/verdict.json")
    check(proc.returncode == 0 and verdict["passed"], "fixture refused")
    check(handshakes == 2, "placement incomplete")


def outcome(work, out):
    if out["exit_code"] == 0:
        return "completed"
    issue = out.get("issue")
    if issue == "diagnostic timeout":
        return "timeout"
    if issue != "fixture refused":
        return "technical_stop"
    evidence = work / "evidence"
    verdict = read(evidence / "verdict.json")
    n = verdict.get("attempted_blocks", 0)
    if n:
        terminal = read(evidence / f"block-{n-1:03}.json")
        phase = (terminal.get("measurement") or terminal["warmup"])["phase"]
        if (phase["first_failure_id"] is not None and phase["peak_active"] == 1024 and
                phase["attempts"][-1]["issue"].get("kind") == "in_flight_limit"):
            return "capacity_stop"
    elif not (evidence / "preload.json").exists():
        issue = verdict.get("error") or ""
        if re.match(r"different leader slot: expected 2, observed [01]\b", issue):
            return "leader_mismatch"
        if issue == "quarter-rate diagnostic expected stable election term 1":
            witness = read(evidence / "quarter-authority.json")
            if witness["observed_term"] != witness["expected_term"] == 1 and not witness["passed"]:
                return "term_mismatch"
        if issue.startswith("members disagree on authority:") or issue.startswith("stale or changed term, epoch"):
            return "authority_disagreement"
    return "technical_stop"


def run_case(base, d, spec, pin):
    tag = spec["tag"]
    check(re.fullmatch(r"[a-z0-9-]+", tag), "unexpected tag")
    dest = d / "runs" / (tag + ".tar.gz")
    dest.parent.mkdir(exist_ok=True)
    check(not dest.exists() and not dest.with_suffix(".partial").exists() and
          not (dest.parent / (tag + ".json")).exists(), "results already exist")
    work = base / "work" / tag
    work.mkdir(parents=True)
    out = dict(vars(profile(spec)), scope="local_loopback", qualification=False,
               order=spec["order"], started=utc(), runner_sha256=sha(Path(__file__)),
               registration_sha256=pin, observer=spec["mode"], exit_code=1, buffer_faults=[],
               rate=RATE, rate_percent=25, timeout_s=TIMEOUT,
               **{key: spec[key] for key in ("server_sha256", "harness_sha256", "overlay_sha256")})
    try:
        build, binary, server, argv, env = prepare(base, d, spec, work)
        out["registration_exit"] = 0
        native(base, d, work, build, binary, server, argv, env, out)
        out["exit_code"] = 0
    except Exception as exc:
        out["issue"] = str(exc)
        (work / "controller.log").write_text(traceback.format_exc(), encoding="utf-8")
    if "native_started" in out:
        require_sealed(out["writers"])
    out["buffer_faults"] = sorted(p.parent.name for p in work.glob(
        "od7-h4-private-marks-*/member-*/od7-local-buffer-fault"))
    if out["buffer_faults"]:
        out.update(exit_code=1, issue="buffer fault")
    try:
        out["status"] = outcome(work, out)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        out.update(exit_code=1, status="technical_stop", classification_error=str(exc))
    out["finished"] = utc()
    shutil.copyfile(__file__, work / "runner.py.txt")
    put(work / "receipt.json", out)
    seal(work, dest, out)
    return out["status"]


def full(row):
    cpu = row.get("cpu", {})
    return (row.get("status") == "verified" and len(row.get("windows", [])) == 16 and
            row.get("p99_passed") == 6 and cpu.get("every_process_passed") is True and
            cpu.get("aggregate_passed") is True and row.get("owner_map", {}).get("problems") == [])


def disabled(row, observer):
    windows = observer.get("windows", [])
    return (full(row) and observer.get("status") == "complete" and len(windows) == 8 and
            all(w["index"] == n and w["arm"] == row["order"][n] and
                not w["on"] and w["measurement_present"] and
                sorted(m["slot"] for m in w["members"]) == [0, 1, 2] and
                all(m["written"] == m["attempted"] == m["dropped"] == 0 for m in w["members"])
                for n, w in enumerate(windows)))


def decision(doc, pin, controls, archives):
    check(controls["registration_sha256"] == pin, "different registration")
    specs, rows = doc["cases"], controls["rows"]
    check(len(specs) == len(rows) == 9 and [s["mode"] for s in specs] == MODES, "registration roster")
    check(all((r["tag"], r["mode"], r["order"]) == (s["tag"], s["mode"], s["order"])
              for r, s in zip(rows, specs, strict=True)), "reordered controls")
    check(all(r["status"] == "unissued" for r in rows[5:]), "ON already attempted")
    check(set(archives) <= {r["tag"] for r in rows[:5]}, "unexpected OFF evidence")

    failures = []
    complete = 0
    for i, row in enumerate(rows[:5]):
        tag = row["tag"]
        if tag not in archives:
            check(row["status"] == "unissued", "reported run without archive")
            failures.append(tag + ": archive missing")
            continue
        check(archives[tag] == row.get("archive_sha256"), "wrong archive")
        obs = row.get("observer", {})
        if obs.get("sha256") != archives[tag] or obs.get("tag") != tag or obs.get("mode") != row["mode"]:
            failures.append(tag + ": unbound receipts")
            continue
        if i == 0:
            if not (full(row) and obs.get("verified_baseline_absence") is True):
                failures.append(tag + ": baseline incomplete or changed")
        elif disabled(row, obs):
            complete += 1
        else:
            failures.append(tag + ": " + row["status"])
    matches = controls["baseline_matches"]
    check(set(matches) == set(MATCHES), "baseline comparison roster")
    for tag in MATCHES:
        match = matches[tag]
        if not (tag in archives and rows[0]["tag"] in archives and match["passed"] is True and
                match["baseline_sha256"] == archives[rows[0]["tag"]] and
                match["archive_sha256"] == archives[tag]):
            failures.append(tag + ": baseline comparison did not pass")
    if controls.get("controls_admissible") is not True:
        failures.append("independent controls did not admit OFF/ON")
    return dict(registered=pin, complete_passes=complete,
                accepted=not failures and complete == 4 and controls["off_off_passed"] == 4,
                issues=failures, archives=archives)


def admit(d, reg, pin):
    report = d / "independent-controls.json"
    runs = d / "runs"
    entries = {}
    for spec in reg["cases"][:5]:
        tag = spec["tag"]
        receipt, archive = runs / (tag + ".json"), runs / (tag + ".tar.gz")
        if not receipt.exists() and not archive.exists():
            continue
        record = read(receipt)
        stamped = record["receipt"]
        entries[tag] = sha(archive)
        check(entries[tag] == record["sha256"] and stamped["registration_sha256"] == pin and
              stamped["runner_sha256"] == reg["runner_sha256"] and
              stamped["server_sha256"] == spec["server_sha256"] and
              stamped["harness_sha256"] == spec["harness_sha256"] and
              stamped["overlay_sha256"] == spec["overlay_sha256"] and
              stamped["timeout_s"] == TIMEOUT and stamped["rate"] == RATE,
              "archive mismatch")
    result = decision(reg, pin, read(report), entries)
    result["controls"] = sha(report)
    return result


def execute(mode, pin):
    base, d = layout()
    _, reg = registration(d, pin)
    if mode == "off_on":
        admission = read(d / "off-off-admission.json")
        check(admission == admit(d, reg, pin) and admission["accepted"] is True,
              "OFF/OFF not admitted")
    if mode == "off_off":
        case = reg["cases"][0]
        record = read(d / "runs" / (case["tag"] + ".json"))
        check(record["receipt"]["registration_sha256"] == pin and
              record["sha256"] == sha(d / "runs" / (case["tag"] + ".tar.gz")) and
              record["receipt"]["status"] not in ("technical_stop", "timeout"),
              "baseline infrastructure prerequisite")
    adopt_children()
    for spec in reg["cases"]:
        if spec["mode"] != mode:
            continue
        layout()
        print("starting", spec["tag"], utc(), flush=True)
        status = run_case(base, d, spec, pin)
        print(status, flush=True)
        if status in ("technical_stop", "timeout"):
            return 1
        time.sleep(2)
    return 0


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("action", choices=("register", "admit", "baseline", "off_off", "off_on"))
    cli.add_argument("--pin")
    opt = cli.parse_args()
    check(opt.action == "register" or bool(re.fullmatch("[0-9a-f]{64}", opt.pin or "")),
          "expected the registered SHA-256")
    os.umask(0o077)
    if opt.action == "register":
        register()
    elif opt.action == "admit":
        _, folder = layout()
        _, reg = registration(folder, opt.pin)
        result = admit(folder, reg, opt.pin)
        put(folder / "off-off-admission.json", result)
        print(result)
    else:
        sys.exit(execute(opt.action, opt.pin))
