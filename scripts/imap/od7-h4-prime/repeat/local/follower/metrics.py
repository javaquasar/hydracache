"""Bound two process clocks, decompose individual GETs and reconstruct service under load."""
from bisect import bisect_right
from collections import defaultdict
from itertools import accumulate
import sys
from anchor import LOCAL, require
sys.path.append(str(LOCAL / "busy_intervals"))
from gaps import Timeline
from flow import NS, HALF, evaluate


def present(*numbers):
    return all(v is not None for v in numbers)


def stages(r):
    # All timestamps in a difference come from the same process.
    out = {}
    for name, a, b in (
        ("dispatch_to_done", "dispatch", "done"), ("dispatch_to_begin", "dispatch", "begin"),
        ("begin_to_read_state", "begin", "read_state"), ("state_to_applied", "read_state", "applied"),
        ("applied_to_index_done", "applied", "index_done"), ("index_done_to_done", "index_done", "done"),
        ("state_to_done", "read_state", "done"), ("done_to_enqueued", "done", "enqueued"),
        ("enqueued_to_poll", "enqueued", "poll"), ("done_to_poll", "done", "poll"),
        ("begin_to_request_tx", "begin", "forward"), ("request_step_to_response_tx", "request_step", "answer"),
        ("request_tx_to_send_finished", "forward", "forward_finished"),
        ("request_tx_to_send_cancelled", "forward", "forward_cancelled"),
        ("state_to_response_step", "read_state", "answer_step")):
        if present(r.get(a), r.get(b)):
            out[name] = r[b] - r[a]
    for key in ("begin_lock", "begin_ready", "apply_lock", "request_step_lock",
                "request_step_work", "request_step_ready", "answer_step_lock",
                "answer_step_work", "answer_step_ready"):
        if r.get(key) is not None:
            out[key] = r[key]
    if "request_step_to_response_tx" in out and "begin_to_request_tx" in out:
        out["paired_unattributed"] = (out["begin_to_read_state"] - out["begin_to_request_tx"]
                                      - out["request_step_to_response_tx"])
    # The same-context ACK is a timing comparison, never a proof of which ACK won.
    heartbeats = [r["heartbeat_0"], r["heartbeat_1"]]
    replies = [r["ack_0"], r["ack_1"]]
    if present(*heartbeats, *replies):
        peer = str(replies.index(min(replies)))
        out["first_hb_to_first_ack"] = min(replies)-min(heartbeats)
        if r["slot"] == 2:
            out["first_ack_to_local_state"] = r["read_state"]-min(replies)
        elif r.get("answer") is not None:
            out["first_ack_to_response"] = r["answer"]-min(replies)
        if present(r["hb_return_"+peer], r["hb_step_"+peer]) and replies[0] != replies[1]:
            out["selected_heartbeat_round"] = min(replies)-r["heartbeat_"+peer]
            out["peer_step_to_ack_send"] = r["hb_return_"+peer]-r["hb_step_"+peer]
            out["outside_peer_turn"] = out["selected_heartbeat_round"]-out["peer_step_to_ack_send"]
    return out


class Occupied:
    """Integral of a disjoint list of service intervals on the server clock."""
    def __init__(self, rows, begin, end):
        self.x = [r[begin] for r in rows]
        self.y = [r[end] for r in rows]
        require(all(a <= b for a, b in zip(self.x, self.y))
                and all(a <= b for a, b in zip(self.y, self.x[1:])), "overlapping service")
        self.acc = list(accumulate((b-a for a, b in zip(self.x, self.y)), initial=0))

    def integral(self, t):
        n = bisect_right(self.y, t)
        return self.acc[n] + (max(0, t-self.x[n]) if n < len(self.x) else 0)

    def in_window(self, a, b):
        return max(0, self.integral(b)-self.integral(a))


def offsets(calls, work, bound):
    """Server minus SDK, conditional on equal clock rates. No ID inference from sorted marginals."""
    require(len(calls) == len(work) and work, "slot population")
    start = [c.get("request", c["start"]) for c in calls]
    finish = [c.get("decoded", c["reply"]) for c in calls]
    if bound:
        by_id = {v["id"]: v for v in work}
        require(len(by_id) == len(calls) and set(by_id) == {c["id"] for c in calls}, "incomplete mapping")
        matched = [by_id[c["id"]] for c in calls]
        dispatch, poll = [v["dispatch"] for v in matched], [v["poll"] for v in matched]
    else:
        require(all(v["id"] is None for v in work), "mixed binding")
        start.sort()
        finish.sort()
        dispatch, poll = sorted(v["dispatch"] for v in work), sorted(v["poll"] for v in work)
    lo = max(t-u for t, u in zip(poll, finish, strict=True))
    hi = min(t-u for t, u in zip(dispatch, start, strict=True))
    require(lo <= hi, "no feasible equal-rate clock offset")
    return lo, hi


class Slot:
    def __init__(self, calls, work, bound):
        self.timeline = Timeline([(c["id"], c["start"], c["reply"]) for c in calls])
        self.rows = work
        if work:
            self.lo, self.hi = offsets(calls, work, bound)
            self.busy = Occupied(work, "dispatch", "done")
            self.read = Occupied(work, "begin", "read_state")
            self.poll = sorted(v["poll"] for v in work)
            self.mapping = {r["id"]: r for r in work} if bound else {}

    def service(self, a, b):
        lo, hi = self.lo, self.hi
        ret = dict(offset_lo=lo, offset_hi=hi)
        for tag, spans in (("dispatch", self.busy), ("read", self.read)):
            ret[tag+"_min"] = spans.in_window(a+hi, b+lo)
            ret[tag+"_max"] = min(b-a, spans.in_window(a+lo, b+hi))
        for tag, stamps in (("done", self.busy.y), ("poll", self.poll)):
            ret[tag+"_min"] = max(0, bisect_right(stamps, b+lo)-bisect_right(stamps, a+hi))
            ret[tag+"_max"] = bisect_right(stamps, b+hi)-bisect_right(stamps, a+lo)
        return ret

    def window(self, a, b):
        values = evaluate(self.timeline.window(a, b), b-a)
        result = {k: values[k] for k in ("starts", "replies", "pending_L", "pending_R", "peak", "busy_ns",
                                        "top1_ns", "top5_ns", "growth", "raw_deficit", "robust1", "robust5")}
        result.update(a_ns=a, b_ns=b)
        if self.rows:
            result.update(self.service(a, b))
        return result

    def rank(self, c):
        start, end = c["start"], c["reply"]
        out = dict(id=c["id"], slot=c["slot"], latency_ns=end-c["schedule"], sdk_ns=end-start,
                   start=start, reply=end, before_sdk=start-c["schedule"],
                   older=bisect_right(self.timeline.starts, start-1)-bisect_right(self.timeline.replies, start))
        if not self.rows or not self.mapping:
            return out
        r = self.mapping[c["id"]]
        out.update(stages(r))
        out.update(generation=r["generation"], correlation=r["correlation"], context=r["context"])
        pre_lo = r["dispatch"] - (start+self.hi)
        post_lo = end+self.lo - r["poll"]
        require(pre_lo >= 0 and post_lo >= 0 and
                pre_lo+post_lo+r["poll"]-r["dispatch"]+self.hi-self.lo == end-start,
                "client and server intervals disagree")
        out.update(pre_min=pre_lo, pre_max=pre_lo+self.hi-self.lo,
                   post_min=post_lo, post_max=post_lo+self.hi-self.lo)
        for name, utc in (("previous_service", self.busy), ("previous_read", self.read)):
            out[name+"_min"] = utc.in_window(start+self.hi, r["dispatch"])
            out[name+"_max"] = utc.in_window(start+self.lo, r["dispatch"])
        if "request" in c:
            out.update(request_to_decode=c["decoded"]-c["request"],
                       pre_request=c["request"]-start, post_decode=end-c["decoded"])
        return out


def windows(end, elapsed, stopped):
    yield "first", 0, NS
    for a in range(0, end, HALF):
        yield ("full" if end-a >= HALF else "partial"), a, min(a+HALF, end)
    for a in range(0, NS, NS//10):
        yield "short", a, a+NS//10
    if elapsed > end:
        yield "drain", end, elapsed
    if stopped:
        for label, stop in (("ticket", 2326520762), ("release", 2326521167)):
            yield label+"_last_half", stop-HALF, stop
            yield label+"_issue", 0, stop
            yield label+"_drain", stop, elapsed
