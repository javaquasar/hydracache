"""Check first covering ACK witnesses and same-ID ordering against the retained TCP rows."""

import argparse
from bisect import bisect_left
from collections import Counter, defaultdict
from contextlib import ExitStack
import csv
import gzip
import json
from pathlib import Path

from analyze import ByteCoverage, MAX_STREAM, SEQ_MASK, digest, load
from report import io_boundary, quantiles, separation, tail


def at_pair(transfer):
    if not transfer or "local" not in transfer:
        return None
    local, remote = transfer["local"], transfer["peer"]
    return int(local.rsplit(":", 1)[1]), int(remote.rsplit(":", 1)[1])


def read_join(ledger):
    rows = {}
    with gzip.open(ledger, "rt", encoding="utf-8") as file:
        for line in file:
            row = json.loads(line)
            key = row["block"], row["id"]
            if key in rows:
                raise ValueError(f"duplicate measured GET {key}")
            row = {field: row.get(field) for field in ("block", "id", "arm", "generation", "correlation",
                   "status", "reasons", "fixture_latency_ns", "outstanding", "request", "reply", "next_poll",
                   "next_planned_id", "previous_reply", "stages_ns")}
            rows[key] = row
    return rows


class PortTrace:
    def __init__(self):
        self.origin = None
        self.ack = []
        self.payload = []
        self.ack_ends = []
        self.advancing = []
        self.tx = None

    def build(self, peer):
        if self.origin is None or peer.origin is None:
            raise ValueError("capture misses public TCP SYN origin")
        fragments = []
        for clock, seq, length in sorted(self.payload, key=lambda row: row[0]):
            start = (seq - self.origin) & SEQ_MASK
            end = start + length
            if end >= MAX_STREAM:
                raise ValueError("packet exceeds the attested sequence span")
            fragments.append((start, end, clock))
        self.tx = ByteCoverage(fragments)
        previous = -1
        for clock, ack, seq, length in sorted(peer.ack, key=lambda row: row[0]):
            end = (ack - self.origin) & SEQ_MASK
            if end <= previous:
                continue
            if end >= MAX_STREAM:
                raise ValueError("ACK exceeds the attested sequence span")
            carrier = None if length == 0 else (seq - peer.origin) & SEQ_MASK
            if carrier is not None and carrier + length >= MAX_STREAM:
                raise ValueError("ACK carrier exceeds the attested sequence span")
            self.ack_ends.append(end)
            self.advancing.append({"lo": max(0, previous), "hi": end, "clock_ns": list(clock),
                                   "carried_bytes": length,
                                   "carrier_range": [carrier, carrier + length] if carrier is not None else None})
            previous = end

    def covering_ack(self, end):
        found = bisect_left(self.ack_ends, end)
        return self.advancing[found] if found < len(self.advancing) else None

    def covering_tx(self, end):
        return self.tx.boundary(end)

    def covering_tx_prefix(self, end):
        return self.tx.boundary(end, prefix=True)


def packet_checks(path, pairs):
    directions = {pair: PortTrace() for pair in pairs | {pair[::-1] for pair in pairs}}
    with path.open(encoding="utf-8", newline="") as file:
        reader = csv.DictReader(file, delimiter="\t")
        for row in reader:
            pair = int(row["sport"]), int(row["dport"])
            direction = directions.get(pair)
            if direction is None:
                continue
            seq, ack, length = int(row["seq"]), int(row["ack"]), int(row["length"])
            clock = int(row["mono_lo_ns"]), int(row["mono_hi_ns"])
            if "S" in row["flags"]:
                origin = (seq + 1) & SEQ_MASK
                if seq < 0 or direction.origin not in (None, origin):
                    raise ValueError(f"inconsistent SYN origin for {pair}")
                direction.origin = origin
            if length:
                if seq < 0 or "S" in row["flags"]:
                    raise ValueError(f"unbound TCP data origin for {pair}")
                direction.payload.append((clock, seq, length))
            if ack >= 0:
                direction.ack.append((clock, ack, seq, length))
    for pair, direction in directions.items():
        direction.build(directions[pair[::-1]])
    return directions


def ordering(difference):
    if difference is None:
        return "unavailable"
    if difference[0] > 0:
        return "first_before_second"
    if difference[1] < 0:
        return "first_after_second"
    return "overlap"


def verify_ack(expected, actual, label):
    if expected is None:
        if actual is not None:
            raise ValueError(f"omitted covering ACK for {label}")
        return
    if actual is None or any(actual[key] != value for key, value in expected.items()):
        raise ValueError(f"first covering ACK disagrees for {label}")


def successor_packet(carrier, successor_request):
    if carrier is None:
        return "missing_ack"
    if carrier["carrier_range"] is None:
        return "pure_ack"
    if successor_request is None or "ciphertext" not in successor_request:
        return "no_bound_measured_successor"
    low, high = successor_request["ciphertext"]
    start, stop = carrier["carrier_range"]
    if start >= high or stop <= low:
        return "disjoint_from_successor_request"
    if successor_request["status"] != "resolved":
        return "ambiguous_successor_request_range"
    if start <= low and stop >= high:
        return "contains_successor_request_range"
    if start < high <= stop:
        return "contains_successor_request_terminal_byte"
    return "overlaps_successor_without_terminal_byte"


def attributable(row, joined, directions):
    label = row["block"], row["id"]
    checked = 0
    for name in ("request", "reply"):
        transfer = row[name]
        pair = at_pair(transfer)
        if pair is None or "ciphertext" not in transfer:
            continue
        end = transfer["ciphertext"][1]
        raw = directions[pair]
        verify_ack(transfer["first_covering_ack"], raw.covering_ack(end), (label, name))
        if transfer["first_tx_covering_ns"] != raw.covering_tx(end):
            raise ValueError(f"first covering TX interval disagrees for {label}/{name}")
        if transfer["tx_prefix_completed_ns"] != raw.covering_tx_prefix(end):
            raise ValueError(f"complete TX prefix interval disagrees for {label}/{name}")
        if transfer["first_covering_ack"] is not None:
            checked += 1
    current = row["reply"] or {}
    outstanding = row["outstanding"]
    cipher_range = outstanding.get("range")
    prior = None
    if cipher_range and cipher_range[0] < cipher_range[1]:
        prior = directions[at_pair(current)].covering_ack(cipher_range[1])
        verify_ack(outstanding.get("ack_covering_prior_hi"), prior, (label, "prior"))
    follow = row["next_poll"]
    successor = joined.get(tuple(follow[1])) if follow else None
    if follow:
        if successor is None or follow[2] != [successor["generation"], successor["correlation"]]:
            raise ValueError(f"actual next GET disagrees with ledger identity for {label}")
        if successor["generation"] != row["generation"] or successor["block"] != row["block"]:
            raise ValueError(f"actual next GET crosses session or block for {label}")
    next_request = successor["request"] if successor else None
    if at_pair(next_request) and at_pair(current) and at_pair(next_request) != at_pair(current)[::-1]:
        raise ValueError(f"actual next GET changed TCP peer pair for {label}")
    tx = current.get("first_tx_covering_ns")
    prefix = current.get("tx_prefix_completed_ns")
    prior_clock = prior["clock_ns"] if prior else None
    next_poll = [follow[0], follow[0]] if follow else None
    stages = row["stages_ns"] or {}
    decoded, reply_poll = stages.get("client_decode"), stages.get("server_reply_poll")
    near = bool(follow and decoded is not None and reply_poll is not None
                and 0 < decoded - follow[0] <= 200_000 and reply_poll < follow[0])
    read = io_boundary(current.get("read"))
    write = io_boundary(current.get("write"))
    carrier = successor_packet(prior, next_request)
    # Require the observed ACK segment to contain the terminal request byte,
    # confirm it was also the first packet covering that byte, and keep the
    # observed write/ACK/TX brackets strictly ordered.
    strict = (row["status"] == "resolved" and outstanding["class"] in {"previous_reply_data", "standalone_window_update"}
              and write is not None and prior_clock is not None and tx is not None and follow is not None
              and write[1] < prior_clock[0] and follow[0] < prior_clock[0] and prior_clock[1] < tx[0]
              and carrier in {"contains_successor_request_range", "contains_successor_request_terminal_byte"}
              and next_request["first_tx_covering_ns"] == prior_clock)
    return {"block": row["block"], "id": row["id"], "arm": row["arm"],
            "generation": row["generation"], "correlation": row["correlation"],
            "fixture_latency_ns": row["fixture_latency_ns"], "status": row["status"], "reasons": row["reasons"],
            "request_reply_acks_checked": checked, "outstanding_class": outstanding["class"],
            "outstanding_range": cipher_range, "previous_reply": row["previous_reply"],
            "outstanding_frame_types": sorted({frame["ty"] for frame in outstanding.get("frames", ())}),
            "first_covering_prior_ack": prior, "first_covering_current_ack": current.get("first_covering_ack"),
            "reply_poll_ns": reply_poll, "decode_ns": decoded, "next_poll": follow,
            "next_poll_near": near, "next_planned_id": row["next_planned_id"],
            "carrier_relation": carrier, "strict_ordered_ack_carrier_is_successor": strict,
            "reply_final_write_ns": write, "reply_final_tx_ns": tx, "reply_tx_prefix_completed_ns": prefix,
            "reply_final_client_read_ns": read,
            "next_poll_to_prior_ack_ns": separation(next_poll, prior_clock),
            "next_poll_to_final_tx_ns": separation(next_poll, tx),
            "next_poll_to_client_read_ns": separation(next_poll, read),
            "prior_ack_to_final_tx_ns": separation(prior_clock, tx),
            "prior_ack_to_reply_prefix_completion_ns": separation(prior_clock, prefix),
            "prior_ack_to_client_read_ns": separation(prior_clock, read),
            "final_write_to_final_tx_ns": separation(write, tx),
            "terminal_tx_to_prefix_completion_ns": separation(tx, prefix),
            "final_write_completed_to_prior_ack_ns": separation([write[1], write[1]] if write else None, prior_clock)}


INTERVALS = ("next_poll_to_prior_ack_ns", "next_poll_to_final_tx_ns", "next_poll_to_client_read_ns",
             "prior_ack_to_final_tx_ns", "prior_ack_to_reply_prefix_completion_ns", "prior_ack_to_client_read_ns",
             "final_write_to_final_tx_ns", "final_write_completed_to_prior_ack_ns", "terminal_tx_to_prefix_completion_ns")


def cohort(rows):
    intervals = {}
    for name in INTERVALS:
        bounds = [row[name] for row in rows if row[name] is not None]
        intervals[name] = {"bounds_lo": quantiles(bound[0] for bound in bounds),
                           "bounds_hi": quantiles(bound[1] for bound in bounds),
                           "ordering": Counter(ordering(row[name]) for row in rows)}
    previous_ack = [row for row in rows if row["first_covering_prior_ack"] is not None]
    status = Counter(row["status"] for row in rows)
    return {"rows": len(rows), "status": status, "unresolved_reasons": Counter(reason for row in rows for reason in row["reasons"]),
            "request_reply_acks_checked": sum(row["request_reply_acks_checked"] for row in rows),
            "first_covering_prior_acks_checked": len(previous_ack),
            "strict_ordered_ack_carrier_is_successor": sum(row["strict_ordered_ack_carrier_is_successor"] for row in rows),
            "outstanding_classes": Counter(row["outstanding_class"] for row in rows),
            "outstanding_frame_types": Counter(",".join(map(str, row["outstanding_frame_types"])) or "none"
                                               for row in rows),
            "prior_ack_carrier_relations": Counter(row["carrier_relation"] for row in previous_ack),
            "next_poll_near": sum(row["next_poll_near"] for row in rows),
            "near_next_poll_agrees_with_plan": sum(row["next_poll_near"] and row["next_poll"][1][1] == row["next_planned_id"]
                                                   for row in rows),
            "ordered_boundary_intervals_ns": intervals}


def report(ledger, receipt, tcp_path, output):
    stated = load(receipt)
    tcp_sha = digest(tcp_path)
    expected_hashes = {value for path, value in stated["inputs_sha256"].items() if Path(path).name == tcp_path.name}
    if expected_hashes != {tcp_sha} or stated["tcp_dropped"] != 0:
        raise ValueError("capture differs from the admitted primary application/TCP replay")
    joined = read_join(ledger)
    if len(joined) != stated["expected_gets"]:
        raise ValueError("primary join ledger denominator mismatch")
    pairs = {at_pair(row[name]) for row in joined.values() for name in ("request", "reply")} - {None}
    directions = packet_checks(tcp_path, pairs)
    groups = defaultdict(list)
    for row in joined.values():
        detail = attributable(row, joined, directions)
        groups[detail["arm"]].append(detail)
        output.write(json.dumps(detail, separators=(",", ":")) + "\n")
    arms = {}
    for arm, rows in groups.items():
        ranked, rank, worst = tail(rows, "schedule_to_reply")
        near = [row for row in worst if row["next_poll_near"] and row["status"] == "resolved"]
        prior_data_near = [row for row in near if row["outstanding_class"] == "previous_reply_data"]
        carriers = [row for row in worst if row["strict_ordered_ack_carrier_is_successor"]]
        arms[arm] = {"population": cohort(rows), "nearest_rank": rank,
                     "p99_schedule_to_reply_ns": ranked[rank - 1]["fixture_latency_ns"]["schedule_to_reply"] if rank else None,
                     "rank_tail": cohort(worst), "resolved_near_next_poll_rank_tail": cohort(near),
                     "strict_ordered_ack_carrier_rank_tail": cohort(carriers),
                     "previous_reply_data_and_near_next_poll_rank_tail": cohort(prior_data_near),
                     "above_7ms": cohort([row for row in ranked if row["fixture_latency_ns"]["schedule_to_reply"] > 7_000_000])}
    return {"schema": 1, "inputs_sha256": {"ledger": digest(ledger), "primary_summary": digest(receipt), "tcp": tcp_sha},
            "expected_gets": len(joined), "directions": len(directions), "arms": arms}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for argument in ("ledger", "receipt", "tcp", "out"):
        parser.add_argument(f"--{argument}", type=Path, required=True)
    args = parser.parse_args()
    args.out.mkdir()
    try:
        with ExitStack() as stack:
            observations = stack.enter_context(gzip.open(args.out / "delivery.jsonl.gz", "xt", encoding="utf-8", compresslevel=3))
            summary = report(args.ledger, args.receipt, args.tcp, observations)
    except (OSError, KeyError, ValueError) as error:
        (args.out / "failure.json").write_text(json.dumps({"error": str(error)}) + "\n", encoding="utf-8")
        raise SystemExit(f"H5 delivery replay failed: {error}") from error
    (args.out / "delivery-summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
