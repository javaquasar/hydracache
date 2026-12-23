"""Common §188 constants and strict, read-only JSON evidence access."""

import gzip
import json
import re
from hashlib import sha256
from pathlib import Path

SIZES = (128, 4096)
LOADS = ("inflight_1", "util_50", "util_80")
LEVELS = (1, 2, 4, 8, 16, 32)
SEED = 75007
PARTITIONS = 271
SECOND = 1_000_000_000
MIN_SAMPLES = 10_000
SLOT_LIMIT = 100_000
ACTIVE_LIMIT = 1024
RESERVE = 64 * 1024 * 1024


class Incomplete(ValueError):
    """The input cannot support a cell comparison."""


def need(condition, reason):
    if not condition:
        raise Incomplete(reason)


def uint(value, name):
    need(type(value) is int and value >= 0, f"{name}: expected unsigned integer")
    return value


def digest(value, name):
    need(isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value),
         f"{name}: expected SHA-256")
    return value


def _identical(actual, value):
    if type(actual) is not type(value):
        return False
    if isinstance(value, dict):
        return actual.keys() == value.keys() and all(_identical(actual[k], v) for k, v in value.items())
    if isinstance(value, list):
        return len(actual) == len(value) and all(_identical(a, b) for a, b in zip(actual, value))
    return actual == value


def same_fields(row, expected, context):
    for field, value in expected.items():
        need(field in row and _identical(row[field], value), f"{context}: {field} mismatch")


def rank(values, percent=99):
    need(bool(values), "empty percentile")
    index = (len(values) * percent + 99) // 100
    return index, sorted(values)[index - 1]


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def _object(pairs):
    result = {}
    for key, value in pairs:
        need(key not in result, f"duplicate JSON key {key}")
        result[key] = value
    return result


class Evidence:
    def __init__(self, root):
        self.root = Path(root)
        self.files = {}
        self.direct_native = False

    def read(self, name, with_hash=False):
        relative = name.removeprefix("i5-native/") if self.direct_native else name
        path = self.root / relative
        compressed = path.with_suffix(path.suffix + ".gz")
        need(not (path.is_file() and compressed.is_file()), f"ambiguous input {name}")
        if compressed.is_file():
            path = compressed
        raw = path.read_bytes()
        self.files[path.relative_to(self.root).as_posix()] = sha256(raw).hexdigest()
        decoded = gzip.decompress(raw) if path.suffix == ".gz" else raw
        value = json.loads(decoded, object_pairs_hook=_object)
        if with_hash:
            return value, sha256(decoded).hexdigest()
        return value


def validate_placement(place):
    members = place["members"]
    need(len(members) == 3 and len({m["node_id"] for m in members}) == 3, "R11 member roster")
    need(all(isinstance(m["node_id"], str) and m["node_id"]
             and uint(m["generation"], "R11 generation") > 0 for m in members), "R11 member identity")
    leader = place["leader"]
    need(leader["node_id"] in {m["node_id"] for m in members}
         and uint(leader["term"], "R11 term") > 0
         and uint(leader["epoch"], "R11 epoch") > 0, "R11 leader")
    primary = place["primary"]
    need(len(primary) == PARTITIONS and all(type(slot) is int and 0 <= slot < 3 for slot in primary)
         and set(primary) == {0, 1, 2}, "R11 primary partition map")


def validate_registration(row):
    same_fields(row, {"schema_version": 1, "network_us": 200, "route": "owner",
                      "operation": "get", "seed": SEED, "key_distribution": "uniform_partitions",
                      "platform": "linux", "candidate": "E", "max_read_wait_ms": 500,
                      "release_eligible": False}, "registration")
    need(row["scope"] in ("synthetic", "diagnostic"), "bad registration scope")
    same_fields(row["topology"], {"members": 3, "replication_factor": 2, "write_quorum": 2,
                                 "routing": "server_side_proxy"}, "topology")
    for field in ("registration_id", "build_sha256", "roster_sha256", "host_id"):
        digest(row[field], field)
    validate_placement(row["placement"])
    r11 = row["r11"]
    backup = r11["backup"]
    need(len(backup) == PARTITIONS and all(type(b) is int and 0 <= b < 3 and b != p
         for p, b in zip(row["placement"]["primary"], backup)), "R11 backup map")
    ports = r11["ports"]
    need(len(ports) == 12 and len(set(ports)) == 12
         and all(type(p) is int and 0 < p <= 65535 for p in ports), "R11 ports")
    roster = {"placement": row["placement"], "backup": backup, "ports": ports}
    encoded = json.dumps(roster, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    need(sha256(encoded).hexdigest() == row["roster_sha256"], "R11 roster digest mismatch")
    s2 = row["s2"]
    expected_s2 = [{"slot": i, "node_id": m["node_id"], "generation": m["generation"],
                    "sdk_generation": 75001 + i, "socket_witness": True}
                   for i, m in enumerate(row["placement"]["members"])]
    need(len(s2["connections"]) == 3, "S2 connection count")
    for actual, expected in zip(s2["connections"], expected_s2):
        same_fields(actual, expected, "S2 connection")
    digest(s2["evidence_sha256"], "S2 evidence")
    same_fields(row["controls"], {"adr_0024": True, "hc2_ordering": True,
                                 "mutation_barriers": True}, "registration controls")


def bind(row, registration, context):
    same_fields(row, {k: registration[k] for k in ("registration_id", "build_sha256",
                "host_id", "roster_sha256", "network_us")}, context)


def ratio_json(value):
    return {"numerator": value.numerator, "denominator": value.denominator,
            "approx": float(value)}
