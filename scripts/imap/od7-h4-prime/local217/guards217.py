"""Offline gates for populated R11 evidence and the approved short P1 schedule."""
from hashlib import sha256
from pathlib import Path
import sys

import raw217
from raw217 import g, require

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "local211"))
import evidence211 as s2

KEYS = tuple(f"{size}-{mode}" for size in (128, 4096)
             for mode in ("inflight_1", "util_50", "util_80"))
ORDER = tuple((key, pair, arm) for pair in range(1, 5)
              for key in (KEYS if pair % 2 else tuple(reversed(KEYS))) for arm in ("a", "b"))
WINDOW_NS = g.WARMUP + g.SCORED
RESERVE = 64 * 1024**2


def check_capacity(*, remaining_ns, read_ladders_ns, overhead_ns, available_bytes,
                   retained_bytes, bytes_per_attempt, extra_bytes):
    """Single-volume lower bound. External placement/journal checks are still required."""
    require(all(g._positive(v) for v in (remaining_ns, read_ladders_ns, overhead_ns,
            available_bytes, bytes_per_attempt, extra_bytes)) and g._uint(retained_bytes),
            "missing_capacity")
    total = (len(ORDER) + 1) * WINDOW_NS + read_ladders_ns + overhead_ns
    require(remaining_ns > total, "insufficient_registration")
    size = 2 * len(ORDER) * g.MAX_SLOTS * bytes_per_attempt + 40_960_000 + extra_bytes
    required = max(12 * 1024**3, size + RESERVE) + retained_bytes
    require(available_bytes >= required, "insufficient_space")
    return dict(raw_windows=len(ORDER), idle_windows=1, fixed_ns=49*WINDOW_NS,
                reservation_ns=total, reservation_bytes=required, **raw217.LOCKED)


def check_populated(empty, current, *, certified_versions, empty_pin, versions_pin):
    """Both pins must be supplied by the caller, outside the challenged snapshot."""
    require(sha256(g._encode(empty)).hexdigest() == empty_pin
            and sha256(g._encode(certified_versions)).hexdigest() == versions_pin, "foreign_reference")
    require(type(certified_versions) is list and len(certified_versions) == 271
            and all(map(g._positive, certified_versions)), "missing_preload")
    epoch = s2.authority(empty["begin"])
    require(s2.authority(empty["end"]) == epoch == s2.authority(current["begin"])
            == s2.authority(current["end"]), "authority_changed")
    original = s2.owners(empty["pages"], epoch)
    for name in ("members", "binary_sha256", "grid_cpu"):
        require(g._encode(current[name]) == g._encode(empty[name]), "group_changed")
    times = (empty["start_ns"], empty["end_ns"], current["start_ns"], current["end_ns"])
    require(all(map(g._uint, times)) and times[0] < times[1] < times[2] < times[3], "stale_snapshot")
    require(len(current["pages"]) == 3, "missing_member")
    for slot, member in enumerate(current["pages"]):
        require(len(member) == 5, "incomplete_pages")
        cursor = 0
        seq = member[0]["observation_sequence"]
        require(g._positive(seq) and seq > empty["pages"][slot][0]["observation_sequence"],
                "stale_sequence")
        for page in member:
            require(page["complete"] is True and type(page["schema_version"]) is int
                    and page["schema_version"] == 1 and g._uint(page["age_ms"])
                    and page["age_ms"] <= 3000 and page["readiness"]["ready"] is True
                    and page["observation_epoch"] == page["readiness"]["epoch"] == epoch
                    and page["compatible_members"] == page["reachable_members"] == 3
                    and g._positive(page["observation_sequence"]) and page["observation_sequence"] == seq,
                    "incoherent_page")
            require(len(page["partitions"]) == min(64, 271-cursor), "partition_count")
            for row in page["partitions"]:
                require(g._uint(row["id"]) and row["id"] == cursor, "partition_id")
                require(row["state"] == "healthy" and g._positive(row["certified_version"])
                        and row["certified_version"] == certified_versions[cursor], "prefix_changed")
                for role in ("primary", "backup"):
                    require(row["local_" + role] is (original[cursor][role] == slot), "owner_changed")
                cursor += 1
            require(g._encode(page["next_after"]) == g._encode(None if cursor == 271 else cursor-1),
                    "wrong_page_cursor")
    return dict(epoch=epoch, partitions=271, map_sha256=s2.MAP_SHA, **raw217.LOCKED)


def check_pair(first, second):
    require(g._positive(first) and g._positive(second)
            and 95*first <= 100*second <= 105*first, "pair_outside_5_percent")


class Pairs:
    """One irreversible pass over the fixed key order. No replacement pair after a stop."""
    def __init__(self, registration_sha256):
        require(g._hash(registration_sha256), "registration_pin")
        self.registration = registration_sha256
        self.group = None
        self.plans = {}
        self.last = None
        self.rows = []
        self.pending = None
        self.stopped = False
        self.seen = set()

    def observe(self, position, receipt, *, native_bytes, source_pin, observation_bytes, observation_pin):
        require(not self.stopped, "latched_stop")
        self.stopped = True
        i = len(self.rows)
        require(i < len(ORDER) and tuple(position) == ORDER[i], "wrong_order")
        key, pair, arm = ORDER[i]
        recomputed, raw = raw217.translate(native_bytes, source_pin, observation_bytes, observation_pin)
        require(raw is not None and g._encode(recomputed) == g._encode(receipt), "receipt_changed")
        obs = g._verify_raw(observation_bytes, observation_pin)
        require(obs["registration_sha256"] == self.registration, "registration_changed")
        identity = g._encode([obs[k] for k in (*g.IDENTITY, "valid_from_unix_ms",
                                              "expires_unix_ms", "connections")])
        if self.group is None:
            self.group = identity
        require(identity == self.group, "identity_changed")
        plan = sha256(g._encode([obs[k] for k in ("rate","routes","ladder_origin_ns")])).digest()
        require(plan == self.plans.setdefault(key, plan), "cell_plan_changed")
        start = obs["connections_before"]["observed_mono_ns"]
        require(self.last is None or start >= self.last, "overlapping_observations")
        self.last = obs["connections_after"]["observed_mono_ns"]
        require(receipt.get("key") == key and receipt.get("status") == "raw_complete"
                and receipt.get("scope") == "raw_only" and not receipt.get("refusals")
                and receipt.get("origin") == "recorded"
                and all(k in receipt and receipt[k] is v for k,v in raw217.LOCKED.items()),
                "ineligible_window")
        require(g._hash(source_pin) and source_pin == receipt["source_sha256"]
                and source_pin not in self.seen, "repeated_or_foreign_window")
        rank = receipt["diagnostic_p99_ns"]
        require(g._positive(rank) and g._uint(receipt["scored_starts"])
                and receipt["scored_starts"] >= g.MIN_SCORED, "invalid_rank")
        self.seen.add(source_pin)
        self.rows.append((key, pair, arm, rank, source_pin))
        if arm == "a":
            self.pending = rank
        else:
            check_pair(self.pending, rank)
            self.pending = None
        self.stopped = False

    def close(self):
        require(not self.stopped and len(self.rows) == len(ORDER), "incomplete_controls")
        self.stopped = True
        return dict(pairs=len(self.rows)//2, **raw217.LOCKED)
