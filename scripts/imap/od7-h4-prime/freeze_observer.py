"""Seal the separately installed observer against the exact plain source."""

import argparse
import gzip
import io
from pathlib import Path
import tarfile
import tomllib

import campaign as c

h4 = c.parent
RECEIPT = "h4-prime-observer-overlay.json"


def packages(raw):
    return sorted((p["name"], p["version"]) for p in tomllib.loads(raw.decode("utf8"))["package"])


def freeze(work, parent, installed, output):
    base = work / ("source-" + parent)
    observer = (work / "observer").resolve(strict=True)
    src = installed.resolve(strict=True)
    c.need(src.parent == observer and src != observer and not (src / ".git").exists(), "disposable source only")
    original = c.read(base / "source-lock.json")
    c.need(original["archive_sha256"] == c.file_sha(base / "source.tar.gz") and
           original["purpose"] == "final" and original["base"] == h4.BASE, "wrong plain input")
    exported = work / ("transfer-" + parent) / "data"
    build, source, _ = c.check.verify_build(exported)
    c.need(source == original and build["source_lock_sha256"] == c.file_sha(base / "source-lock.json"),
           "source differs from the measured build")
    overlay = c.read(src / RECEIPT)
    c.need(overlay["dependency_versions"] == {"rustls":"0.23.46", "h2":"0.4.19", "tonic":"0.14.6"},
           "observer versions")
    with tarfile.open(base / "source.tar.gz") as reader:
        previous = reader.extractfile("Cargo.lock").read()
    c.need(packages(previous) == packages((src / "Cargo.lock").read_bytes()), "package drift")
    records, changed = {}, []
    inputs = set(original["files"]) | set(overlay["sha256"])
    h4.portable_listing(inputs)
    c.need({x.relative_to(src).as_posix() for x in src.rglob("*") if x.is_file()} == inputs | {RECEIPT},
           "unaccounted file in observer copy")
    c.need(h4.ID.fullmatch(output) and h4.ID.fullmatch(parent), "bad name")
    out = work / ("source-" + output)
    out.mkdir()
    with (out / "source.tar.gz").open("xb") as stream, gzip.GzipFile(fileobj=stream, mode="wb", mtime=0) as zipped, \
            tarfile.open(fileobj=zipped, mode="w|") as writer:
        for name in sorted(inputs):
            p = src / name
            c.need(h4.source_name(name) and p.resolve(strict=True) == p, "disallowed source: " + name)
            data = p.read_bytes()
            c.need(not h4.PEM.search(data) and not h4.INLINE_SECRET.search(data), "unsafe source")
            old = original["files"].get(name, {})
            expected = overlay["sha256"].get(name, old.get("sha256"))
            digest = c.digest(data)
            c.need(digest == expected, "source changed: " + name)
            mode = old.get("mode", 0o644)
            records[name] = dict(mode=mode, bytes=len(data), sha256=digest)
            if records[name] != old:
                changed.append(name)
            item = tarfile.TarInfo(name)
            item.size, item.mode = len(data), mode
            writer.addfile(item, io.BytesIO(data))
    c.need(changed and sum(x["bytes"] for x in records.values()) <= h4.MAX_SOURCE, "observer source bounds")
    h4.create_file(out / RECEIPT, (src / RECEIPT).read_bytes())
    lock = dict(schema_version=1, base=h4.BASE, purpose="final", overlays=changed, files=records,
                archive_sha256=c.file_sha(out / "source.tar.gz"),
                parent_source_lock_sha256=c.file_sha(base / "source-lock.json"),
                diagnostic=dict(h4_prime_observer=True, protocol_sha256=c.compose.PROTOCOL,
                                overlay_sha256=c.file_sha(out / RECEIPT)))
    c.save(out / "source-lock.json", lock)
    print(c.file_sha(out / "source-lock.json"), len(records), "files,", len(changed), "changes")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--work", type=Path, default=c.DEFAULT)
    cli.add_argument("--plain", required=True)
    cli.add_argument("--copy", type=Path, required=True)
    cli.add_argument("--output", required=True)
    args = cli.parse_args()
    freeze(args.work.resolve(strict=True), args.plain, args.copy, args.output)
