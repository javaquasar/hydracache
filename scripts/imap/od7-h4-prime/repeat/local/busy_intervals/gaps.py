"""SDK demand and gaps between replies for one slot in one archived phase."""

from bisect import bisect_left, bisect_right
from collections import Counter
from heapq import nsmallest
from itertools import accumulate
from operator import itemgetter


NANOSECONDS = 1_000_000_000


class Timeline:
    """Reconstruct demand on the phase clock from unordered (ID, start, reply) records."""

    def __init__(self, calls: list[tuple[int, int, int]]):
        starts, replies, ids = Counter(), Counter(), set()
        for ident, start, reply in calls:
            if type(ident) is not int or ident < 0 or ident in ids:
                raise ValueError(f"invalid or duplicate call ID: {ident!r}")
            if type(start) is not int or type(reply) is not int or not 0 <= start <= reply:
                raise ValueError(f"invalid SDK timestamps for call ID {ident}")
            ids.add(ident)
            starts[start] += 1
            replies[reply] += 1

        self.starts = sorted(starts.elements())
        self.replies = sorted(replies.elements())
        self._start_sum = list(accumulate(self.starts, initial=0))
        self._reply_sum = list(accumulate(self.replies, initial=0))
        self._times = sorted(starts.keys() | replies.keys())
        self._pending: list[int] = []
        self.gaps: list[tuple[int, int]] = []

        pending = gap_start = 0
        for time in self._times:
            ended = replies[time]
            if pending and ended:
                self.gaps.append((gap_start, time))
            depth = pending + starts[time] - ended
            if depth and (not pending or ended):
                gap_start = time
            self._pending.append(depth)
            pending = depth

    def window(self, a: int, b: int) -> dict:
        """Count events in (a,b], including zero when a=0, and demand in [a,b).

        Pending is measured after all events at each edge, except that pending_L
        is zero at the phase origin. Peak uses the demand interval only.
        """
        if type(a) is not int or type(b) is not int or not 0 <= a < b:
            raise ValueError("window must have integer bounds with 0 <= a < b")

        starts_a, starts_b = bisect_right(self.starts, a), bisect_right(self.starts, b)
        replies_a, replies_b = bisect_right(self.replies, a), bisect_right(self.replies, b)
        starts = starts_b - starts_a if a else starts_b
        replies = replies_b - replies_a if a else replies_b
        pending_left = starts_a - replies_a if a else 0
        pending_right = starts_b - replies_b

        first_event = bisect_right(self._times, a)
        stop_event = bisect_left(self._times, b, lo=first_event)
        pending = self._pending[first_event - 1] if first_event else 0
        previous, peak, area_ns = a, pending, 0
        occupancy = [0, 0, 0]
        for index in range(first_event, stop_event):
            time = self._times[index]
            elapsed = time - previous
            occupancy[min(pending, 2)] += elapsed
            area_ns += elapsed * pending
            pending = self._pending[index]
            peak = max(peak, pending)
            previous = time
        occupancy[min(pending, 2)] += b - previous
        area_ns += (b - previous) * pending
        idle_ns, one_ns, multi_ns = occupancy
        busy_ns = one_ns + multi_ns

        # Sum the clipped call lengths independently of the sweep. The total
        # through t is sum(max(t-start, 0) - max(t-reply, 0)) over calls.
        through_a = a * (starts_a - replies_a) - self._start_sum[starts_a] + self._reply_sum[replies_a]
        through_b = b * (starts_b - replies_b) - self._start_sum[starts_b] + self._reply_sum[replies_b]
        area_intersection_ns = through_b - through_a
        if area_ns != area_intersection_ns:
            raise ValueError(f"SDK demand area mismatch in [{a}, {b})")

        first_gap = bisect_right(self.gaps, a, key=itemgetter(1))
        stop_gap = bisect_left(self.gaps, b, lo=first_gap, key=itemgetter(0))
        candidates = ((max(a, left), min(b, right), left, right)
                      for left, right in self.gaps[first_gap:stop_gap])
        largest = nsmallest(5, candidates, key=lambda gap: (gap[0] - gap[1], gap[0]))
        top5 = [dict(full_left_ns=full_left, full_right_ns=full_right, left_ns=left, right_ns=right,
                     duration_ns=right - left, left_censored=left > full_left,
                     right_censored=right < full_right)
                for left, right, full_left, full_right in largest]

        top1_ns = removed_replies = 0
        if largest:
            left, right, _, _ = largest[0]
            top1_ns = right - left
            removed_replies = sum(bisect_right(self.replies, t) - bisect_left(self.replies, t)
                                  for t in (left, right) if a < t <= b or t == a == 0)
        after_ns = busy_ns - top1_ns
        return dict(starts=starts, replies=replies, pending_L=pending_left, pending_R=pending_right,
                    peak=peak, idle_ns=idle_ns, one_ns=one_ns, multi_ns=multi_ns, busy_ns=busy_ns,
                    area_ns=area_ns, area_intersection_ns=area_intersection_ns,
                    gap_count=stop_gap - first_gap, top1_ns=top1_ns,
                    top5_ns=sum(gap["duration_ns"] for gap in top5), top5=top5,
                    rate_hz=replies * NANOSECONDS / busy_ns if busy_ns else None,
                    removed_replies=removed_replies,
                    after_hz=(replies - removed_replies) * NANOSECONDS / after_ns if after_ns else None)
