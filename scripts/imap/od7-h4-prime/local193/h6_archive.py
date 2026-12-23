"""Extract only the selected H6 replay inputs from the pinned §156 archive."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import tarfile


EXPECTED_SHA256 = "a3950a2bb5f5f2adbc95f2f211104015b2d48310f15f9941a5ef49faf1b810ed"
BLOCKS = (1, 2, 4, 7)
EVIDENCE_FILES = {"manifest.json", "plan.json", "run.json"} | {f"block-{b:03}.json" for b in BLOCKS}


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def prepare(source, target):
    digest = sha(source)
    if digest != EXPECTED_SHA256:
        raise ValueError("unexpected historical source digest")
    allowed = re.compile(r"diag/(h6-\d+\.tsv|h4-gate-\d{3}\.json|window-\d{3}-measurement\.json)")
    target.mkdir(parents=True, exist_ok=False)
    members = {}
    with tarfile.open(source, "r|gz") as archive:
        for member in archive:
            path = Path(member.name)
            selected = (
                allowed.fullmatch(member.name)
                or path.parent.as_posix() == "evidence" and path.name in EVIDENCE_FILES
            )
            if not selected:
                continue
            if not member.isfile() or member.name in members:
                raise ValueError("invalid or duplicate selected archive entry")
            output = target / path
            output.parent.mkdir(exist_ok=True)
            with archive.extractfile(member) as src, output.open("xb") as dst:
                shutil.copyfileobj(src, dst)
            members[member.name] = sha(output)
    manifest = json.loads((target / "evidence/manifest.json").read_bytes())["files"]
    for name in EVIDENCE_FILES - {"manifest.json"}:
        if members["evidence/" + name] != manifest[name]:
            raise ValueError(f"unverified evidence member {name}")
    table = {
        "source_sha256": digest, "source_bytes": source.stat().st_size,
        "blocks": list(BLOCKS), "selected_member_sha256": members,
    }
    (target / "INPUTS.json").write_text(json.dumps(table, indent=2) + "\n", encoding="utf-8")
    return table


def verify(target):
    table = json.loads((target / "INPUTS.json").read_bytes())
    if table["source_sha256"] != EXPECTED_SHA256:
        raise ValueError("invalid source receipt")
    files = {path.relative_to(target).as_posix() for path in target.rglob("*")
             if path.is_file() and path.name != "INPUTS.json"}
    hashes = table["selected_member_sha256"]
    if files != hashes.keys() or any(sha(target / name) != want for name, want in hashes.items()):
        raise ValueError("historical replay input files differ")
    return table


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    args = parser.parse_args()
    table = prepare(args.source, args.target)
    print(f"Extracted and hashed {len(table['selected_member_sha256'])} historical files")
