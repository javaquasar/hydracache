"""Lock a test-only C4 source overlay against the measured plain source archive."""
import argparse
import gzip
import io
from pathlib import Path
import sys
import tarfile

import fixture_install as fixture

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import campaign as c

SOURCE = "95de4ef4dd1f05306e692e2cab9bf3c37075467b213a1effb57d09cc00ac0d46"
BASE = "3926912f57e3a9d9637d605071808c390099ae28827ba56db77b4f41d4ec9117"
SUPPORT = "crates/hydracache-server/tests/support/imap_od7_"


def freeze(work, label):
    base = work/"source-plain-01"
    build, original, digest = c.check.verify_build(work/"transfer-plain-01/data")
    c.need(c.parent.ID.fullmatch(label) and label.startswith("c4-") and digest == BASE
           and c.file_sha(base/"source-lock.json") == build["source_lock_sha256"] == SOURCE
           and c.read(base/"source-lock.json") == original, "unrecognized plain parent")
    src = work/"c4-developer"/label
    out = work/("source-"+label)
    c.need(not out.exists() and not src.exists() and src.parent.resolve() == fixture.DEVELOPER.resolve(),
           "fresh isolated directory required")
    src.parent.mkdir(exist_ok=True)
    c.parent.unpack_source((base/"source.tar.gz").read_bytes(), original, src)
    receipt = fixture.prepare(src, apply=True)
    changed = set(receipt["output_sha256"])
    c.need(changed == set(receipt["input_sha256"]) and len(changed) == 4 and
           all(path.startswith(SUPPORT) and path.endswith(".rs") for path in changed), "not a fixture-only overlay")
    files = original["files"]
    c.need({x.relative_to(src).as_posix() for x in src.rglob("*") if x.is_file()} == set(files) | {fixture.RECEIPT},
           "unexpected sources in fixture")
    out.mkdir()
    bundle = out/"source.tar.gz"
    updated = {}
    with bundle.open("xb") as file, gzip.GzipFile(fileobj=file, mode="wb", mtime=0) as stream, \
            tarfile.open(fileobj=stream,mode="w|") as writer:
        for name, old in sorted(files.items()):
            path = src/name
            c.need(path.resolve(strict=True) == path and c.parent.source_name(name), "non-source file")
            data = path.read_bytes()
            ref = old["sha256"]
            value = c.digest(data)
            c.need(receipt["input_sha256"].get(name, ref) == ref
                   and receipt["output_sha256"].get(name, ref) == value and (name in changed) == (ref != value)
                   and not c.parent.PEM.search(data) and not c.parent.INLINE_SECRET.search(data), "unsafe delta "+name)
            item = tarfile.TarInfo(name)
            item.mode, item.size = old["mode"], len(data)
            writer.addfile(item, io.BytesIO(data))
            updated[name] = dict(bytes=item.size, mode=item.mode, sha256=value)
    c.need(sum(t["bytes"] for t in updated.values()) <= c.parent.MAX_SOURCE, "expanded bound")
    c.create_file(out/fixture.RECEIPT, (src/fixture.RECEIPT).read_bytes())
    lock = dict(schema_version=1, base=original["base"], purpose="final", overlays=sorted(changed), files=updated,
                archive_sha256=c.file_sha(bundle), parent_source_lock_sha256=SOURCE,
                diagnostic=dict(h4_prime_c4=True, protocol_sha256=c.compose.PROTOCOL,
                                overlay_sha256=c.file_sha(out/fixture.RECEIPT),
                                installer_sha256=c.file_sha(Path(fixture.__file__))))
    c.save(out/"source-lock.json", lock)
    print(label, len(updated), sorted(changed), c.file_sha(out/"source-lock.json"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--label", required=True)
    freeze(c.DEFAULT.resolve(), parser.parse_args().label)
