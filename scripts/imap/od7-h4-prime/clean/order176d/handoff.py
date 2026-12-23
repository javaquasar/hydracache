"""Run only the local §176d test and fixed-owner registrar in a private Linux namespace."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import matrix as m


REGISTER = "od7_fixed_owners_register"
CYCLE = "imap_od7::h4_ax42::order176b::cycle::native::od7_order176d_native_cycle"
REG_CFG = "HYDRACACHE_OD7_FIXED_OWNERS_AX42_CONFIG"
RUN_CFG = "HYDRACACHE_OD7_H4_AX42_CONFIG"
PORTS = "18525,26211,24747,24611,24612,24613,24614,24615,24616,24617,24618,24619"


def preflight(bin_path, build):
    with Path("/proc/self/ns/net").open("rb") as ns:
        user = fcntl.ioctl(ns, 0xb701)
        try:
            m.need(os.path.samestat(os.fstat(user), Path("/proc/self/ns/user").stat()),
                   "private user and network namespaces required")
        finally:
            os.close(user)
    m.need(os.sched_getaffinity(0) == set(range(8)), "unexpected CPU mask")
    control = (build.parent / "control.sha256").read_text().splitlines()
    current = (build / "binaries.sha256").read_text().splitlines()
    m.need(len(control) == len(current) == 2, "executable inventory")
    harness, server = [line.split()[0] for line in current]
    m.need(m.sha(bin_path) == harness != control[1].split()[0], "harness")
    m.need(m.sha(bin_path.parent.parent / "hydracache-server") == server == control[0].split()[0], "server")
    return dict(daemon_sha256=server, harness_sha256=harness)


def invoke(binary, test, directory, env):
    m.need(test in (REGISTER, CYCLE), "unexpected executable entry")
    with (directory / "test.log").open("xb") as log:
        proc = subprocess.run([binary, "--ignored", "--exact", test, "--test-threads=1", "--nocapture"],
                              stdout=log, stderr=subprocess.STDOUT, env=env, timeout=60)
    with (directory / "test.exit").open("x") as f:
        print(proc.returncode, file=f)
    if proc.returncode:
        print((directory / "test.log").read_text(errors="replace")[-950:], flush=True)
    return proc.returncode


def arguments(folder, position):
    return dict(PATH="/usr/bin:/bin", LANG="C.UTF-8", HYDRACACHE_RUN_DAEMON_PROCESS_E2E="1",
                HYDRACACHE_OD7_QUICKACK_VARIANT="E", HYDRACACHE_OD7_FIXED_OWNERS="1",
                HYDRACACHE_OD7_FIXED_OWNERS_PORTS=PORTS,
                HYDRACACHE_OD7_FIXED_OWNERS_REFERENCE=str(folder / "reference.json"),
                HC_OD7_ORDER176B_POSITION=position, **{REG_CFG: str(folder / "config.json")})


def record_space(folder, row):
    minimum = m.boundaries(row, 0)
    # Both prospective roots are on this same filesystem. The model does not start a daemon.
    free = shutil.disk_usage(folder).free
    m.space(minimum, dict(preflight=free, scratch=free, evidence=free))
    return dict(free_bytes=free, limits=minimum, origin="local_working_filesystem")


def prepare(trial, binary, rows, executables, overlay):
    trial.mkdir()
    (trial / "registration").mkdir()
    space = {}
    for group, name, position in m.cases(rows):
        data = trial / "registration" / name
        data.mkdir()
        dst = trial / group / name
        dst.mkdir(parents=True)
        p = rows[position]
        space[name] = record_space(dst, p)
        cfg = m.configuration(p, dst)
        m.save(data / "config.json", cfg)
        config_hash = m.sha(data / "config.json")
        invoke(binary, REGISTER, data, arguments(data, position))
        m.successful(data, REGISTER)
        m.need(config_hash == m.sha(data / "config.json"), "registration modified config")
        m.check_reference(m.read(data / "reference.json"), p, executables)
        print("registered", name, flush=True)
    m.save(trial / "space-before.json", space)
    receipt = m.reconstruct(trial, rows, executables, str(trial), overlay)
    m.save(trial / "registry.json", receipt)
    print("prepared", m.sha(trial / "registry.json"), flush=True)


def cycle_env(data, target, entry):
    return arguments(data, entry["position"]) | {
        RUN_CFG: str(data / "config.json"),
        "HC_OD7_ORDER176D_CASE": entry["case"],
        "HC_OD7_ORDER176D_OUTPUT": str(target / "evidence"),
        "HC_OD7_ORDER176D_REFERENCE_SHA256": entry["reference_sha256"],
        "HC_OD7_ORDER176D_CONFIG_SHA256": entry["config_sha256"],
    }


def exercise(trial, binary, rows, executables, overlay, pin):
    reg = m.anchored(trial, rows, executables, overlay, pin)
    m.need(reg["base"] == str(trial), "wrong local root")
    chain = m.Progress(reg, pin)
    controls = []
    space = {}
    for entry in reg["entries"]:
        group, name = entry["group"], entry["case"]
        target = trial / group / name
        m.need(not any(target.iterdir()), "case already used")
        evidence = target / "evidence"
        evidence.mkdir()
        source = trial / "registration" / name
        limits = record_space(target, rows[entry["position"]])
        args = cycle_env(source, target, entry)
        for key in ("reference", "config"):
            m.need(m.sha(source / (key + ".json")) == entry[key + "_sha256"], "changed input")
        invoke(binary, CYCLE, target, args)
        m.successful(target, CYCLE)
        for key in ("reference", "config"):
            m.need(m.sha(source / (key + ".json")) == entry[key + "_sha256"], "input changed during test")
        space[name] = dict(before=limits, after=record_space(target, rows[entry["position"]]))
        verdict = m.read(evidence / "verdict.json")
        manifest = m.sha(evidence / "manifest.json")
        m.need(m.read(evidence / "owners-reference.json")["sha256"] == entry["reference_sha256"]
               == m.read(evidence / "run.json")["reference_sha256"] == verdict["reference_sha256"],
               "native reference handoff")
        print(name, verdict["passed"], verdict["attempted_blocks"], manifest, flush=True)
        if group == "matrix":
            chain.advance(entry, pin, verdict["passed"], manifest)
            m.need(verdict["passed"] is True, "stop after incomplete position")
        else:
            m.need(verdict["passed"] is False, "expected refusal")
            controls.append(dict(case=name, manifest_sha256=manifest, passed=False, issued=False))
    m.anchored(trial, rows, executables, overlay, pin)
    m.save(trial / "space-cycle.json", space)
    m.save(trial / "ledger.json", chain.complete() | {"controls": controls})


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("action", choices=["prepare", "exercise"])
    for name in ("trial", "binary", "build"):
        cli.add_argument(name, type=Path)
    cli.add_argument("--registry-sha256")
    args = cli.parse_args()
    trial = args.trial.resolve()
    exe = args.binary.resolve(strict=True)
    build = args.build.resolve(strict=True)
    executables = preflight(exe, build)
    overlay = m.sha(build / "od7-order176d.json")
    rows = m.catalog(build / "export")
    if args.action == "prepare":
        m.need(not args.registry_sha256, "no previous admission")
        prepare(trial, exe, rows, executables, overlay)
    else:
        exercise(trial, exe, rows, executables, overlay, args.registry_sha256)


if __name__ == "__main__":
    main()
