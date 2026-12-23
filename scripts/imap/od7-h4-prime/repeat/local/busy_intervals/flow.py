"""Queue-time diagnostics using elapsed nanoseconds of one SDK phase only."""
from bisect import bisect_left, bisect_right

NS = 1_000_000_000
HALF = NS // 2
THRESHOLDS = (5, 10, 20)


def check(ok, reason):
    if not ok:
        raise ValueError(reason)


def ratio(n, t):
    return n / t if t else None


def rate(n, t):
    return ratio(NS * n, t)


def evaluate(w, duration):
    """Integer comparisons avoid rounding an exactly adequate rate into a deficit."""
    s, n, busy = w["starts"], w["replies"], w["busy_ns"]
    first = busy - w["top1_ns"]
    five = busy - w["top5_ns"]
    adjusted = n - w["removed_replies"]
    check(0 <= five <= first <= busy <= duration and 0 <= adjusted <= n, "invalid gap totals")
    check(w["pending_L"] + s - n == w["pending_R"], "unbalanced SDK calls")
    check(w["area_intersection_ns"] == w["area_ns"], "queue area mismatch")
    check(w["one_ns"] + w["multi_ns"] == busy and busy + w["idle_ns"] == duration, "exposure")
    check(w["after_hz"] == rate(adjusted, first) and w["rate_hz"] == rate(n, busy), "rate arithmetic")
    deficit = s > n and n * duration < s * busy
    enough = 2*first >= duration
    robust = deficit and enough and n * duration < s * first
    robust_five = deficit and 2*five >= duration and n * duration < s * five
    sensitive = deficit and enough and adjusted * duration >= s * first
    if not s:
        mode = "draining" if n else "no_arrivals"
    elif n > s:
        mode = "recovery"
    elif n == s:
        mode = "balanced"
    elif not deficit:
        mode = "growth_with_spare_busy_rate"
    elif not enough:
        mode = "short_exposure"
    elif robust:
        mode = "below_even_upper"
    elif sensitive:
        mode = "one_gap_sensitive"
    else:
        mode = "boundary_dependent"
    return dict(w, mode=mode, starts_hz=rate(s, duration), adjusted_busy_ns=first,
                adjusted_replies=adjusted, upper1_hz=rate(n, first), upper5_hz=rate(n, five),
                share1=ratio(w["top1_ns"], busy), share5=ratio(w["top5_ns"], busy),
                raw_deficit=deficit, robust1=robust, robust5=robust_five,
                sensitive=sensitive, growth=s-n)


def interiors(points, a, b):
    """Count events strictly inside the overlap, excluding both endpoints."""
    return bisect_left(points, b) - bisect_right(points, a) if b > a else 0


def intersect(a, b):
    """Positive intersections of disjoint ordered lists of half-open intervals."""
    i = j = 0
    while i < len(a) and j < len(b):
        l, r = a[i]
        u, v = b[j]
        if max(l, u) < min(r, v):
            yield max(l, u), min(r, v)
        i += r <= v
        j += v <= r


def long_exposure(line, a, b, slot):
    """Exploratory bound, removing all pre-clipping long gaps and retaining all replies."""
    result = {}
    i = bisect_right(line.gaps, a, key=lambda gap: gap[1])
    j = bisect_left(line.gaps, b, lo=i, key=lambda gap: gap[0])
    selected = [(r-l, min(b,r)-max(a,l)) for l,r in line.gaps[i:j] if r-l >= 5_000_000]
    for ms in THRESHOLDS:
        pieces = [dt for size,dt in selected if size >= ms*1_000_000]
        total = sum(pieces)
        rest = slot["busy_ns"] - total
        check(0 <= total <= slot["busy_ns"], "invalid long gap exposure")
        sufficient = rest*2 >= b-a
        result[str(ms)] = dict(pieces=len(pieces), long_ns=total, rest_ns=rest,
                               upper_hz=rate(slot["replies"], rest), enough=sufficient,
                               below=slot["raw_deficit"] and sufficient and
                               slot["replies"]*(b-a) < slot["starts"]*rest)
    return result


def common_pauses(lines):
    """Compute full simultaneous pauses before slicing, once per phase and threshold."""
    leader = lines[2]
    result = {}
    for ms in THRESHOLDS:
        sets = [[(l, r) for l, r in x.gaps if r - l >= ms * 1_000_000] for x in lines]
        both = list(intersect(sets[0], sets[1]))
        overlaps = []
        for l, r in both:
            busy = leader.window(l, r)["busy_ns"]
            triple = list(intersect([(l, r)], sets[2]))
            overlaps.append(dict(left_ns=l, right_ns=r, length_ns=r-l, leader_busy_ns=busy,
                                 leader_interior_replies=interiors(leader.replies, l, r),
                                 triple_ns=sum(b-a for a, b in triple)))
        result[str(ms)] = dict(gap_counts=[len(s) for s in sets],
                               long_ns=[sum(b-a for a, b in s) for s in sets],
                               intervals=overlaps)
    return result


def shared_window(lines, pauses, a, b):
    leader = lines[2]
    out = {}
    for key, group in pauses.items():
        limit = int(key)*1_000_000
        coincident = leader_busy = active = leader_replies = longest = pieces = 0
        three = 0
        for e in group["intervals"]:
            l, r = max(e["left_ns"], a), min(e["right_ns"], b)
            if r <= l:
                continue
            pieces += 1
            coincident += r-l
            longest = max(longest, r-l)
            count = interiors(leader.replies, l, r)
            leader_replies += count
            active += count > 0
            if (l, r) == (e["left_ns"], e["right_ns"]):
                leader_busy += e["leader_busy_ns"]
                three += e["triple_ns"]
            else:
                leader_busy += leader.window(l, r)["busy_ns"]
                three += sum(max(0, min(r, y)-max(l, x)) for x, y in leader.gaps if y-x >= limit)
        check(three <= leader_busy <= coincident <= b-a, "bad simultaneous exposure")
        out[key] = dict(pieces=pieces, coincident_ns=coincident, longest_ns=longest,
                        leader_busy_ns=leader_busy, leader_replies=leader_replies,
                        pieces_with_leader_reply=active, three_ns=three)
    return out


def runs(windows, slot, field):
    """Maximal runs of at least two consecutive complete 500 ms issue bins."""
    seq, groups = [], []
    for item in windows + [None]:
        match = (item is not None and item["kind"] == "regular" and item["b_ns"]-item["a_ns"] == HALF
                 and item["slots"][slot][field])
        if match and (not seq or seq[-1]["b_ns"] == item["a_ns"]):
            seq.append(item)
            continue
        if len(seq) >= 2:
            samples = [v["slots"][slot] for v in seq]
            groups.append(dict(slot=slot, a_ns=seq[0]["a_ns"], b_ns=seq[-1]["b_ns"],
                               windows=len(seq), starts=sum(v["starts"] for v in samples),
                               replies=sum(v["replies"] for v in samples),
                               pending_L=samples[0]["pending_L"], pending_R=samples[-1]["pending_R"]))
        seq = [item] if match else []
    return groups


def rank_exposure(lines, row, end):
    """How much of this same call actually overlaps one or more reply-free pieces?"""
    slot, sdk = row["owner_slot"], row["primary"]
    a, b = sdk["start_ns"], sdk["reply_ns"]
    line = lines[slot]
    local = line.window(a, b)
    check(local["busy_ns"] == b-a and b>a, "rank cannot have idle time")
    count = interiors(line.replies, a, b)
    return dict(id=row["id"], slot=slot, a_ns=a, b_ns=b, latency_ns=b-row["scheduled_ns"],
                before_sdk_ns=a-row["scheduled_ns"], sdk_duration_ns=b-a, interior_replies=count,
                max_gap_ns=local["top1_ns"], five_ns=local["top5_ns"],
                share1=local["top1_ns"]/(b-a), share5=local["top5_ns"]/(b-a),
                start_after_second=a>NS, late=b>NS, drained=b>end,
                longest=local["top5"][0], leader_inside_max=interiors(
                    lines[2].replies, local["top5"][0]["left_ns"], local["top5"][0]["right_ns"]))
