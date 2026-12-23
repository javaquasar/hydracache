"""Reproduce the two calibration inputs locally without changing the product checkout."""
from argparse import ArgumentParser
from copy import deepcopy
from pathlib import Path
import gzip
import hashlib
import io
import json
import tarfile

HERE = Path(__file__).resolve().parent
PARENT_LOCK = "bc846b756ad599477da18b8875729511882b4076582695639b39ed33cbf95f23"
PARENT_TAR = "7d0791ecd58bdc16a11908b5682b883afba9e8910f07597f38539953130f328b"
INSTALL = "9d23d6184621dec340ab0b6bb97bce60df5088ff9ec387bef6e2fbc4d4a09cfd"
PREFIX = "crates/hydracache-server/tests/"
ADAPTER = PREFIX + "support/imap_od7_176e_adapter.rs"
HEADER = PREFIX + "support/imap_od7_176e_build_id.rs"
LEGACY = PREFIX + "hc2_daemon_process.rs"
PARALLEL = b'#[tokio::test(flavor = "multi_thread", worker_threads = 4)]'
STAMP = "OD7_CALIBRATION_RUNTIME multi_thread workers=4"
SLOTS = ["calibration-1-original", "calibration-1-cap4"]


def need(ok, msg):
    if not ok:
        raise ValueError(msg)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def pin(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def canonical(obj):
    return (json.dumps(obj, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()


def compact(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def save(path, doc):
    with path.open("xb") as stream:
        stream.write(canonical(doc))


def once(data, before, after):
    need(data.count(before) == 1, "changed or ambiguous native entry")
    return data.replace(before, after)


def fix(old, legacy):
    established = (PARALLEL + b'\n#[ignore = "explicit H4 diagnostic in an isolated AX42 fixture"]\n'
                   b'async fn od7_h4_ax42_pair() {')
    need(legacy.count(established) == 1, "legacy runtime drift")
    label = (b'\n#[ignore = "separately issued isolated \xc2\xa7176e diagnostic, never used for offline exports"]\n'
             b'async fn od7_order176e_s2_issued() {\n')
    check = b"""    let handle = tokio::runtime::Handle::current();
    assert_eq!(handle.runtime_flavor(), tokio::runtime::RuntimeFlavor::MultiThread);
    assert_eq!(handle.metrics().num_workers(), 4);
""" + b'    println!("' + STAMP.encode() + b'");\n'
    return once(old, b"#[tokio::test]" + label, PARALLEL + label + check)


def freeze(parent, installation, output):
    need(pin(parent / "source-lock.json") == PARENT_LOCK and pin(parent / "source.tar.gz") == PARENT_TAR
         and pin(installation) == INSTALL, "parent archive, lock or installer mismatch")
    old = json.loads((parent / "source-lock.json").read_bytes())
    prior = json.loads(installation.read_bytes())
    files = old["files"]
    need(len(files) == 1056 and old["archive_sha256"] == PARENT_TAR
         and sha(compact(prior["overlay_recipe"])) == prior["overlay_sha256"] == old["diagnostic"]["overlay_sha256"],
         "wrong parent inventory")
    with tarfile.open(parent / "source.tar.gz", "r:gz") as reader:
        members = reader.getmembers()
        need([m.name for m in members] == sorted(files) and all(m.isfile() and m.mode == files[m.name]["mode"]
             and m.size == files[m.name]["bytes"] for m in members), "source inventory differs")
        payload = {m.name: reader.extractfile(m).read() for m in members}
    need(all(sha(payload[n]) == r["sha256"] for n, r in files.items()), "bad input hash")
    payload[ADAPTER] = fix(payload[ADAPTER], payload[LEGACY])
    recipe = deepcopy(prior["overlay_recipe"])
    recipe["files"][ADAPTER] = sha(payload[ADAPTER])
    recipe.update(parent_lock_sha256=PARENT_LOCK, calibration_freezer_sha256=pin(Path(__file__)))
    need(all(sha(payload[n]) == h for n,h in recipe["files"].items()), "changed fixture input")
    overlay = sha(compact(recipe))
    payload[HEADER] = once(payload[HEADER], prior["overlay_sha256"].encode(), overlay.encode())
    changed = {n:sha(v) for n,v in payload.items() if sha(v) != files[n]["sha256"]}
    need(set(changed) == {ADAPTER, HEADER}, "only the test entry and its embedded identity may change")
    output.mkdir()
    lock = deepcopy(old)
    for n,h in changed.items():
        lock["files"][n].update(sha256=h, bytes=len(payload[n]))
    manifest = dict(parent_install_sha256=INSTALL, parent_lock_sha256=PARENT_LOCK, overlay_sha256=overlay,
                    changed=changed, overlay_recipe=recipe, scope="order176e-s2-diagnostic",
                    calibration_order=SLOTS, qualification=False, execution_authorized=False,
                    runtime="multi_thread", workers=4, unchanged=len(files)-len(changed))
    save(output / "fixture.json", manifest)
    target = output / "source.tar.gz"
    with target.open("xb") as stream, gzip.GzipFile(filename="", fileobj=stream, mode="wb", mtime=0) as gz,\
            tarfile.open(fileobj=gz, mode="w") as archive:
        for name, body in sorted(payload.items()):
            info = tarfile.TarInfo(name)
            info.mode = files[name]["mode"]
            info.size = len(body)
            archive.addfile(info, io.BytesIO(body))
    lock.update(archive_sha256=pin(target), parent_source_lock_sha256=PARENT_LOCK)
    lock["diagnostic"].update(overlay_sha256=overlay, calibration_fixture_sha256=pin(output / "fixture.json"))
    save(output / "source-lock.json", lock)
    print("lock", pin(output / "source-lock.json"), "tar", pin(target), target.stat().st_size, "overlay", overlay)


if __name__ == "__main__":
    cli = ArgumentParser(description=__doc__)
    for name in ("parent", "installation", "output"):
        cli.add_argument(name, type=Path)
    freeze(**vars(cli.parse_args()))
