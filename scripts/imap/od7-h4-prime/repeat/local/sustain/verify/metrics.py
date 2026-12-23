"""Independent offline counters for archived workload phases."""
from bisect import bisect_left, bisect_right
from collections import Counter

HALF = 500_000_000
PREFIXES = (250_000_000, 500_000_000, 900_000_000)
PERIODS = ("warmup", "measurement")
CPU_KEYS = ("generator", "member0", "member1", "member2")


def require(ok, label):
    if not ok:
        raise ValueError(label)


def p99(values):
    require(values, "missing rank population")
    return sorted(values)[(len(values)*99 + 99)//100 - 1]


def cpu_pair(a, b):
    return dict(a=a, b=b, margin_ticks=6*a-5*b-352,
                admits_observed=a > 32 and 5*b <= 6*a-352, admits_equal=a >= 352)


def tick_fields(window, identities):
    samples = window["resources"]
    anchor = window["clock"]["start_mono_ns"]
    end = anchor + window["window_end_ns"]
    phases = {}
    for boundary in ("before", "window_end", "after"):
        phases[boundary] = {}
        for reading in samples[boundary]:
            p = reading["process"]
            role, slot = p["role"], p["slot"]
            require((role, slot) in (("generator", None), ("member", 0), ("member", 1), ("member", 2)), "CPU role")
            key = role if slot is None else f"{role}{slot}"
            usage = reading["usage"]["Ok"]
            span = (reading["read_begin_mono_ns"], reading["read_end_mono_ns"])
            identity = (p["pid"], usage["start_ticks"])
            require(key not in phases[boundary] and identities.setdefault(key, identity) == identity and
                    span[0] <= span[1], "repeated or inconsistent CPU sample")
            counters = (usage["user_ticks"], usage["system_ticks"])
            require(all(type(v) is int and v >= 0 for v in counters), "CPU counters")
            phases[boundary][key] = counters, span
        require(set(phases[boundary]) == set(CPU_KEYS), "CPU population")
    rows = {}
    for key in CPU_KEYS:
        (a, before), (b, issue), (c, after) = (sample[key] for sample in phases.values())
        require(before[1] <= anchor <= end <= issue[0] and issue[1] <= after[0], "CPU clock")
        require(all(x <= y <= z for x,y,z in zip(a,b,c)), "regressing CPU")
        rows[key] = dict(issue_ticks=sum(b)-sum(a), drain_ticks=sum(c)-sum(b),
                         before_begin_offset_ns=before[0]-anchor, before_end_offset_ns=before[1]-anchor,
                         issue_begin_offset_ns=issue[0]-end, issue_end_offset_ns=issue[1]-end,
                         after_begin_offset_ns=after[0]-end, after_end_offset_ns=after[1]-end)
    return rows


def indexed(rows):
    by_id = {row["id"]: row for row in rows}
    require(len(by_id) == len(rows), "duplicate ID")
    return by_id


def calls(window):
    phase = window["phase"]
    end = window["window_end_ns"]
    attempts = indexed(phase["attempts"])
    releases = indexed(window["releases"])
    reaps = indexed(window["reaps"])
    require(set(releases) == set(attempts), "attempt and release coverage")
    require(sorted(attempts) == list(range(len(attempts))), "ID prefix")
    by_slot = [[], [], []]
    chronology = []
    errors = []
    for ident, op in attempts.items():
        release = releases[ident]["sequence"]
        if op["issue"] or op["primary"]["issue"]:
            errors.append((ident, op["issue"] or op["primary"]["issue"]))
        if op["permit_ns"] is None:
            require(ident not in reaps and op["primary"]["start_ns"] is None and op["issue"], "refusal lifecycle")
            chronology.append((release, "refuse", ident, op["released_ns"]))
            continue
        slot, permit, worker = op["owner_slot"], op["permit_ns"], op["worker_start_ns"]
        start, reply = op["primary"]["start_ns"], op["primary"]["reply_ns"]
        done, reap = op["done_ns"], reaps[ident]
        require(slot in range(3) and slot == op["endpoint_slot"] and
                0 <= op["scheduled_ns"] <= op["released_ns"] <= permit <= worker <= start <= reply <= done <= reap["reaped_ns"],
                "GET clock or route")
        require(not op["issue"] and not op["primary"]["issue"], "admitted request with non-success")
        chronology.extend([(release, "permit", ident, permit), (reap["sequence"], "reap", ident, reap["reaped_ns"])])
        by_slot[slot].append((permit, start, reply, reap["reaped_ns"], op["scheduled_ns"], worker, done))
    require(sum(map(len, by_slot)) == len(reaps), "unexpected reap")
    peak, held, cap_stop, end_depth = 0, set(), None, 0
    last_time = 0
    for index, (seq, event, ident, stamp) in enumerate(sorted(chronology)):
        require(index == seq and last_time <= stamp, "coordinator clock or ordering")
        last_time = stamp
        if event == "permit":
            held.add(ident)
        elif event == "reap":
            held.remove(ident)
        else:
            require(cap_stop is None and len(held) == 1024, "refusal without exhausted capacity")
            cap_stop = ident
        peak = max(len(held), peak)
        if stamp <= end:
            end_depth = len(held)
    require(not held and peak == phase["peak_active"] and end_depth == window["active_at_window_end"],
            "queue peak, issue boundary, or drain")
    require((min(ident for ident,error in errors) if errors else None) == phase["first_failure_id"],
            "failure ID")
    require(not window["passed"] or (not errors and len(attempts) == phase["planned"]), "short completed phase")
    return by_slot, dict(
        attempted=len(attempts), planned=phase["planned"], unissued=phase["planned"]-len(attempts),
        admitted=len(reaps), sdk_started=sum(len(r) for r in by_slot), successful=sum(len(r) for r in by_slot),
        replied_in_issue=sum(row[2] <= end for group in by_slot for row in group),
        reaped_in_issue=sum(row[3] <= end for group in by_slot for row in group),
        active_at_end_issue=end_depth, peak=peak, headroom=1024-peak, stop_id=cap_stop,
        drain_end_ns=max((v["reaped_ns"] for v in reaps.values()),default=end),
        refused=len(attempts)-len(reaps))


class Slot:
    """Track four lifecycle boundary streams and reply-separated busy spans."""
    def __init__(self, rows):
        self.columns = [sorted(row[i] for row in rows) for i in (0,5,1,2,6,3)]
        changes = Counter(self.columns[2])
        replies = Counter(self.columns[3])
        points = sorted(changes.keys() | replies.keys())
        self.gaps = []
        self.queue = [0]
        last, depth = 0, 0
        for stamp in points:
            following = depth + changes[stamp] - replies[stamp]
            require(following >= 0, "negative SDK occupancy")
            if depth and (replies[stamp] or not following):
                if stamp > last:
                    self.gaps.append((last, stamp))
            if following and (not depth or replies[stamp]):
                last = stamp
            depth = following
            self.queue.append(depth)
        require(not depth, "open SDK demand")
        self.starts = [a for a,b in self.gaps]
        self.ends = [b for a,b in self.gaps]
        self.events = points

    def window(self, a, b):
        require(0 <= a < b, "invalid window")
        left = [bisect_right(v, a) if a else 0 for v in self.columns]
        right = [bisect_right(v, b) for v in self.columns]
        admits, workers, starts, replies, dones, reaps = (q-p for p,q in zip(left,right))
        pieces = [(min(y,b)-max(x,a),max(x,a),min(y,b),x,y)
                  for x,y in self.gaps[bisect_right(self.ends,a):bisect_left(self.starts,b)]]
        busy = sum(q[0] for q in pieces)
        best = min(pieces,key=lambda x:(-x[0],x[1]),default=(0,None,None,None,None))
        longest, gap_l, gap_r, gap_full_l, gap_full_r = best
        reduced = busy-longest
        pending_l,pending_r = left[2]-left[3],right[2]-right[3]
        counters = ("before_worker","before_sdk","waiting_sdk","before_done","before_reap")
        wait_edges = {f"{name}_{suffix}": counts[i]-counts[i+1]
                      for suffix,counts in (("left",left),("right",right)) for i,name in enumerate(counters)}
        lo,hi = bisect_right(self.events,a),bisect_left(self.events,b)
        cut_edges = [a,*self.events[lo:hi],b]
        spans = list(zip(cut_edges,cut_edges[1:],self.queue[lo:hi+1]))
        multi = sum(r-l for l,r,depth in spans if depth>=2)
        peak = max(depth for l,r,depth in spans)
        area = sum((r-l)*depth for l,r,depth in spans)
        require(busy==sum(r-l for l,r,depth in spans if depth>0), "busy-time decomposition")
        enough = 2*reduced>=b-a
        raw_deficit = starts>replies and replies*(b-a)<starts*busy
        robust = raw_deficit and enough and replies*(b-a)<starts*reduced
        removed = sum(bisect_right(self.columns[3],t)-bisect_left(self.columns[3],t)
                      for t in (gap_l,gap_r) if t is not None and (a<t<=b or t==a==0))
        mode = ("draining" if replies else "no_arrivals") if not starts else (
            "recovery" if replies>starts else "balanced" if replies==starts else
            "growth_with_spare_busy_rate" if not raw_deficit else "short_exposure" if not enough else
            "below_even_upper" if robust else "one_gap_sensitive" if (replies-removed)*(b-a)>=starts*reduced else
            "boundary_dependent")
        require(0 <= longest <= busy <= b-a and pending_l+starts-replies==pending_r, "window census")
        return dict(admits=admits,workers=workers,starts=starts,replies=replies,dones=dones,reaps=reaps,
                    pending_sdk_left=pending_l,pending_sdk_right=pending_r,
                    held_left=left[0]-left[-1],held_right=right[0]-right[-1],**wait_edges,
                    busy_ns=busy,busy_multi_ns=multi,busy_area_ns=area,peak_sdk=peak,max_gap_ns=longest,
                    longest_gap_left_ns=gap_l,longest_gap_right_ns=gap_r,
                    longest_gap_left_censored=(gap_l!=gap_full_l if longest else None),
                    longest_gap_right_censored=(gap_r!=gap_full_r if longest else None), adjusted_busy_ns=reduced,
                    robust_deficit=int(robust),raw_deficit=int(raw_deficit),classification=mode)
