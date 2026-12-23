"""Packet occurrence evidence from attested TCP projection rows."""

from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass
from operator import attrgetter

from ack_replay import require


SEQ_MASK = (1 << 32) - 1
MAX_STREAM = 1 << 31


@dataclass(frozen=True, slots=True)
class Packet:
    row: int
    low: int
    high: int
    seq: int
    ack: int
    length: int
    flags: str

    @property
    def clock(self):
        return [self.low, self.high]


class Direction:
    def __init__(self, packets, reverse, coverage_type):
        self.origin = origin(packets)
        peer_origin = origin(reverse)
        require(any("S" in packet.flags and packet.ack == self.origin for packet in reverse)
                or any("S" in packet.flags and packet.ack == peer_origin for packet in packets),
                "TCP SYNs do not attest a single connection")
        # The historical stream chooses the first observed packet for each byte.
        ordered = attrgetter("low", "high", "row")
        fragments = []
        self.by_row = {}
        for packet in sorted(packets, key=ordered):
            if packet.length:
                require(packet.seq >= 0 and "S" not in packet.flags, "unbound TX sequence")
                start = (packet.seq - self.origin) & SEQ_MASK
                end = start + packet.length
                require(end < MAX_STREAM, "TX exceeds sequence span")
                fragments.append((start, end, (packet.row, packet.row)))
                self.by_row[packet.row] = packet
        self.coverage = coverage_type(fragments)
        self.prefixes = []
        low = high = 0
        latest = other_high = None
        for token in self.coverage.first:
            if token is None:
                break
            packet = self.by_row[token[0]]
            low, high = max(low, packet.low), max(high, packet.high)
            if latest is None:
                latest = packet
            elif packet != latest:
                if packet.high > latest.high:
                    other_high = latest.high
                    latest = packet
                else:
                    other_high = max(other_high or 0, packet.high)
            # Only claim this event completed the prefix if every other
            # contributing packet is strictly earlier than its interval.
            unique = latest.clock == [low, high] and (other_high is None or other_high < latest.low)
            self.prefixes.append(([low, high], latest.row if unique else None))
        self.ack_ends = []
        self.acks = []
        for packet in sorted(reverse, key=ordered):
            if packet.ack < 0:
                continue
            end = (packet.ack - self.origin) & SEQ_MASK
            require(end < MAX_STREAM, "ACK exceeds sequence span")
            if self.ack_ends and end <= self.ack_ends[-1]:
                continue
            low = self.ack_ends[-1] if self.ack_ends else 0
            carrier = ((packet.seq - peer_origin) & SEQ_MASK) if packet.length else None
            require(carrier is None or carrier + packet.length < MAX_STREAM, "ACK carrier exceeds sequence span")
            self.acks.append({
                "packet_row": packet.row, "clock_ns": packet.clock, "ack_range": [low, end],
                "carrier_range": [carrier, carrier + packet.length] if carrier is not None else None,
            })
            self.ack_ends.append(end)

    def covering_ack(self, end):
        index = bisect_left(self.ack_ends, end)
        return self.acks[index] if index < len(self.acks) else None

    def tx(self, end):
        index = bisect_left(self.coverage.edges, end) - 1
        token = self.coverage.first[index] if 0 <= index < len(self.coverage.first) else None
        if token is None:
            return None
        terminal = token[0]
        prefix, event = self.prefixes[index] if index < len(self.prefixes) else (None, None)
        return {"terminal_packet_row": terminal, "terminal_clock_ns": self.by_row[terminal].clock,
                "prefix_clock_ns": prefix, "prefix_packet_row": event}

    def range_start(self, low, high):
        start = bisect_right(self.coverage.edges, low) - 1
        stop = bisect_left(self.coverage.edges, high)
        if not 0 <= start < stop <= len(self.coverage.first) or high > self.coverage.edges[-1]:
            return None
        tokens = self.coverage.first[start:stop]
        if any(token is None for token in tokens):
            return None
        packets = [self.by_row[token[0]] for token in tokens]
        return [min(packet.low for packet in packets), min(packet.high for packet in packets)]


def origin(packets):
    sequences = {packet.seq for packet in packets if "S" in packet.flags}
    require(len(sequences) == 1 and -1 not in sequences, "missing or ambiguous TCP SYN origin")
    return (sequences.pop() + 1) & SEQ_MASK


def packet_directions(path, transfers, coverage_type):
    pairs = set(transfers) | {pair[::-1] for pair in transfers}
    packets = defaultdict(list)
    with path.open(encoding="ascii") as source:
        require(next(source).split() == ["mono_lo_ns", "mono_hi_ns", "sport", "dport",
                                         "seq", "ack", "length", "flags"], "invalid projected TCP header")
        for index, row in enumerate(source, 1):
            low, high, sport, dport, seq, ack, length, flags = row.rstrip("\n").split("\t")
            pair = int(sport), int(dport)
            if pair in pairs:
                low, high, seq, ack, length = map(int, (low, high, seq, ack, length))
                require(0 <= low <= high <= low + 10_000 and 0 <= length
                        and -1 <= seq <= SEQ_MASK and -1 <= ack <= SEQ_MASK, "invalid projected TCP row")
                packets[pair].append(Packet(index, low, high, seq, ack, length, flags))
    return {pair: Direction(packets[pair], packets[pair[::-1]], coverage_type) for pair in pairs}
