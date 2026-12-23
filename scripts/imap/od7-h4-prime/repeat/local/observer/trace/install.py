#!/usr/bin/env python3
"""Install the §170 observer into one disposable, frozen buffer03 source copy."""
import argparse
import hashlib
import json
from pathlib import Path

import patches
import patches_fixture
import patches_server

RAFT = Path("crates/hydracache-cluster-raft/src")
SERVER = Path("crates/hydracache-server")
FIXTURE = SERVER / "tests/support"
PACKAGE = Path(__file__).resolve().parent
RECEIPT = Path("od7-local-progress-overlay.json")

INPUTS = {
    RAFT / "lib.rs": ("1c5c020ae036ef7232e076d82ca7c96986ea19f280c62a6411d7718d5c593c27", patches.raft),
    RAFT / "read_index.rs": ("fa5f0cceba53ae064f10d118481d1b5dbbc7afd4e4977d8c576455104fe87043", patches.read_index),
    SERVER / "src/grid_host.rs": ("a193da8bb3a7d2f0ad75ac56111fabbe461881f1fd133531d289e0765c677238", patches_server.grid),
    SERVER / "src/main.rs": ("73283cf53df999cd859746c222f55f4640aec2a873d65f046f524d6820c55bf7", patches_server.main),
    SERVER / "src/imap_owner_read.rs": ("c37200b053b0982f284563d74c2c4fb357990f8f69fcb2dcadf391c8c44bb10b", patches.owner),
    SERVER / "tests/hc2_daemon_process.rs": ("2e3b1d970cc2fb82b9d216e43b74ba2e81dac6f4e07e5c860f8092fbb1f4b9af", patches_server.child),
    FIXTURE / "imap_od7_ax42.rs": ("45f0a09c02d90492edda66ccde8006f25eeab552889382d2324cac4939416399", patches_fixture.fixture),
}

ADDED = {
    RAFT / "od7_local_progress.rs": "capture.rs",
    RAFT / "od7_progress_controller.rs": "controller.rs",
    RAFT / "od7_progress_poll.rs": "poll.rs",
    FIXTURE / "imap_od7_observer.rs": "fixture.rs",
}


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def require_path(root, relative, must_exist):
    path = root / relative
    if not path.resolve().is_relative_to(root) or any(
        item.is_symlink() for item in (path, *path.parents) if item != root and item.is_relative_to(root)
    ):
        raise ValueError(f"redirected source path: {relative.as_posix()}")
    if not path.parent.is_dir():
        raise ValueError(f"missing destination directory: {relative.parent.as_posix()}")
    if must_exist and not path.is_file():
        raise ValueError(f"missing frozen input: {relative.as_posix()}")
    if not must_exist and path.exists():
        raise ValueError(f"unexpected existing path: {relative.as_posix()}")
    return path


def prepare(root):
    root = root.resolve(strict=True)
    require_path(root, RECEIPT, False)
    old = {}
    files = {}
    for relative, (expected, patch) in INPUTS.items():
        raw = require_path(root, relative, True).read_bytes()
        if digest(raw) != expected:
            raise ValueError(f"frozen input SHA-256 mismatch: {relative.as_posix()}")
        old[relative] = raw
        files[relative] = patch(raw.decode("utf-8")).encode("utf-8")
    for relative, source in ADDED.items():
        require_path(root, relative, False)
        files[relative] = (PACKAGE / source).read_bytes()
    receipt = {
        "schema_version": 1,
        "scope": "local fixture observer overlay",
        "inputs": {name.as_posix(): digest(raw) for name, raw in old.items()},
        "outputs": {name.as_posix(): digest(raw) for name, raw in files.items()},
    }
    files[RECEIPT] = (json.dumps(receipt, sort_keys=True, indent=2) + "\n").encode("utf-8")
    return old, files


def install(root):
    old, files = prepare(root)
    affected = []
    try:
        # Keep original content until all paths, hashes and source anchors pass.
        for relative, data in files.items():
            dest = root / relative
            if relative in old:
                if dest.read_bytes() != old[relative]:
                    raise ValueError(f"source changed during installation: {relative.as_posix()}")
                affected.append(relative)
                dest.write_bytes(data)
            else:
                with dest.open("xb") as file:
                    affected.append(relative)
                    file.write(data)
    except Exception:
        for relative in reversed(affected):
            path = root / relative
            if relative in old:
                path.write_bytes(old[relative])
            else:
                path.unlink()
        raise
    return json.loads(files[RECEIPT])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--check", action="store_true", help="validate frozen inputs without changing them")
    args = parser.parse_args()
    if args.check:
        _, files = prepare(args.root)
        receipt = json.loads(files[RECEIPT])
    else:
        receipt = install(args.root)
    print(f"observer overlay: {len(receipt['inputs'])} pinned inputs, {len(receipt['outputs'])} output files")


if __name__ == "__main__":
    main()
