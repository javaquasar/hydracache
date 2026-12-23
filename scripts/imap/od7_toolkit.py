"""Verify and restore the OD-7 diagnostic source toolkit into a new directory."""
import argparse
import hashlib
import json
import ntpath
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import shutil
import tarfile
import tempfile


def digest(stream):
    return hashlib.file_digest(stream, "sha256").hexdigest()


def checked_path(name):
    path = PurePosixPath(name)
    reserved = getattr(ntpath, "isreserved", None)
    if reserved is None:
        reserved = lambda part: PureWindowsPath(part).is_reserved()
    if (not path.parts or path.as_posix() != name or path.is_absolute()
            or ".." in path.parts or "\\" in name or ":" in name
            or any(part.rstrip(" .") != part or reserved(part) for part in path.parts)):
        raise ValueError(f"unsafe toolkit path {name!r}")
    return path


def unpack(archive, destination=None, parent_digest=None):
    receipt = json.loads(archive.with_suffix("").with_suffix(".json").read_bytes())
    with archive.open("rb") as stream:
        outer = digest(stream)
    if outer != receipt["sha256"] or archive.stat().st_size != receipt["size"]:
        raise ValueError(f"archive checksum or size mismatch for {archive.name}")
    with tarfile.open(archive, "r:gz") as bundle:
        entries = {}
        portable_names = set()
        for item in bundle:
            path = checked_path(item.name)
            if not item.isfile() or path.as_posix().casefold() in portable_names:
                raise ValueError(f"unexpected or duplicate toolkit entry {item.name}")
            portable_names.add(path.as_posix().casefold())
            entries[item.name] = item
        manifest = bundle.extractfile(entries["SHA256.json"]).read()
        checks = json.loads(manifest)
        if (hashlib.sha256(manifest).hexdigest() != receipt["manifest"]
                or set(entries) != set(checks) | {"SHA256.json"}
                or len(checks) != receipt["files"]):
            raise ValueError("toolkit manifest mismatch")
        if "PARENT.json" in checks:
            parent = json.load(bundle.extractfile(entries["PARENT.json"]))
            if parent["sha256"] != parent_digest:
                raise ValueError("overlay requires a different base toolkit")
        elif parent_digest is not None:
            raise ValueError("second archive is not a toolkit overlay")
        # Iterate in archive order to avoid repeated backward seeks in gzip.
        for name, item in entries.items():
            if name == "SHA256.json":
                continue
            source = bundle.extractfile(item)
            if destination is None:
                actual = digest(source)
            else:
                dest = destination / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                with dest.open("wb") as target:
                    shutil.copyfileobj(source, target)
                dest.chmod(item.mode & 0o755)
                with dest.open("rb") as restored:
                    actual = digest(restored)
            if actual != checks[name]:
                raise ValueError(f"toolkit file checksum mismatch for {name}")
    return outer


def restore(archives, destination):
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(destination)
    with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
        tree = Path(temp) / "tree"
        tree.mkdir()
        parent = None
        for archive in archives:
            parent = unpack(archive, tree, parent)
        if destination.exists() or destination.is_symlink():
            raise FileExistsError(destination)
        os.rename(tree, destination)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("base", type=Path)
    cli.add_argument("--overlay", type=Path)
    cli.add_argument("--out", type=Path, help="restore into a new directory")
    args = cli.parse_args()
    archives = [args.base] + ([args.overlay] if args.overlay else [])
    if args.out:
        restore(archives, args.out)
    else:
        parent = None
        for archive in archives:
            parent = unpack(archive, parent_digest=parent)
    print("Verified " + ", ".join(archive.name for archive in archives))
