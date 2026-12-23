"""Verify the closed §156 files, without extraction or any AX42 access."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
import archive
import section156


def listing(manifest):
    result = {}
    for line in manifest.read_text(encoding="utf-8").splitlines():
        m = re.fullmatch(r"([0-9a-f]{64})  ([a-zA-Z0-9_.-]+)", line)
        section156.require(m is not None, "invalid manifest line")
        digest, name = m.groups()
        section156.require(name not in result and name not in (".", ".."), "invalid or repeated name")
        result[name] = digest
    section156.require(result, "empty manifest")
    return result


def verified_file(base, name, digest):
    path = base / name
    section156.require(path.is_file() and not path.is_symlink() and
                       path.resolve().parent == base.resolve() and archive.h4.file_sha(path) == digest,
                       "file missing or changed: " + name)
    return path


def verify(kit, external=None, work_root=None):
    files = listing(kit / "SHA256SUMS")
    section156.require({p.name for p in kit.iterdir() if p.name != "SHA256SUMS"} == files.keys(),
                       "kit file list differs")
    for name, digest in files.items():
        verified_file(kit, name, digest)
    summary = json.loads((kit / "summary-data.json").read_bytes())
    section156.require(files["ax42-registry.json"] ==
                       summary["sources_sha256"]["coordinator-01/ax42-registry.json"],
                       "registry differs from summary")
    print("Kit files", len(files), "SHA256SUMS", hashlib.sha256((kit / "SHA256SUMS").read_bytes()).hexdigest())
    parts = listing(kit / "archive-sha256.txt")
    section156.require(len(parts) == 4, "expected four external archives")
    if external is not None:
        verified = {}
        for name, digest in parts.items():
            report = archive.verify(verified_file(external, name, digest))
            part = report["part"]
            section156.require(part not in verified, "duplicate archive role")
            verified[part] = report
            print(json.dumps(report, sort_keys=True), flush=True)
        section156.require(set(verified) == {"controller", "analysis", "checks", "scripts"}, "wrong archive set")
    if work_root is not None:
        section156.require(section156.assemble(work_root) == summary, "compact replay differs")
        print("Compact replay agrees with all", len(summary["sources_sha256"]), "inputs")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kit", required=True, type=Path)
    parser.add_argument("--archives", type=Path)
    parser.add_argument("--work-root", type=Path)
    args = parser.parse_args()
    verify(args.kit, args.archives, args.work_root)
