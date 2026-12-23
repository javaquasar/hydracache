"""Compile the §184 clean C1 diagnostic bundle from S2 with the pinned optimizer."""
import argparse
import importlib.util
import json
import os
import re
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile

import c1_overlay

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
BRANCH = ROOT / "target/od7-pipeline-075/section-184/c1"
PREVIOUS_PIN = "7e43898e4dcccd412d4158e8bfc15ded436a81a05aad7e3c7ecf8c66121bced1"
previous_spec = importlib.util.spec_from_file_location("build182", HERE.parent / "local182/c1_build.py")
previous = importlib.util.module_from_spec(previous_spec)
previous_spec.loader.exec_module(previous)
sha, require, save = previous.sha, previous.require, previous.save
TEST_ENTRY = Path("crates/hydracache-server/tests/hc2_daemon_process.rs")
NATIVE = "c1_native.rs"
FEATURES = "od7-read-trace"
NAMES = {"harness": "hc2_daemon_process", "daemon": "hydracache-server"}


def assemble(tree, out):
    require(sha(Path(previous.__file__)) == PREVIOUS_PIN, "pinned §182 assembler")
    previous.assemble(tree, out)
    base = json.loads((out / "assembly.json").read_bytes())
    paths = c1_overlay.apply(tree, out / "composed184")
    require(set(paths) == {TEST_ENTRY} | {previous.SUPPORT / n for n in (
        "imap_od7_ax42.rs", "imap_od7_measurement.rs", "imap_od7_planned.rs",
        "c1_native.rs", "test_c1_first_id.rs")}, "native C1 overlay scope")
    save(out / "assembly184.json", dict(s2=base["source_sha256"], lockfile=base["lock_sha256"],
         files=base["source_files"], prior_assembly=sha(out / "assembly.json"),
         source_overlay={p.as_posix():sha(f) for p,f in paths.items()},
         installer=sha(Path(__file__)), previous_installer=PREVIOUS_PIN,
         overlay_recipe_sha256=sha(Path(c1_overlay.__file__)), position_authority=False))


def reuse_verified_tree(fresh, retained):
    # Reuse the same absolute source path so Cargo can retain release dependencies.
    temp = Path(tempfile.gettempdir()).resolve()
    require(retained.resolve() == retained and retained.name == "src"
            and retained.parent.parent == temp
            and re.fullmatch(r"od7-c1-184-[a-z0-9_]+", retained.parent.name) is not None
            and retained.parent.stat().st_uid == os.getuid()
            and retained.parent.stat().st_mode & 0o077 == 0, "C1 retained tree scope")
    index = {p.relative_to(fresh) for p in fresh.rglob("*") if p.is_file()}
    retained_index = {p.relative_to(retained) for p in retained.rglob("*") if p.is_file()}
    require(retained_index <= index and not any(p.is_symlink() for p in retained.rglob("*")),
            "C1 retained tree has unexpected members")
    for path in index:
        source, dest = fresh / path, retained / path
        if not dest.is_file() or sha(source) != sha(dest):
            shutil.copyfile(source, dest)
    require(all(sha(fresh / p) == sha(retained / p) for p in index), "retained tree revalidation")
    return retained


def run(out, jobs, prime, reuse=None):
    require(sys.platform == "linux" and os.geteuid() != 0, "non-root Linux")
    require(out.parent == BRANCH, "new C1 evidence directory")
    out.mkdir()
    require(shutil.disk_usage(out).free >= (3 << 30), "workspace reserve")
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("HC_", "HYDRACACHE_", "OD7_", "RUST", "CARGO_"))}
    with tempfile.TemporaryDirectory(prefix="od7-c1-184-") as work:
        temp = Path(work)
        tree = temp / "src"
        if prime:
            previous.assemble(tree, out)
        else:
            assemble(tree, out)
        if reuse is not None:
            tree = reuse_verified_tree(tree, reuse)
        target = Path(tempfile.gettempdir()).resolve() / f"od7-c1-184-cargo-{os.getuid()}"
        if not target.exists():
            target.mkdir(mode=0o700)
        st = target.lstat()
        require(stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and st.st_mode & 0o077 == 0,
                "C1 isolated Cargo target")
        env.update(PATH=f'{Path.home() / ".cargo/bin"}:{env["PATH"]}', RUSTUP_TOOLCHAIN="1.94.0",
                   CARGO_NET_OFFLINE="true", CARGO_INCREMENTAL="0", CARGO_BUILD_JOBS=str(jobs),
                   CARGO_TARGET_DIR=str(target))
        cmd = ["cargo", "test", "--release", "--locked", "--offline", "-p", "hydracache-server",
               "--features", FEATURES, "--test", "hc2_daemon_process", "--no-run",
               "--message-format=json-render-diagnostics"]
        save(out / "recipe.json", dict(command=cmd, toolchain=env["RUSTUP_TOOLCHAIN"],
             jobs=jobs, incremental=0, release=True, prewarm=prime, retained_source=reuse is not None))
        with (out / "toolchain.log").open("xb") as log:
            for tool in ("rustc", "cargo"):
                subprocess.run([tool, "--version"], cwd=tree, env=env, stdout=log, check=True)
        with (out / "build.jsonl").open("xb") as stdout, (out / "build.stderr").open("xb") as stderr:
            subprocess.run(cmd, cwd=tree, env=env, stdout=stdout, stderr=stderr, check=True)
        records = [json.loads(line) for line in (out / "build.jsonl").read_text().splitlines()]
        require(any(row.get("reason") == "build-finished" and row.get("success") is True
                    for row in records), "failed Cargo build")
        binaries = {}
        for role, name in NAMES.items():
            entry, = [r for r in records if r.get("executable") and r["target"]["name"] == name]
            profile = entry["profile"]
            require(profile["opt_level"] == "3" and profile["debug_assertions"] is False
                    and profile["test"] is (role == "harness")
                    and FEATURES in entry["features"], "expected optimized diagnostic profile")
            exe = Path(entry["executable"])
            require(exe.resolve().is_relative_to(target.resolve()) and not exe.is_symlink(),
                    "artifact outside C1 target")
            with exe.open("rb") as binary:
                require(binary.read(4) == b"\x7fELF", "not a Linux executable")
            dest = out / role
            shutil.copyfile(exe, dest)
            require(sha(exe) == sha(dest), "copy mismatch")
            binaries[role] = dict(sha256=sha(dest), bytes=dest.stat().st_size,
                                  cargo_target=name, profile=profile, features=entry["features"])
        save(out / "build.json", dict(assembly_sha256=sha(
             out / ("assembly.json" if prime else "assembly184.json")),
             cargo=cmd, binaries=binaries, issued_gets=0, execution_authorized=False,
             native_test="local_c1_184::native_receipts", prewarm=prime))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--out", type=Path, required=True)
    cli.add_argument("--jobs", type=int, default=4, choices=range(1, 5))
    cli.add_argument("--prime", action="store_true")
    cli.add_argument("--reuse-tree", type=Path)
    args = cli.parse_args()
    run(args.out.resolve(), args.jobs, args.prime, args.reuse_tree)

