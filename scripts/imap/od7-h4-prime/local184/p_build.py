"""Build the sealed P fixture and run exact local tests under Cargo's release profile."""
from argparse import ArgumentParser
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "local182"))
import p_native as prior
import p_install as p

BASE = p.ROOT / "target/od7-pipeline-075/section-184/p"
RELEASE = ("cargo", "test", "--release", "--locked", "--offline")
SERVER = ("-p", "hydracache-server", "--features", "od7-read-trace",
          "--test", "hc2_daemon_process")
RAFT = ("-p", "hydracache-cluster-raft", "--features", "od7-read-trace", "--lib")
BUILD_ARGS = ("--no-run", "--message-format=json-render-diagnostics")
OLD_TESTS = {
    "hc2-daemon-process": ["local182_p_admission", "local182_p_stop_before_issue", "local182_p_server_join"],
    "raft-tests": [
        "stops_admission_and_drains_only_after_all_writers_finish",
        "off_preserves_bytes_and_reopening_reuses_capacity",
        "unfinished_producer_rejects_close_and_cannot_append_late",
        "mismatched_epoch_overflow_and_unknown_shape_invalidate_the_window",
        "partial_write_and_flush_faults_cannot_release_a_positive_receipt",
    ],
}
TARGETS = (
    {"hc2_daemon_process": ("hc2-daemon-process", True),
     "hydracache-server": ("hydracache-server", False)},
    {"hydracache_cluster_raft": ("raft-tests", True)},
)
require = prior.require
save = prior.save


def recipe_env(target):
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("HC_", "HYDRACACHE_", "OD7_", "CARGO_", "RUST"))}
    env.update(PATH=f'{Path.home() / ".cargo/bin"}:{env["PATH"]}',
               CARGO_NET_OFFLINE="true", CARGO_INCREMENTAL="0", CARGO_BUILD_JOBS="4",
               CARGO_TARGET_DIR=str(target), RUSTUP_TOOLCHAIN="1.94.0")
    return env


def sync_source(staged, tree):
    """Keep the same source path and mtimes for unchanged workspace files."""
    if not tree.exists():
        tree.mkdir(mode=0o700)
    require(not tree.is_symlink() and tree.stat().st_uid==os.geteuid(),"unowned source workspace")
    candidates = {path.relative_to(staged):path for path in staged.rglob("*") if path.is_file()}
    for path in tree.rglob("*"):
        require(not path.is_symlink() and
                (path.is_dir() or path.relative_to(tree) in candidates),"unexpected retained source file")
    touched = []
    for key,source in candidates.items():
        path = tree/key
        path.parent.mkdir(parents=True,exist_ok=True)
        if not path.is_file() or p.sha(path)!=p.sha(source):
            shutil.copyfile(source,path)
            path.chmod(source.stat().st_mode & 0o777)
            touched.append(key.as_posix())
    return sorted(touched)


def build(tree, output, target, tests):
    env = recipe_env(target)
    recipes = [[*RELEASE, *package, *BUILD_ARGS] for package in (SERVER, RAFT)]
    save(output / "commands.json", recipes)
    with (output / "rust-version.log").open("xb") as rust:
        subprocess.run(["rustc", "-Vv"], cwd=tree, env=env, stdout=rust, check=True)
    require("release: 1.94.0\n" in (output / "rust-version.log").read_text(), "Rust version")
    found = {}
    profiles = {}
    for index, (recipe, wanted) in enumerate(zip(recipes, TARGETS, strict=True)):
        filename = output / f"build-{index}.jsonl"
        with filename.open("xb") as stdout, (output / f"build-{index}.err").open("xb") as stderr:
            subprocess.run(recipe, cwd=tree, env=env, stdout=stdout, stderr=stderr, check=True)
        for line in filename.read_text(encoding="utf-8").splitlines():
            item = json.loads(line)
            if not item.get("executable") or item["target"]["name"] not in wanted:
                continue
            exe = Path(item["executable"]).resolve(strict=True)
            require(exe.is_relative_to(target / "release"), "unexpected executable path")
            name, test = wanted[item["target"]["name"]]
            profile = item["profile"]
            require(profile["opt_level"] == "3" and profile["debug_assertions"] is False
                    and profile["test"] is test, f"invalid optimized Cargo profile for {name}")
            require(name not in found or found[name] == exe, f"duplicate executable {name}")
            found[name] = exe
            profiles[name] = profile
    require(set(found) == {"hc2-daemon-process", "raft-tests", "hydracache-server"},
            f"missing executables {set(found)}")
    hashes = {}
    for name, exe in found.items():
        dest = output / name
        shutil.copyfile(exe, dest)
        dest.chmod(0o700)
        with dest.open("rb") as stream:
            require(stream.read(4) == b"\x7fELF", "not a Linux ELF")
        require(p.sha(dest) == p.sha(exe), "executable differs after copy")
        hashes[name] = p.sha(dest)
    outcomes = {}
    for name, suffixes in tests.items():
        exe = found[name]
        catalog = subprocess.check_output([exe, "--list"], cwd=tree, env=env)
        (output / f"{name}-catalog.log").write_bytes(catalog)
        lines = [text.removesuffix(": test") for text in catalog.decode().splitlines() if text.endswith(": test")]
        for suffix in suffixes:
            selected, = (item for item in lines if item.endswith(suffix))
            test_env = env | {"OD7_LOCAL184_TEST_OUTPUT": str(output)}
            result = subprocess.run([exe, "--exact", selected, "--test-threads=1", "--nocapture"],
                                    cwd=tree, env=test_env, capture_output=True)
            (output / f"{suffix}.log").write_bytes(result.stdout + result.stderr)
            outcomes[selected] = result.returncode
    save(output / "build-receipt.json", {
        "files": hashes, "profiles": profiles, "assembly_sha256": p.sha(output / "assembly.json"),
        "commands_sha256": p.sha(output / "commands.json"), "source_sha256": p.SOURCE_SHA,
        "tests": outcomes, "issued_gets": 0, "execution_authorized": False,
    })
    require(all(v == 0 for v in outcomes.values()), outcomes)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--target", type=Path, required=True)
    parser.add_argument("--prior-only", action="store_true")
    args = parser.parse_args()
    require(sys.platform == "linux" and os.geteuid() != 0, "offline build requires unprivileged Linux")
    output = args.out.resolve()
    target = args.target.resolve()
    require(output.parent == BASE and target.parent == Path("/tmp") and
            target.name.startswith("od7-local184-p-target-"), "invalid build paths")
    if target.exists():
        info = target.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid(), "invalid target")
    else:
        target.mkdir(mode=0o700)
    output.mkdir()
    initial = {"evidence":shutil.disk_usage(output).free, "target":shutil.disk_usage(target).free}
    require(min(initial.values())>=64*(1<<20),"protected space before build")
    save(output/"storage-before.json",initial)
    with tempfile.TemporaryDirectory(prefix="od7-184-p-source-") as raw:
        staged = Path(raw) / "src"
        prior.compose(staged, output)
        tests = OLD_TESTS
        if not args.prior_only:
            from p_stage import extend
            tests = extend(staged, output, OLD_TESTS)
        tree = target / ".p184-source"
        save(output/"source-sync.json",{"changed":sync_source(staged,tree)})
        try:
            build(tree, output, target, tests)
        finally:
            save(output/"storage-after.json",{
                "evidence": shutil.disk_usage(output).free,"target":shutil.disk_usage(target).free})


if __name__ == "__main__":
    main()
