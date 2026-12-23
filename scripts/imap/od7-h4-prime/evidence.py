"""Preserve original H4′ exports once, validate their manifests and expand without executing any content."""

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import tarfile
import zipfile


CHUNK = 1024**2
INDEX = "SHA256SUMS"
TRANSFER = "verified-transfer.json"
RAW = "evidence.tar.gz"
RECEIPT = "export-receipt.json"


def need(ok, detail):
    if not ok:
        raise ValueError(detail)


def digest(stream, out=None):
    value = hashlib.sha256()
    for block in iter(lambda: stream.read(CHUNK), b""):
        value.update(block)
        if out is not None:
            out.write(block)
    return value.hexdigest()


def file_sha(path):
    with path.open("rb") as stream:
        return digest(stream)


def names_ok(names):
    folded = set()
    for name in names:
        parts = PurePosixPath(name).parts
        need(parts and "/".join(parts) == name and not name.startswith("/") and "\\" not in name
             and ":" not in name and not any(ord(ch) < 32 for ch in name) and
             all(p not in ("", ".", "..") and not p.endswith((" ", "."))
                 and not re.fullmatch(r"(?i)(?:aux|nul|prn|con|com\d|lpt\d)(?:\..*)?", p) for p in parts)
             and name.casefold() not in folded, "unsafe or duplicate entry " + name)
        folded.add(name.casefold())


def extract_transfer(folder, expand=False):
    proof = json.loads((folder / TRANSFER).read_bytes())
    raw = folder / RAW
    need(file_sha(raw) == proof["archive_sha256"], "transfer digest " + str(raw))
    out = folder / "data"
    if expand:
        out.mkdir()
    with tarfile.open(raw, mode="r|gz") as archive:
        first = archive.next()
        need(first and first.isfile() and first.name == RECEIPT and 0 < first.size <= 32*CHUNK, "missing receipt")
        seal = archive.extractfile(first).read()
        need(hashlib.sha256(seal).hexdigest() == proof["manifest_sha256"], "manifest digest")
        receipt = json.loads(seal)
        need(receipt["schema_version"] == 1 and
             all(receipt.get(k) == proof.get(k) for k in ("key", "scope", "area", "session")), "transfer identity")
        files = receipt["files"]
        need(len(files) == proof["files_checked"] and files and
             sum(row["bytes"] for row in files.values()) <= 4096*CHUNK, "receipt sizes")
        names_ok([*files, RECEIPT])
        if expand:
            need(shutil.disk_usage(out).free > sum(r["bytes"] for r in files.values()) + 512*CHUNK,
                 "insufficient local storage")
            with (out / RECEIPT).open("xb") as f:
                f.write(seal)
        elif out.is_dir():
            need((out / RECEIPT).read_bytes() == seal, "expanded receipt drift")
        seen = set()
        while True:
            member = archive.next()
            if member is None:
                break
            name = member.name
            need(member.isfile() and name in files and name not in seen and
                 files[name]["bytes"] == member.size, "unexpected file " + name)
            seen.add(name)
            with archive.extractfile(member) as f:
                if expand:
                    target = out / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with target.open("xb") as w:
                        sha = digest(f, w)
                else:
                    sha = digest(f)
            need(sha == files[name]["sha256"], "raw data drift " + name)
            if out.is_dir():
                need(sha == file_sha(out / name), "expanded data drift " + name)
        need(seen == set(files), "missing transfer files")
        if out.is_dir():
            need({p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file()} == seen | {RECEIPT},
                 "expanded listing drift")
    return dict(archive_sha256=proof["archive_sha256"], manifest_sha256=proof["manifest_sha256"],
                files=len(seen), area=receipt["area"], scope=receipt.get("scope"), key=receipt["key"])


def pack(output, paths):
    need(INDEX not in paths and paths, "empty part or manifest collision")
    names_ok(paths)
    sums = {}
    with zipfile.ZipFile(output, "x", allowZip64=True) as z:
        for name, path in sorted(paths.items()):
            need(path.is_file() and not path.is_symlink(), "invalid input " + name)
            sums[name] = file_sha(path)
            z.write(path, name, compress_type=zipfile.ZIP_STORED if name.endswith((".gz", ".zip"))
                    else zipfile.ZIP_DEFLATED)
        z.writestr(INDEX, "".join(s + "  " + name + "\n" for name, s in sums.items()))
    return dict(file=output.name, sha256=file_sha(output), bytes=output.stat().st_size, files=len(paths))


def restore(package, pin, output=None):
    need(file_sha(package) == pin, "package SHA-256 differs")
    transfers = []
    with zipfile.ZipFile(package) as z:
        names_ok(z.namelist())
        need(all(not i.is_dir() and not stat.S_ISLNK(i.external_attr >> 16) for i in z.infolist()),
             "regular content only")
        manifest = z.read(INDEX).decode("utf8").splitlines()
        sums = {}
        for line in manifest:
            checksum, name = line.split("  ", 1)
            need(re.fullmatch("[0-9a-f]{64}", checksum) and name not in sums, "bad checksum entry")
            sums[name] = checksum
        need(set(z.namelist()) == set(sums) | {INDEX} and INDEX not in sums, "listing mismatch")
        if output:
            output.mkdir()
            need(shutil.disk_usage(output).free > sum(item.file_size for item in z.infolist()) + 512*CHUNK,
                 "insufficient local storage")
        for name, expected in sums.items():
            with z.open(name) as stream:
                if output:
                    dst = output / name
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    with dst.open("xb") as out:
                        actual = digest(stream, out)
                    if dst.name == TRANSFER and (dst.parent.name == "archive" or dst.parent.name.startswith("transfer-")):
                        transfers.append(dst.parent)
                else:
                    actual = digest(stream)
            need(actual == expected, "package member digest mismatch " + name)
    rows = []
    for folder in transfers:
        if not (folder / "data").exists():
            rows.append(extract_transfer(folder, expand=True))
    return dict(package=package.name, sha256=pin, files=len(sums), transfers=rows)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("archive", type=Path)
    cli.add_argument("--sha256", required=True)
    cli.add_argument("--out", type=Path, help="fresh folder for all primary files and expanded receipts")
    cli.add_argument("--receipt", type=Path)
    args = cli.parse_args()
    result = restore(args.archive, args.sha256, args.out)
    if args.receipt:
        with args.receipt.open("x", encoding="utf8") as f:
            json.dump(result, f, indent=2, sort_keys=True)
            f.write("\n")
    print("verified", result["files"], "files and expanded", len(result["transfers"]), "transfers")
