"""Inputs and strict helpers for the offline §183 P reader and model."""
from hashlib import file_digest, sha256
import gzip
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[3]
REGISTRATION = REPO / "docs/testing/imap/0.75/od7-local-182/tables/p-registration.json"
EVIDENCE = REPO / "target/od7-pipeline-075/section-183/p"
sys.path.insert(0, str(HERE.parent / "local182"))
from native_capture import native_capture
import p_protocol as prior

CPU = ("generator", "F0", "F1", "L2")
ROLES = ("all", "F0", "F1")
CLOCKS = ("schedule", "sdk")
RATE = 1745.185762579507
MIB = 1 << 20
VALUE = "005b6774edce2ecfaa4cf78bf8090daa36cbca5d10b70bd28b855952c10a5698"
MAP = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"
OPEN = "ABBABAAB"
MIRROR = "BAABABBA"
CELLS = ("E/Linux","B/Linux","B/C1","D/C1","E/C1")
CPU_FIELDS = ("start_ticks","user_ticks","system_ticks")


def need(ok, message):
    if not ok:
        raise ValueError(message)


def exact(left, right, message):
    prior.exact(left, right, message)


def integer(value, low=0):
    return type(value) is int and value >= low


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def encode(doc):
    return json.dumps(doc, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


def emit(path, doc, compressed=False):
    with path.open("xb") as out:
        if compressed:
            with gzip.GzipFile(fileobj=out,filename="",mode="wb",mtime=0,compresslevel=2) as stream:
                stream.write(encode(doc))
        else:
            out.write(encode(doc) + b"\n")


def open_in(path):
    alternate = Path(str(path) + ".gz")
    paths = [candidate for candidate in (path, alternate) if candidate.exists() or candidate.is_symlink()]
    need(len(paths)==1 and paths[0].is_file() and not paths[0].is_symlink(), f"absent, invalid or duplicated input {path.name}")
    return gzip.open(alternate, "rb") if paths[0] == alternate else path.open("rb")


def load(path):
    with open_in(path) as stream:
        return json.load(stream, object_pairs_hook=pairs, parse_constant=constant)


def pairs(items):
    result = {}
    for key, value in items:
        need(key not in result, "duplicate JSON key")
        result[key] = value
    return result


def constant(name):
    raise ValueError(f"nonfinite JSON value {name}")


def fresh(path):
    out = path.resolve()
    need(out.is_relative_to(EVIDENCE) and out != EVIDENCE, "output outside §183 P")
    return out


def deadline(identifier):
    # Rust Duration::from_secs_f64(i / rate), preserving f64 division.
    numerator, denominator = (identifier / RATE).as_integer_ratio()
    return (2 * numerator * 1_000_000_000 + denominator) // (2 * denominator)


def position(key):
    row, = [r for r in load(REGISTRATION)["positions"] if r["key"] == key]
    need(row["profile"] == "P" and row["stage"] in ("P-short","P-full"), "not a P position")
    return row


def owner_reference():
    path = HERE / "owners.json"
    need(digest(path) == "c31ff32ce9783a554245eb8314722eb1a290751db764bc7ffc734edaaa124ce8","owner reference SHA")
    ref = load(path)
    need(all(len(ref[k])==271 for k in ("primary","owners","partitions")),"owner reference dimensions")
    need(sha256(bytes(ref["primary"])).hexdigest() ==
         "12c821403e0a9a0573d1dee714ddbec726c92e9d091239ef30979589fa3afccd","primary map pin")
    exact([ref["primary"][part] for part in ref["partitions"]],ref["owners"],"canonical owner sequence")
    return ref
