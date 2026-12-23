"""Reproduce the two §161 B/Linux replays, bound to locally preserved archives."""

import argparse
from hashlib import file_digest
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import zipfile


PRIME = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PRIME / "repeat"))
from reader_observer import BASE, BASE_SHA, private_observer


ATTEMPTS = {
    "forward": ("rpair-01-i", "pair-b-linux-both-1-i", "06-incident.zip"),
    "mirror": ("rmirror-01-i", "pair-b-linux-both-2-i", "07-mirror.zip"),
}
HISTORICAL = {
    "forward": {"strict": 467, "potentially_strict": 6, "excluded": 18},
    "mirror": {"strict": 469, "potentially_strict": 4, "excluded": 18},
}


def load(path):
    return json.loads(path.read_bytes())


def write(path, data):
    with path.open("x", encoding="utf-8", newline="\n") as out:
        json.dump(data, out, indent=2, sort_keys=True)
        out.write("\n")


def sha(path):
    with path.open("rb") as source:
        return file_digest(source, "sha256").hexdigest()


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def paths(work, side):
    scope, attempt, _ = ATTEMPTS[side]
    attempt_dir = work / scope / "attempts" / attempt
    return attempt_dir, attempt_dir / "archive" / "data"


def inventory(work, preserved, side):
    scope, attempt, zip_name = ATTEMPTS[side]
    attempt_dir, data = paths(work, side)
    declared = {name: digest for digest, name in
                (line.split() for line in (preserved / "SHA256SUMS").read_text().splitlines())}
    archive_path = preserved / zip_name
    zip_sha = sha(archive_path)
    require(zip_sha == declared[zip_name], "preserved ZIP SHA-256 mismatch")
    transfer_path = attempt_dir / "archive" / "verified-transfer.json"
    transfer = load(transfer_path)
    receipt = data / "export-receipt.json"
    require(transfer["scope"] == scope and transfer["key"] == attempt
            and transfer["manifest_sha256"] == sha(receipt), "export receipt identity mismatch")
    tar_path = transfer_path.with_name("evidence.tar.gz")
    tar_sha = sha(tar_path)
    require(tar_sha == transfer["archive_sha256"], "local evidence TAR SHA-256 mismatch")
    members = {}
    with zipfile.ZipFile(archive_path) as archive:
        names = archive.namelist()
        require(len(names) == len(set(names)), "duplicate ZIP members")
        for path in (transfer_path, tar_path, *(attempt_dir / "observer-replay" / f"{stem}.jsonl.gz"
                                             for stem in ("gets", "ack", "tail-491", "windows"))):
            name = path.relative_to(work).as_posix()
            with archive.open(name) as source:
                digest = file_digest(source, "sha256").hexdigest()
            require(digest == (tar_sha if path == tar_path else sha(path)), "ZIP/local member mismatch")
            members[path.name] = {"sha256": digest, "bytes": archive.getinfo(name).file_size}
    return {
        "zip": zip_name, "zip_sha256": zip_sha, "zip_members": len(names), "members": members,
        "manifest_sha256": transfer["manifest_sha256"], "historical_observer_sha256": BASE_SHA,
    }


def arguments(work, side, manifest_sha256):
    scope, attempt, _ = ATTEMPTS[side]
    _, data = paths(work, side)
    run = load(data / "evidence" / "run.json")
    return SimpleNamespace(
        scope=scope, attempt=attempt, diag=data / "diag", evidence=data / "evidence",
        tcp=data / "tcp.tsv", tcp_meta=data / "tcp.json", variant="B", export_sha256=manifest_sha256,
        map_sha256=run["map_sha256"], reference_sha256=run["reference_sha256"],
    )


def replay(work, preserved, side, out):
    out.mkdir(parents=True)
    try:
        provenance = inventory(work, preserved, side)
        write(out / "inputs.json", provenance)
        observer = private_observer()
        args = arguments(work, side, provenance["manifest_sha256"])
        summary = observer.reconcile(args, observer.Observation(), out)
        require(not summary["technical_reasons"], "historical observer technical stop")
        tail = summary["marked_arm"]["strict_tail"]
        require(tail["categories"] == HISTORICAL[side], "historical tail classification mismatch")
        # Compare decoded rows, since gzip headers differ for independently written files.
        import gzip
        attempt_dir, _ = paths(work, side)
        for stem in ("gets", "ack", "tail-491", "windows"):
            name = f"{stem}.jsonl.gz"
            with gzip.open(out / name, "rb") as actual, gzip.open(
                    attempt_dir / "observer-replay" / name, "rb") as expected:
                require(file_digest(actual, "sha256").digest() == file_digest(expected, "sha256").digest(),
                        f"historical decoded ledger mismatch: {stem}")
        return tail
    except Exception as error:
        write(out / "failure.json", {"error": type(error).__name__, "reason": str(error)})
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path)
    parser.add_argument("preserved", type=Path)
    parser.add_argument("side", choices=ATTEMPTS)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    print(json.dumps(replay(args.work.resolve(), args.preserved.resolve(), args.side, args.out), sort_keys=True))


if __name__ == "__main__":
    main()
