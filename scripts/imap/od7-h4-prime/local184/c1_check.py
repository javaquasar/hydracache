"""Run a fixed allowlist of offline C1 checks from the optimized hashed test bundle."""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import c1_build as b
from c1_receipt import load, local, partial, require

TESTS = {
    "native_receipts": "local_c1_184::native_receipts",
    "first_id_stop": "imap_od7::measurement::local_c1_first_id::native_stop_prevents_first_id",
    "plan": "imap_od7::h4_ax42::local_c1_182::local182_plan",
    "legacy128": "imap_od7::h4_ax42::local_c1_182::local182_legacy128",
    "refusals": "imap_od7::h4_ax42::local_c1_182::local182_refusals",
    "bundle": "imap_od7::h4_ax42::local_c1_182::local182_bundle",
}


def run(folder, dest):
    require(folder.parent == b.BRANCH and dest.parent == b.BRANCH, "local C1 evidence scope")
    dest.mkdir()
    build = load(folder / "build.json")
    require(build["prewarm"] is False and "--release" in build["cargo"]
            and {"--locked", "--offline", "--no-run"}.issubset(build["cargo"]), "build recipe")
    assembly = load(folder / "assembly184.json")
    require(assembly["position_authority"] is False and build["execution_authorized"] is False
            and b.sha(folder / "assembly184.json") == build["assembly_sha256"]
            and b.sha(b.HERE / "c1_build.py") == assembly["installer"]
            and b.sha(b.HERE / "c1_overlay.py") == assembly["overlay_recipe_sha256"], "source binding")
    for path, digest in assembly["source_overlay"].items():
        name = Path(path).name
        require(b.sha(folder / "composed184" / name) == digest, "overlay content")
        if name in {"c1_native.rs", "test_c1_first_id.rs"}:
            require(b.sha(b.HERE / name) == digest, "current Rust helper binding")
    require(set(build["binaries"]) == set(b.NAMES), "C1 executable set")
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("HC_", "HYDRACACHE_", "OD7_", "RUST", "CARGO_"))}
    export = dest / "export"
    export.mkdir()
    env["OD7_C1_NATIVE_EXPORT_184"] = str(export.resolve())
    env["OD7_C1_PLAN_EXPORT_182"] = env["OD7_C1_NATIVE_EXPORT_184"]
    outcomes = {}
    with tempfile.TemporaryDirectory(prefix="od7-c1-184-tests-") as work:
        scratch = Path(work)
        for role, proof in build["binaries"].items():
            exe = folder / role
            require(exe.is_file() and not exe.is_symlink() and b.sha(exe) == proof["sha256"]
                    and exe.stat().st_size == proof["bytes"], "C1 artifact identity")
            require(proof["profile"]["test"] is (role == "harness")
                    and proof["profile"]["opt_level"] == "3"
                    and proof["profile"]["debug_assertions"] is False
                    and b.FEATURES in proof["features"], "C1 release profile")
            copied = scratch / role
            shutil.copyfile(exe, copied)
            require(b.sha(copied) == proof["sha256"], "C1 copied test artifact")
            copied.chmod(0o500 if role == "harness" else 0o400)
        for label, case in TESTS.items():
            command = [scratch / "harness", "--exact", case, "--include-ignored", "--test-threads=1"]
            receipt = subprocess.run(command, cwd=scratch, env=env, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, check=False, timeout=180)
            (dest / f"{label}.log").write_bytes(receipt.stdout)
            outcomes[label] = bool(
                receipt.returncode == 0 and b"running 1 test" in receipt.stdout
                and b"1 passed; 0 failed" in receipt.stdout
            )
    b.save(dest / "outcomes.json", dict(tests=outcomes, build_sha256=b.sha(folder / "build.json"),
           exports={p.name:b.sha(p) for p in sorted(export.iterdir()) if p.is_file()},
           network_gets=0, execution_authorized=False))
    require(all(outcomes.values()), "native C1 tests")
    b.save(dest / "local-readback.json", local(load(export / "natively-local.json")))
    b.save(dest / "partial-readback.json", partial(load(export / "c1-partial-271.json")))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--build", required=True, type=Path)
    cli.add_argument("--out", required=True, type=Path)
    args = cli.parse_args()
    require(sys.platform == "linux" and os.geteuid() != 0, "non-root Linux")
    run(args.build.resolve(), args.out.resolve())

