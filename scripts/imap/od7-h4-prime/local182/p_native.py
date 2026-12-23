"""Build the prepared P fixture and run only exact offline tests."""
from argparse import ArgumentParser
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile

import p_install as p
from p_overlay import prepared_trace, raft_step
from p_hc2 import hc2, owner
from p_fixture import daemon, fixture, fixture_support

BASE = p.ROOT / "target/od7-pipeline-075/section-182/p"

def require(ok, message):
    if not ok:
        raise ValueError(message)

def save(path, data):
    with path.open("x", encoding="utf-8", newline="\n") as out:
        json.dump(data, out, sort_keys=True, indent=2)
        out.write("\n")

def fixed_owners(source):
    old = 'binary(Path::new(env!("CARGO_BIN_EXE_hydracache-server")))'
    return p.old.once(source, old,
        'binary(&std::env::current_exe().map_err(|e| e.to_string())?.with_file_name("hydracache-server"))')

def compose(tree, output):
    old = p.old
    extractor = p.library(p.HERE.parent / "clean/order176b/install.py")
    require(p.sha(p.SOURCE) == p.SOURCE_SHA, "sealed S2 archive")
    with tarfile.open(p.SOURCE) as src:
        files = extractor.file_index(src)
        for name, info in files.items():
            dest = tree / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            with src.extractfile(info) as inp, dest.open("xb") as out:
                shutil.copyfileobj(inp, out)
            dest.chmod(info.mode & 0o777)
    pins = old.PINS | {old.TESTS + "imap_od7_ax42.rs": p.S2_MAIN}
    originals = output / "originals"
    assembled = output / "assembled"
    transforms = {
        old.RAFT + "lib.rs": raft_step,
        old.RAFT + "od7_read_trace.rs": prepared_trace,
        old.RAFT + "read_index.rs": old.raft_reader,
        old.SERVER + "hc2.rs": hc2,
        old.SERVER + "imap_owner_read.rs": owner,
        old.TESTS + "imap_od7_ax42.rs": fixture,
        old.TESTS + "imap_od7_ax42_support.rs": fixture_support,
        old.TESTS + "imap_od7_fixed_owners.rs": fixed_owners,
        "crates/hydracache-server/tests/hc2_daemon_process.rs": daemon,
    }
    diffs = {}
    for key, transform in transforms.items():
        dest = tree / key
        before = p.sha(dest)
        keep = originals / key
        keep.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(dest, keep)
        if key in pins:
            require(before == pins[key], f"original differs for {key}")
        body = transform(dest.read_text(encoding="utf-8"))
        dest.write_bytes(body.encode("utf-8"))
        diffs[key] = {"before":before, "after":p.sha(dest)}
    p.compose_window(tree / old.RAFT)
    shutil.copyfile(p.HERE / "test_p_admission.rs", tree / old.TESTS / "test_p_admission.rs")
    additions = [old.RAFT + name for name in ("typed_buffer.rs", "p_window.rs", "test_p_window.rs")]
    for key in additions + [old.TESTS + "test_p_admission.rs"]:
        require(key not in files, "prepared overlay would replace a sealed file")
        diffs[key] = {"after":p.sha(tree / key)}
    for key in diffs:
        keep = assembled / key
        keep.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(tree / key, keep)
    save(output / "assembly.json", {
        "source_sha256":p.SOURCE_SHA,"file_count":len(files),"lock_sha256":p.sha(tree / "Cargo.lock"),
        "changes":diffs,"input_scripts":{name:p.sha(p.HERE / name) for name in (
            "p_native.py","p_install.py","p_overlay.py","p_driver.rs","p_gate.rs","p_hc2.py","p_fixture.py","p_correlate.rs")},
        "issued_gets":0,
    })

def build(tree, output, target):
    require(sys.platform == "linux" and os.geteuid() != 0, "offline build requires unprivileged Linux")
    env = {k:v for k,v in os.environ.items() if not k.startswith(("HC_", "HYDRACACHE_", "OD7_"))}
    env.update(PATH=f'{Path.home() / ".cargo/bin"}:{env["PATH"]}', CARGO_NET_OFFLINE="true",
               CARGO_INCREMENTAL="0", CARGO_PROFILE_TEST_DEBUG="0", CARGO_PROFILE_DEV_DEBUG="0",
               CARGO_BUILD_JOBS="4", CARGO_TARGET_DIR=str(target), RUSTUP_TOOLCHAIN="1.94.0")
    recipes = [
        ["cargo", "test", "--locked", "--offline", "-p", "hydracache-server",
         "--features", "od7-read-trace", "--test", "hc2_daemon_process", "--no-run",
         "--message-format=json-render-diagnostics"],
        ["cargo", "test", "--locked", "--offline", "-p", "hydracache-cluster-raft",
         "--features", "od7-read-trace", "--lib", "--no-run", "--message-format=json-render-diagnostics"],
    ]
    save(output / "commands.json", recipes)
    with (output / "rust-version.log").open("xb") as rust:
        subprocess.run(["rustc", "-Vv"], cwd=tree, env=env, stdout=rust, check=True)
    names = [{"hc2_daemon_process":"hc2-daemon-process", "hydracache-server":"hydracache-server"},
             {"hydracache_cluster_raft":"raft-tests"}]
    found = {}
    for index, (recipe, wanted) in enumerate(zip(recipes, names, strict=True)):
        log = output / f"build-{index}.jsonl"
        with log.open("xb") as stdout, (output / f"build-{index}.err").open("xb") as stderr:
            subprocess.run(recipe, cwd=tree, env=env, stdout=stdout, stderr=stderr, check=True)
        for line in log.read_text(encoding="utf-8").splitlines():
            item = json.loads(line)
            if item.get("executable") and item["target"]["name"] in wanted:
                exe = Path(item["executable"]).resolve()
                require(exe.is_relative_to(target), "unexpected executable path")
                name = wanted[item["target"]["name"]]
                if name in found:
                    require(found[name] == exe, "duplicate executable")
                found[name] = exe
    require(set(found)=={"hc2-daemon-process","raft-tests","hydracache-server"}, f"missing executables {set(found)}")
    tests = {
        "hc2-daemon-process": ["local182_p_admission", "local182_p_stop_before_issue", "local182_p_server_join"],
        "raft-tests": [
            "stops_admission_and_drains_only_after_all_writers_finish",
            "off_preserves_bytes_and_reopening_reuses_capacity",
            "unfinished_producer_rejects_close_and_cannot_append_late",
            "mismatched_epoch_overflow_and_unknown_shape_invalidate_the_window",
            "partial_write_and_flush_faults_cannot_release_a_positive_receipt",
        ],
    }
    outcome = {}
    for name, suffixes in tests.items():
        exe = found[name]
        catalog = subprocess.check_output([exe, "--list"], cwd=tree, env=env)
        (output / f"{name}-catalog.log").write_bytes(catalog)
        lines = [text.removesuffix(": test") for text in catalog.decode().splitlines() if text.endswith(": test")]
        for suffix in suffixes:
            selected, = (item for item in lines if item.endswith(suffix))
            result = subprocess.run([exe, "--exact", selected, "--test-threads=1", "--nocapture"],
                                    cwd=tree, env=env, capture_output=True)
            (output / f"{suffix}.log").write_bytes(result.stdout + result.stderr)
            outcome[selected] = result.returncode
    hashes = {}
    for name, exe in found.items():
        dest = output / name
        shutil.copyfile(exe,dest)
        dest.chmod(0o700)
        hashes[name] = p.sha(dest)
        require(hashes[name] == p.sha(exe), "executable differs after copy")
    save(output / "build-receipt.json", {
        "files":hashes,"assembly_sha256":p.sha(output / "assembly.json"),
        "commands_sha256":p.sha(output / "commands.json"),"tests":outcome,"issued_gets":0,
        "execution_authorized":False,
    })
    require(all(v==0 for v in outcome.values()), outcome)

def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--compose-only", action="store_true")
    args = parser.parse_args()
    output = args.out.resolve()
    require(output.is_relative_to(BASE), "output outside section 182 P")
    output.mkdir()
    with tempfile.TemporaryDirectory(prefix="od7-182-prepared-") as path:
        root = Path(path).resolve()
        src = root / "src"
        compose(src, output)
        if not args.compose_only:
            build(src, output, root / "target")

if __name__ == "__main__":
    main()
