"""Assemble the diagnostic source and validate every input against two immutable archives."""
import argparse
import gzip
import hashlib
import io
import json
from pathlib import Path
import sys
import tarfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from order176d import matrix as m

PARENT = "995672f23510d46db03f3e4adf7ef294453ae1ae7ae2da3135ca13f8c41d92b3"
INSTALL = "9d23d6184621dec340ab0b6bb97bce60df5088ff9ec387bef6e2fbc4d4a09cfd"
PREFIX = "crates/hydracache-server/tests/"
SCOPE = "order176e-s2-diagnostic"


def manifest(path):
    m.need(m.sha(path) == INSTALL, "installer receipt")
    value = m.read(path)
    m.need(m.digest(value["overlay_recipe"]) == value["overlay_sha256"] and
           value["source_sha256"] == m.SOURCE and value["matrix_sha256"] == m.MATRIX_SHA,
           "embedded overlay or parent identity")
    return value


def freeze(parent, installation, output):
    m.need(m.sha(parent / "source-lock.json") == PARENT and
           m.sha(parent / "source.tar.gz") == m.SOURCE, "prior S2 freeze")
    old = m.read(parent / "source-lock.json")
    report = manifest(installation / "od7-order176e.json")
    delta = report["test_overlay_sha256"]
    expected = {k: v["sha256"] for k, v in old["files"].items()} | delta
    m.need(len(expected) == 1056 and len(delta) == 20 and all(n.startswith(PREFIX) for n in delta),
           "changes outside the pinned test suite")
    inputs = {n for n in delta if not n.endswith(".rs")}
    m.need({Path(n).name for n in inputs} ==
           {"matrix.csv", "order.csv", "owners-reference.json", "plan.json"}, "embedded files")
    m.need({p.relative_to(installation).as_posix() for p in installation.rglob("*") if p.is_file()} ==
           set(expected) | {"od7-order176" + x + ".json" for x in "bcde"}, "source inventory")
    output.mkdir()
    files = {}
    bundle = output / "source.tar.gz"
    with bundle.open("xb") as target, gzip.GzipFile(filename="", fileobj=target, mode="wb", mtime=0) as gz,\
            tarfile.open(fileobj=gz, mode="w") as archive:
        for name, pin in sorted(expected.items()):
            path = installation / name
            m.need(path.resolve() == installation.resolve() / name and not path.is_symlink(), "indirect source")
            raw = path.read_bytes()
            m.need(hashlib.sha256(raw).hexdigest() == pin, "source differs: " + name)
            info = tarfile.TarInfo(name)
            info.mode = old["files"].get(name, {"mode": 0o644})["mode"]
            info.size = len(raw)
            files[name] = dict(mode=info.mode, bytes=info.size, sha256=pin)
            archive.addfile(info, io.BytesIO(raw))
    proof = dict(scope=SCOPE, diagnostic_only=True, execution_authorized=False, qualification=False,
                 source_sha256=m.SOURCE, overlay_sha256=report["overlay_sha256"], matrix_sha256=m.MATRIX_SHA,
                 install_manifest_sha256=INSTALL, embedded={n: delta[n] for n in sorted(inputs)})
    lock = dict(schema_version=1, base=old["base"], purpose="final", files=files,
                overlays=sorted(set(old["overlays"]) | set(delta)), archive_sha256=m.sha(bundle),
                parent_source_lock_sha256=PARENT, diagnostic=proof)
    m.save(output / "source-lock.json", lock)
    print("sealed", len(files), m.sha(output / "source-lock.json"), lock["archive_sha256"])


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    for name in ("parent", "installation", "output"):
        cli.add_argument(name, type=Path)
    freeze(**vars(cli.parse_args()))
