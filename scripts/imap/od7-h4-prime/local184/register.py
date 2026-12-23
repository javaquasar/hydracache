"""Verify optimized offline builds and reproduce the locked S2 matrix. No issue path."""
import argparse
import csv
import json
import sys
import tarfile
import tomllib
from hashlib import sha256
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "local183"))
import binding as prior
from binding import ROOT, BASE, DOC, digest, read, encode, emit, equal, need

DATA = BASE / "section-184"
SEALED = BASE / "section-175c/source-s2-175c/source.tar.gz"
PREVIOUS = DOC.with_name("od7-local-183")
PIN = "7a257e0b21c7bd3595a4e16a9e525575b5f5d6f9c7e3fca9ab3e2c0a808957ff"
BINS = {"P": ("hc2-daemon-process", "hydracache-server"), "C1": ("harness", "daemon")}
TARGETS = ("hc2_daemon_process", "hydracache-server")


def seal():
    latest = read(PREVIOUS / "verification.json", PIN)
    original = read(DOC / "verification.json", prior.PREVIOUS_SHA)
    for name in ("source_sha256", "fixed_map_sha256", "protected_contracts"):
        equal(latest[name], original[name], name)
    for name, pin in latest["artifacts"].items():
        need(digest(ROOT / name) == pin, "previous evidence " + name)
    need(digest(SEALED) == latest["source_sha256"], "S2 source")
    for name, pin in latest["protected_contracts"].items():
        need(digest(ROOT / name) == pin, "protected contract " + name)
    with tarfile.open(SEALED) as source:
        files = {m.name: sha256(source.extractfile(m).read()).hexdigest()
                 for m in source if m.isfile()}
    need(len(files) == 1040 and files["Cargo.lock"] == digest(ROOT / "Cargo.lock"), "S2 file set")
    return original, files


def check_cargo(log, recipe, targets):
    need(recipe[:2] == ["cargo", "test"] and
         {"--locked", "--offline", "--release", "--no-run"}.issubset(recipe), "release recipe")
    locked = tomllib.loads((ROOT / "Cargo.lock").read_text("utf8"))["package"]
    crates = {p["name"] + "@" + p["version"] for p in locked if p.get("checksum")}
    seen, deps = {}, set()
    for line in log.read_text("utf8").splitlines():
        row = json.loads(line, object_pairs_hook=prior.unique)
        if row.get("reason") != "compiler-artifact":
            continue
        package = row["package_id"]
        if package.startswith("registry+"):
            item = package.rsplit("#", 1)[-1]
            need(item in crates, "unlocked dependency " + item)
            deps.add(item)
        else:
            need(package.startswith("path+file:"), "unexpected dependency")
        if not row.get("executable"):
            continue
        name = row["target"]["name"]
        need(name in targets and name not in seen and "/release/" in row["executable"], "target")
        p = row["profile"]
        features = (["default", "durable-log", "od7-read-trace"] if name == "hydracache_cluster_raft"
                    else ["od7-read-trace"])
        equal([p["test"], p["opt_level"], p["debug_assertions"], row["features"]],
              [name != "hydracache-server", "3", False, features], "release profile")
        seen[name] = p
    need(row == {"reason": "build-finished", "success": True}, "unfinished build")
    need(set(seen) == set(targets) and deps, "incomplete build")
    return seen, sorted(deps)


def validate_elf(path, expected):
    need(digest(path) == expected, "executable hash " + path.name)
    with path.open("rb") as stream:
        header = stream.read(20)
    need(header[:6] == b"\x7fELF\x02\x01" and header[18:20] == b"\x3e\x00", "x86_64 ELF")


def build_ref(kind, folder, original, files):
    p = kind == "P"
    need(folder.parent == DATA / kind.lower() and not folder.is_symlink(), "build root")
    asm = read(folder / "assembly.json")
    proof_file = folder / ("build-receipt.json" if p else "build.json")
    proof = read(proof_file)
    equal([proof["issued_gets"], proof["execution_authorized"], asm["source_sha256"],
           asm["lock_sha256"], asm.get("file_count", asm.get("source_files"))],
          [0, False, original["source_sha256"], files["Cargo.lock"], 1040], "offline source")
    tool = folder / ("rust-version.log" if p else "toolchain.log")
    need(tool.read_text("utf8").startswith("rustc 1.94.0 ("), "compiler")
    pinned = read(DOC / "tables" / (kind.lower() + "-registration.json"),
                  original[kind.lower()]["registration_sha256"])
    need(pinned["execution_authorized"] is False, "parent scope")
    if p:
        need("input_scripts_184" in asm, "P prewarm or incomplete export")
        for name, pin in asm["input_scripts_184"].items():
            need(digest(HERE / name) == pin, "P export source " + name)
        recipes = read(folder / "commands.json", proof["commands_sha256"])
        recipe = recipes[0]
        binaries = {n: proof["files"][n] for n in BINS[kind]}
        need(proof["tests"] and all(type(v) is int and v == 0 for v in proof["tests"].values()),
             "P test outcomes")
        for test in proof["tests"]:
            result = (folder / (test.split("::")[-1] + ".log")).read_text("utf8")
            need(test in result and "1 passed; 0 failed" in result, "test " + test)
        extra, _ = check_cargo(folder / "build-1.jsonl", recipes[1], ("hydracache_cluster_raft",))
        equal(extra["hydracache_cluster_raft"], proof["profiles"]["raft-tests"], "raft profile")
        validate_elf(folder / "raft-tests", proof["files"]["raft-tests"])
        for name, edit in asm["changes"].items():
            if "before" in edit:
                need(edit["before"] == files[name], "original " + name)
            need(digest(folder / "assembled" / name) == edit["after"], "assembled " + name)
        native = folder / "assembly.json"
    else:
        recipe = proof["cargo"]
        need(proof["prewarm"] is False, "C1 warm build")
        binaries = {n: proof["binaries"][n]["sha256"] for n in BINS[kind]}
        native = folder / "assembly184.json"
        overlay = read(native)
        equal([overlay["s2"], overlay["lockfile"], overlay["installer"], overlay["overlay_recipe_sha256"]],
              [original["source_sha256"], files["Cargo.lock"], digest(HERE / "c1_build.py"),
               digest(HERE / "c1_overlay.py")], "native C1 installer")
        need(overlay["prior_assembly"] == digest(folder / "assembly.json"), "C1 source parent")
        for names, root in ((asm["changed"], "composed"), (overlay["source_overlay"], "composed184")):
            for name, pin in names.items():
                need(digest(folder / root / Path(name).name) == pin, "assembled " + name)
    need(digest(native) == proof["assembly_sha256"], "assembly digest")
    log = folder / ("build-0.jsonl" if p else "build.jsonl")
    profiles, packages = check_cargo(log, recipe, TARGETS)
    for name, target in zip(BINS[kind], TARGETS, strict=True):
        validate_elf(folder / name, binaries[name])
        expected = proof["profiles"][name] if p else proof["binaries"][name]["profile"]
        equal(profiles[target], expected, "recorded profile")
    need(len(set(binaries.values())) == 2, "executable identities")
    return dict(kind=kind, source_sha256=original["source_sha256"], lock_sha256=files["Cargo.lock"],
                map_sha256=original["fixed_map_sha256"], owners_sha256=prior.OWNER_SHA,
                build_sha256=digest(proof_file), assembly_sha256=digest(native),
                profile="release-opt3", toolchain_sha256=digest(tool), cargo_sha256=digest(log),
                registration_sha256=original[kind.lower()]["registration_sha256"],
                binaries=binaries, positions=pinned["positions"][:15 if p else 14]), packages


def check_receipts(kind, directory, ref, receipts):
    files = {path.name: path for path in receipts}
    need(len(files) == len(receipts), "duplicate receipt name")
    if kind == "C1":
        from c1_receipt import local, partial
        outcomes = read(files["outcomes.json"])
        names = {"native_receipts", "first_id_stop", "plan", "legacy128", "refusals", "bundle"}
        equal(outcomes["tests"], dict.fromkeys(names, True), "native C1 tests")
        equal([outcomes["network_gets"], outcomes["execution_authorized"], outcomes["build_sha256"]],
              [0, False, ref["build_sha256"]], "C1 test build")
        folder = files["outcomes.json"].parent
        for label in names:
            need("1 passed; 0 failed" in (folder / (label + ".log")).read_text("utf8"), "C1 " + label)
        for name, value in outcomes["exports"].items():
            need(digest(folder / "export" / name) == value, "native C1 export")
        plan = read(DOC / "tables/c1-registration.json", ref["registration_sha256"])
        need(outcomes["exports"]["plans.json"] == plan["plans_sha256"], "C1 208 phase plans")
        equal(local(read(folder / "export/natively-local.json")), read(files["local-readback.json"]),
              "C1 native readback")
        equal(partial(read(folder / "export/c1-partial-271.json")), read(files["partial-readback.json"]),
              "C1 retained warmup")
        ref["plan_sha256"] = plan["plans_sha256"]
        ref["expected_value_sha256"] = plan["value_sha256"]
    else:
        tests = read(directory / "build-receipt.json")["tests"]
        need(len(tests) == 13 and sum("local184_p_" in n for n in tests) == 5, "P test list")
        verify = files["verification.json"]
        summary = read(verify)
        equal([summary["registration_sha256"], summary["issued_gets"], summary["stand_receipts"],
               summary["p_admitted"], summary["no_retry"], summary["local_export"]["passed"]],
              [ref["build_sha256"], 0, 0, False, True, True], "P export audit")
        need(summary["rejected"], "no refusal controls")
        root = verify.parent / "accepted"
        index = read(root / "manifest.json", summary["local_export_manifest"])
        actual = {f.relative_to(root).as_posix(): {"bytes": f.stat().st_size, "sha256": digest(f)}
                  for f in root.rglob("*") if f.is_file() and f != root / "manifest.json"}
        equal(actual, index["files"], "P exported file set")
        equal(read(root / "receipt.json"), summary["local_export"], "P local receipt")
        need(digest(root / "evidence/run.json") == digest(directory / "native-local-ok/evidence/run.json"),
             "P original run")
        writer = files["file-gate"].parent
        signals = read(writer / "verification.json", summary["writer_sha256"])
        need(signals["file_gate"] == digest(files["file-gate"]), "file gate binary")
        for role, proof in signals["captures"].items():
            need(proof["sha256"] == digest(writer / role / "od7-read-trace.tsv"), "writer TSV")
            acks = [list(map(int, f.read_text("utf8").strip().split("\t")))
                    for f in sorted((writer / role).glob("ack-?.txt"))]
            equal(acks, proof["gates"], "intermediate gate")
        ref["writer_sha256"] = summary["writer_sha256"]


def package(kind, directory, receipts, original, files):
    ref, deps = build_ref(kind, directory, original, files)
    need(receipts, "missing native test records")
    pins = {}
    for path in receipts:
        need(path.is_relative_to(DATA / kind.lower()) and ".." not in path.parts, "evidence root")
        pins[path.relative_to(DATA).as_posix()] = digest(path)
    check_receipts(kind, directory, ref, receipts)
    ref["native_records"] = pins
    ref["build_directory"] = directory.relative_to(DATA).as_posix()
    ref["registered_deps_sha256"] = sha256(encode(deps)).hexdigest()
    ref["controller_sha256"] = digest(Path(__file__))
    ref["probe_sha256"] = digest(HERE / "preissue.py")
    specs = []
    for i, row in enumerate(ref["positions"]):
        spec = prior.launch(ref, i)
        spec.pop("test_data")
        spec["scope"] = "expected_only"
        spec["first_partition"] = prior.owners()["partitions"][0]
        spec["storage"] = ["evidence", "temporary", "persistent"]
        spec["expected_connections"] = list(zip(range(3), spec["generations"]))
        spec["registered_parent"] = row
        specs.append(spec)
    return specs, deps


def matrix(config):
    original, files = seal()
    equal(sorted(config), ["C1", "P"], "branches")
    out = {}
    for kind in BINS:
        args = config[kind]
        folder = DATA / args["build"]
        evidence = [DATA / name for name in args["receipts"]]
        specs, deps = package(kind, folder, evidence, original, files)
        equal(len(specs), 15 if kind == "P" else 14, "matrix size")
        equal(sum(x["warmup"] == 271 for x in specs), 5 if kind == "P" else 2, "short roster")
        out[kind] = dict(packages=deps, positions=specs)
    need(len({s["position"] for v in out.values() for s in v["positions"]}) == 29, "duplicate position")
    return dict(schema=1, parents=[prior.PREVIOUS_SHA, PIN], branches=out, issued_gets=0,
                authority=False, qualification=False)


def summary(registration):
    for kind, branch in registration["branches"].items():
        for spec in branch["positions"]:
            b = spec["binding"]
            yield dict(kind=kind, position=spec["position"], order=spec["order"], policy=spec["policy"],
                       stage=spec["stage"], generator=spec["generator"], value_bytes=spec["value_bytes"],
                       warmup=spec["warmup"], measurement=spec["measured"], sensors=spec["sensors"],
                       specification=sha256(encode(spec)).hexdigest(), build=b["build_sha256"],
                       harness=b["binaries"][BINS[kind][0]], daemon=b["binaries"][BINS[kind][1]],
                       authority=False)


def write_matrix(config, folder):
    registration = matrix(read(config))
    folder.mkdir()
    emit(folder / "registration.json", registration)
    rows = list(summary(registration))
    with (folder / "positions.csv").open("x", encoding="utf8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    print("verified positions", len(rows), digest(folder / "registration.json"))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("config", type=Path)
    cli.add_argument("output", type=Path)
    args = cli.parse_args()
    write_matrix(args.config, args.output)
