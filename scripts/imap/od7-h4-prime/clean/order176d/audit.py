"""Replay the frozen local §176d handoff. No process or network commands."""
import argparse
from pathlib import Path
import tarfile
import hashlib

import matrix as m


REGISTRY = "d485f45655e04278c83e1323b5f2c787d99952b604d00a857a8e096b349b2825"
TRIAL = "179503a1024efdfee6328b5728ebb9974a0f68344d9401a9f67fce9d8b08cd97"
OVERLAY = "97a623d2cbbf8b25b3e332430f8141a0f0db451929c745594f1ed58e5e224868"
HARNESS = "d6dc2bdec681b3cec0ac005216f998da8ef77fc9785e0054707c9e088022b667"
SERVER = "8980c1486067b429daa35d6339f6125ac20a9c6e952061290dfa833fd99e805f"
CONTROL = "28c08ab5359b839fe9eb8f0ed60e0d40922f21905f26cd5f71f42807f75d4764"
TEST = "imap_od7::h4_ax42::order176b::cycle::native::od7_order176d_native_cycle"
PARTIAL = dict(zip(m.CASES, (3, 2, 2, 3, 4, 4), strict=True))
MISSING = {"before-issue-late": 2, "warmup-and-before-issue": 1}
GLOBAL = {"cleanup-local", "events", "native-admission", "order176b", "owners-before-preload",
          "owners-final", "owners-reference", "placement-after", "placement-threads-after",
          "plan", "run", "scope", "verdict", "warmup-plan"}


def inventory(root, files):
    expected_dirs = {p.as_posix() for name in files for p in Path(name).parents if p != Path(".")}
    actual = set()
    dirs = set()
    for path in root.rglob("*"):
        rel = path.relative_to(root).as_posix()
        m.need(not path.is_symlink() and (path.is_dir() or path.is_file()), "linked or special item")
        (dirs if path.is_dir() else actual).add(rel)
    m.need(actual == set(files) and dirs == expected_dirs, f"inventory {root.name}")


def build_identity(stage):
    build = stage / "rust02"
    expected = {"order176b": ("install.py", "order.rs", "local.rs"),
                "order176c": ("install.py", "cycle.rs"),
                "order176d": ("install.py", "native_cycle.rs", "owner_model.rs", "observation_model.rs")}
    names = {f"{s}/{n}" for s, group in expected.items() for n in group}
    inventory(build / "tools", names)
    for name in names:
        m.need(m.sha(build / "tools" / name) == m.sha(Path(__file__).resolve().parents[1] / name), "source tool")
    m.need(m.sha(build / "od7-order176d.json") == OVERLAY, "overlay identity")
    config = m.read(build / "od7-order176d.json")
    m.need(config["execution_authorized"] is config["qualification"] is False
           and config["source_sha256"] == m.SOURCE, "overlay scope")
    for path, hashes in [(stage / "control.sha256", [SERVER, CONTROL]),
                         (build / "binaries.sha256", [HARNESS, SERVER])]:
        m.same([line.split()[0] for line in path.read_text().splitlines()], hashes, "executable list")
    with tarfile.open(build / "binaries.tar.gz") as raw:
        items = raw.getmembers()
        m.need(len(items) == 2 and all(item.isfile() for item in items), "binary inventory")
        found = {item.name: hashlib.file_digest(raw.extractfile(item), "sha256").hexdigest() for item in items}
        m.same(found, {"hydracache-server": SERVER, "deps/hc2_daemon_process-c8a73ea1215faf80": HARNESS},
               "binary mismatch")
    return dict(daemon_sha256=SERVER, harness_sha256=HARNESS)


def evidence_names(name, blocks):
    expected = set(GLOBAL)
    for i in range(blocks):
        tag = f"block-{i:03}"
        expected.add(tag)
        for label in ("before", "before-issue", "after", "warmup-poll-successors", "measurement-poll-successors"):
            if label == "measurement-poll-successors" and MISSING.get(name) == i:
                continue
            expected.add(f"owners-{tag}-{label}")
    return {f"{s}.json" for s in expected}


def verify_space(row, record):
    limits = m.boundaries(row, 0)
    free = record["free_bytes"]
    m.same(record, dict(free_bytes=free, limits=limits, origin="local_working_filesystem"), "space receipt")
    m.space(limits, dict.fromkeys(limits, free))
    return free


def replay(stage):
    trial, build = stage / "trial-01", stage / "rust02"
    rows = m.catalog(build / "export")
    identity = build_identity(stage)
    m.need((trial / "registry.sha256").read_text().strip() == REGISTRY == m.sha(trial / "registry-before.json"),
           "registry copy before handoff")
    reg = m.anchored(trial, rows, identity, OVERLAY, REGISTRY)
    seq = m.Progress(reg, REGISTRY)
    pre, cycle = [m.read(trial / f"space-{name}.json") for name in ("before", "cycle")]
    m.need(set(pre) == set(cycle) == {x["case"] for x in reg["entries"]}, "missing space check")
    required = {"ledger.json", "registry.json", "space-before.json", "space-cycle.json"}
    report, failures = [], []
    for entry in reg["entries"]:
        name, pos, group = entry["case"], entry["position"], entry["group"]
        p = rows[pos]
        m.need(set(cycle[name]) == {"before", "after"}, "space bounds")
        free = [verify_space(p, rec) for rec in (pre[name], cycle[name]["before"], cycle[name]["after"])]
        root = trial / group / name
        m.successful(root, TEST)
        folder = root / "evidence"
        blocks = PARTIAL.get(name, len(p["blocks"]))
        needed = evidence_names(name, blocks)
        inventory(folder, needed | {"manifest.json"})
        m.same(m.read(folder / "manifest.json"),
               dict(schema_version=1, files={f: m.sha(folder / f) for f in needed}), "manifest contents")
        for f in needed | {"manifest.json"}:
            required.add(f"{group}/{name}/evidence/{f}")
        for f in ("test.log", "test.exit"):
            required.update((f"{group}/{name}/{f}", f"registration/{name}/{f}"))
        required.update((f"registration/{name}/reference.json", f"registration/{name}/config.json"))
        sha = entry["reference_sha256"]
        ref = m.read(trial / "registration" / name / "reference.json")
        m.same(m.read(folder / "owners-reference.json"), dict(reference=ref, sha256=sha), "native admission")
        stamps = 0
        for f in needed:
            owner = f.startswith("owners-") and f != "owners-reference.json"
            if owner or f.startswith("block-") or f in {"native-admission.json", "run.json", "verdict.json"}:
                doc = m.read(folder / f)
                m.need(doc["reference_sha256"] == sha and doc["quickack_variant"] == "E"
                       and doc["map_sha256"] == m.MAP, "stamp does not match admission")
                if not owner:
                    m.need(doc["config_sha256"] == entry["config_sha256"] and doc["synthetic"] is True
                           and doc["qualification"] is doc["execution_authorized"] is False, "local config or scope")
                stamps += 1
        passed = m.read(folder / "verdict.json")["passed"]
        m.need(passed is (group == "matrix"), "wrong model verdict")
        manifest = m.sha(folder / "manifest.json")
        if group == "matrix":
            seq.advance(entry, REGISTRY, passed, manifest)
        else:
            failures.append(dict(case=name, manifest_sha256=manifest, passed=passed, issued=False))
        report.append(dict(case=name, position=pos, group=group, warmup=p["warmup"], measurement=p["measured"],
                           attempted=blocks, measured_phases=blocks - int(name in MISSING), passed=passed, stamps=stamps,
                           config_sha256=entry["config_sha256"], reference_sha256=sha, manifest_sha256=manifest,
                           min_free_bytes=min(free), evidence_required=m.boundaries(p, 0)["evidence"],
                           files=len(needed) + 1, bytes=sum(f.stat().st_size for f in folder.iterdir())))
    m.same(m.read(trial / "ledger.json"), seq.complete() | {"controls": failures}, "final ledger")
    m.need(m.sha(trial / "SHA256SUMS") == TRIAL, "trial pins")
    raw = (trial / "SHA256SUMS").read_text().splitlines()
    listed = {s[68:]: s[:64] for s in raw if s[64:68] == "  ./"}
    m.need(set(listed) == required and len(required) == len(raw) == 1154, "trial roster")
    for f, h in listed.items():
        m.need(m.sha(trial / f) == h, "trial entry changed")
    for f in ("matrix.py", "handoff.py"):
        m.need(m.sha(trial / "tools" / f) == m.sha(Path(__file__).with_name(f)), "controller input drift")
    for name in ("prepare", "exercise"):
        m.need((trial / (name + ".exit")).read_text().strip() == "0", "handoff process exit")
    inventory(trial, required | {"SHA256SUMS", "tools/matrix.py", "tools/handoff.py", "prepare.exit", "prepare.log",
                                 "exercise.exit", "exercise.log", "registry-before.json", "registry.sha256"})
    return dict(**m.SCOPE, result="LOCAL_HANDOFF_VERIFIED", registry_sha256=REGISTRY, trial_sha256=TRIAL,
                build=identity, overlay_sha256=OVERLAY, rows=report, native_stamps=sum(r["stamps"] for r in report))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("stage", type=Path)
    cli.add_argument("output", type=Path)
    args = cli.parse_args()
    evidence = replay(args.stage)
    m.save(args.output, evidence)
    print(evidence["result"], len(evidence["rows"]), "cases", evidence["native_stamps"], "stamps")
