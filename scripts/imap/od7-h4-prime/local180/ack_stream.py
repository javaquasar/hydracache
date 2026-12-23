"""Reversible column encoding for checked, normalized archive streams."""

import gzip
from hashlib import sha256
import json

from ack_replay import load, require, write


def json_rows(path):
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8") as source:
        for row in source:
            yield json.loads(row)


def encoded(row):
    return (json.dumps(row, separators=(",", ":"), sort_keys=True) + "\n").encode()


def streams(out, name, columns, rows, identity):
    full_path = out / f"{name}-full.jsonl"
    compact_path = out / f"{name}-compact.jsonl"
    manifest_path = out / f"{name}-schema.json"
    digest = sha256()
    count = 0
    with full_path.open("xb") as full, compact_path.open("xb") as compact:
        for row in rows:
            require(set(row) == set(columns), "normalized archive row differs from declared schema")
            values = encoded([row[column] for column in columns])
            compact.write(values)
            full.write(encoded(row))
            digest.update(values)
            count += 1
    manifest = {"schema": 1, "columns": list(columns), "rows": count, "values_sha256": digest.hexdigest(),
                "full_bytes": full_path.stat().st_size, "compact_bytes": compact_path.stat().st_size,
                "identity": identity}
    write(manifest_path, manifest)
    restored = list(decode(compact_path, manifest_path, columns, count, identity))
    require(list(json_rows(full_path)) == restored, "full and compact values disagree")
    return restored, manifest


def decode(path, manifest_path, columns, expected_count, identity):
    manifest = load(manifest_path)
    require(manifest["schema"] == 1 and manifest["columns"] == list(columns)
            and manifest["rows"] == expected_count and manifest["identity"] == identity,
            "compact stream schema, denominator or archive identity differs")
    digest = sha256()
    count = 0
    for row in json_rows(path):
        require(type(row) is list and len(row) == len(columns), "compact row width differs")
        count += 1
        digest.update(encoded(row))
        yield dict(zip(columns, row, strict=True))
    require(count == expected_count and digest.hexdigest() == manifest["values_sha256"],
            "compact stream lost, reordered or replaced rows")
