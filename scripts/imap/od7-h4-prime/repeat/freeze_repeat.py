"""Seal the §161 test overlay on one of the two measured §160 inputs."""

import argparse
import gzip
import io
from pathlib import Path
import sys
import tarfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import campaign as c

WORK = c.DEFAULT.with_name("section-161")
PROTOCOL = c.PROTOCOL.parent.with_name("od7-local-161")/"PROTOCOL.md"
PIN = "0c800797337559b57c30215114a8129f710e1ec09961a7ed873fe969e930e17a"
PARENTS = {
    "plain": ("plain-01", "95de4ef4dd1f05306e692e2cab9bf3c37075467b213a1effb57d09cc00ac0d46"),
    "instrumented": ("instrument-02", "53e0c5f7ef7b6f8dccb827ef7ba33c6546d7f79aaa9f920cfb215ae74d473207"),
}
RECEIPT = "h4-prime-repeat-fixture-overlay.json"
ADDED = "crates/hydracache-server/tests/support/imap_od7_repeat_sensors.rs"
CHANGED = {"crates/hydracache-server/tests/support/imap_od7_ax42.rs",
           "crates/hydracache-server/tests/hc2_daemon_process.rs",
           "crates/hydracache-client-hc2/src/od7_pair.rs"}


def changes(profile):
    return CHANGED | ({"crates/hydracache-client-hc2/src/od7_h5/mod.rs"} if profile == "instrumented" else set())


def baseline(profile):
    label, pin = PARENTS[profile]
    folder = c.DEFAULT/("source-"+label)
    original = c.read(folder/"source-lock.json")
    c.need(c.file_sha(folder/"source-lock.json") == pin and
           c.file_sha(folder/"source.tar.gz") == original["archive_sha256"] and
           c.file_sha(PROTOCOL) == PIN and original["purpose"] == "final" and
           original["base"] == c.parent.BASE, "wrong historical input or protocol")
    return original


def freeze(installed, profile, label):
    src = installed.resolve(strict=True)
    c.need(src.parent == (WORK/"fixture-dev").resolve() and not src.name.startswith("input-")
           and c.parent.ID.fullmatch(label), "expected a private §161 installation")
    parent = baseline(profile)
    overlay = c.read(src/RECEIPT)
    c.need(overlay["profile"] == profile and overlay["sha256"]
           and set(overlay["inputs"]) == changes(profile) and set(overlay["sha256"]) == changes(profile) | {ADDED}
           and overlay["sha256"][ADDED] == c.file_sha(HERE/"fixture_sensors.rs"), "overlay declaration")
    for name in overlay["inputs"]:
        c.need(overlay["inputs"][name] == parent["files"][name]["sha256"], "parent source differs: "+name)
    names = {p.relative_to(src).as_posix() for p in src.rglob("*") if p.is_file()}
    c.need(names == set(parent["files"]) | {RECEIPT, ADDED}, "unexpected input file")
    c.parent.portable_listing(parent["files"])
    out = WORK/("source-"+label)
    out.mkdir()
    records = {}
    changed = []
    with (out/"source.tar.gz").open("xb") as stream, gzip.GzipFile(fileobj=stream, mode="wb", mtime=0) as zipped, \
            tarfile.open(fileobj=zipped, mode="w|") as writer:
        for name, old in sorted((parent["files"] | {ADDED: dict(mode=0o644, sha256=None)}).items()):
            path = src/name
            c.need(path.resolve(strict=True) == path and c.parent.source_name(name), "unexpected source path")
            raw = path.read_bytes()
            c.need(c.digest(raw) == overlay["sha256"].get(name, old["sha256"]) and not c.parent.PEM.search(raw)
                   and not c.parent.INLINE_SECRET.search(raw), "unsealed input: "+name)
            item = tarfile.TarInfo(name)
            item.mode, item.size = old["mode"], len(raw)
            records[name] = dict(mode=item.mode, bytes=item.size, sha256=c.digest(raw))
            writer.addfile(item, io.BytesIO(raw))
            if records[name] != old:
                changed.append(name)
    c.need(changed and sum(v["bytes"] for v in records.values()) <= c.parent.MAX_SOURCE, "source budget")
    c.create_file(out/RECEIPT, (src/RECEIPT).read_bytes())
    proof = dict(profile=profile, protocol_sha256=PIN, installer_sha256=c.file_sha(HERE/"fixture_install.py"),
                 overlay_sha256=c.file_sha(out/RECEIPT))
    lock = dict(schema_version=1, base=c.parent.BASE, purpose="final", overlays=changed, files=records,
                archive_sha256=c.file_sha(out/"source.tar.gz"), parent_source_lock_sha256=PARENTS[profile][1],
                diagnostic=proof)
    c.save(out/"source-lock.json", lock)
    print(c.file_sha(out/"source-lock.json"), len(records), "files", changed, flush=True)


def check_build(work, profile, label):
    build, source, digest = c.check.verify_build(work/("transfer-"+label)/"data")
    base = work/("source-"+label)
    parent = baseline(profile)
    proof = source["diagnostic"]
    session = "session.txt" if profile == "plain" else "session-instrument.txt"
    c.need(source == c.read(base/"source-lock.json") and c.file_sha(base/"source-lock.json") == build["source_lock_sha256"]
           and build["session"] == (work/session).read_text().strip() and source["archive_sha256"] == c.file_sha(base/"source.tar.gz")
           and source["parent_source_lock_sha256"] == PARENTS[profile][1]
           and proof == dict(profile=profile, protocol_sha256=PIN, installer_sha256=c.file_sha(HERE/"fixture_install.py"),
                             overlay_sha256=c.file_sha(base/RECEIPT)), "unbound build")
    overlay = c.read(base/RECEIPT)
    delta = {p for p, row in source["files"].items() if row != parent["files"].get(p)}
    c.need(source["files"].keys() == parent["files"].keys() | {ADDED} and delta == set(source["overlays"])
           and delta == changes(profile) | {ADDED} and delta == overlay["sha256"].keys() and overlay["profile"] == profile, "build scope")
    for name in delta:
        c.need(source["files"][name]["sha256"] == overlay["sha256"][name] and
               (c.file_sha(HERE/"fixture_sensors.rs") == overlay["sha256"][ADDED] if name == ADDED else
                parent["files"][name]["sha256"] == overlay["inputs"][name]), "overlay binding")
    return build, digest


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("copy", type=Path)
    cli.add_argument("profile", choices=PARENTS)
    cli.add_argument("label")
    args = cli.parse_args()
    freeze(args.copy, args.profile, args.label)
