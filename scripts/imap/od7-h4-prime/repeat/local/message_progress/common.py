"""Shared readers for §169. All paths refer to a checkout or an extracted evidence kit."""
from collections import Counter, defaultdict
from pathlib import Path
import csv
import gzip
import hashlib
import io
import json

INPUT = Path("target/od7-pipeline-075/section-169/inputs.json")
DIGEST = "2adce21853448bef1ee6228abb2ddbff1fcb4093c39fe7b8b457b32aeb2cbfa8"


def need(condition, reason):
    if not condition:
        raise ValueError(reason)


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def checked(meta):
    file = Path(meta["name"])
    need(sha(file) == meta["sha256"], "input checksum " + file.name)
    return file


def inputs():
    need(sha(INPUT) == DIGEST, "unregistered inputs")
    return json.loads(INPUT.read_bytes())


def save(path, data):
    with path.open("x", encoding="utf-8", newline="") as out:
        json.dump(data, out, ensure_ascii=False, sort_keys=True, indent=2)
        out.write("\n")


def stream(path):
    with gzip.open(path, "rb") as source:
        for record in source:
            yield json.loads(record)


def emit(path, rows):
    rows = iter(rows)
    first = next(rows)
    with path.open("xb") as f:
        target = gzip.GzipFile("", "wb", 3, fileobj=f, mtime=0) if path.suffix == ".gz" else f
        with io.TextIOWrapper(target, encoding="utf-8", newline="") as out:
            writer = csv.DictWriter(out, list(first), lineterminator="\n")
            writer.writeheader()
            writer.writerow(first)
            writer.writerows(rows)


def rank(values, p):
    s = sorted(values)
    return s[(len(s) * p - 1) // 100] if s else None


def stats(values):
    return dict(n=len(values), total=sum(values), p50=rank(values, 50), p99=rank(values, 99))


def identity(row):
    return tuple(row[k] for k in ("block", "id", "slot", "context", "term", "generation",
                                  "correlation", "owner_pid", "leader_pid", "role", "schedule_to_reply_ns"))
