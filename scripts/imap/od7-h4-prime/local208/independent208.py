"""Recompute the §208 synthetic ranks and read budgets independently."""

from collections import Counter


RTTS = (200, 500, 1000)
ROUTES = ("owner", "non_owner")
KEYS = tuple(
    f"{size}-{point}" for size in (128, 4096) for point in ("inflight_1", "util_50", "util_80")
)


def _require(condition, label):
    if not condition:
        raise ValueError(label)


def _int(value, minimum=1):
    return type(value) is int and value >= minimum


def _same_ids(row, binding, label):
    actual = row["binding"]
    _require(
        actual.keys() == binding.keys()
        and all(type(actual[k]) is type(v) and actual[k] == v for k, v in binding.items()),
        label,
    )


def _p99(histogram, population, label):
    _require(sum(histogram.values()) == population, label + " population")
    target = (population * 99 + 99) // 100
    for latency, count in sorted(histogram.items()):
        target -= count
        if target <= 0:
            return latency
    raise ValueError(label + " rank")


def _local(row, binding, key, paired_ids):
    _same_ids(row, binding, "D1 binding")
    _require(row["cell"] == key, "D1 cell")
    for stage in ("aa", "ab"):
        _require([p["order"] for p in row["pairs"][stage]] ==
                 [["b", "a"], ["a", "b"]] * 3, "D1 seed order")
    pairs = row["pairs"]["ab"]
    _require(len(pairs) == 6, "D1 A/B count")
    histogram = Counter()
    for index, pair in enumerate(pairs, start=1):
        arm = pair["arms"]["b"]
        _require(type(pair["index"]) is int and pair["index"] == index
                 and arm["role"] == "static" and arm["outcome"] == "validated"
                 and arm["warmup"] == 4000, "D1 candidate arm")
        _require(arm["run_id"] not in paired_ids, "D1 reused run")
        paired_ids.add(arm["run_id"])
        position = 0
        for first, end, latency in arm["spans"]:
            _require(_int(first, 0) and first == position and _int(end, first + 1)
                     and end <= 25000 and _int(latency), "D1 candidate ID span")
            histogram[latency] += end - first
            position = end
        _require(position == 25000, "D1 candidate ID count")
    value = _p99(histogram, 150000, "D1")
    _require(type(row["p99_ns"]) is int and row["p99_ns"] == value, "D1 claimed p99")
    _require(type(row["rank"]) is int and row["rank"] == 148500, "D1 claimed rank")
    return value


def _window_p99(phase):
    histogram = Counter()
    directions = phase["buckets"]
    _require(len(directions) == 6, "R9 direction count")
    for buckets in directions:
        direction_n = 0
        for latency, amount in buckets:
            _require(_int(latency) and latency <= 100_000_000 and _int(amount),
                     "R9 bucket")
            direction_n += amount
            histogram[latency] += amount
        _require(sum(n for t, n in buckets if t > 15_000_000) <= 1, "R9 direction busy")
        _require(direction_n == 1667, "R9 samples per direction")
    return _p99(histogram, 10002, "R9")


def _rtt_values(row, binding):
    _same_ids(row, binding, "R9 group binding")
    values = {}
    next_run = 1
    valid_from, expires = row["valid_from_ns"], row["expires_ns"]
    _require(_int(valid_from, 0) and _int(expires, valid_from + 1), "R9 lifetime")
    previous_drain = valid_from
    _require(set(row["ladders"]) == {"128", "4096", "write-128"}, "ladder set")
    intervals = sorted((step["start_ns"], step["end_ns"]) for ladder in row["ladders"].values()
                       for step in ladder["levels"])
    for first, last in intervals:
        _require(previous_drain <= first < last, "ladder overlap")
        previous_drain = last
    for window in row["windows"]:
        _same_ids(window, binding, "R9 window binding")
        label = window["label"]
        phases = window["phases"]
        _require(label not in values and len(phases) == 3, "R9 window inventory")
        start, end, drain = (window[field] for field in ("start_ns", "end_ns", "drained_ns"))
        _require(_int(start, previous_drain) and _int(end, start + 1)
                 and _int(drain, end) and drain < expires, "R9 drain or expiry")
        previous_drain = drain
        ladder_end = window["ladder_end_ns"]
        _require(ladder_end is None or (_int(ladder_end) and ladder_end <= start),
                 "R9 ladder precedes window")
        previous_end = start
        for phase, stage, per_direction in zip(
            phases, ("preflight", "warmup", "measurement"), (1, 2, 1667)
        ):
            _require(type(phase["run"]) is int and phase["run"] == next_run and next_run <= 32,
                     "R9 phase capacity or sequence")
            _require(phase["stopped"] is None, "R9 stopped phase")
            _require(phase["stage"] == stage and phase["loaded"] is (label != "idle"),
                     "R9 phase stage or mode")
            _require(phase["counts"] == [per_direction] * 6, "R9 phase sample counts")
            first, last = phase["start_ns"], phase["end_ns"]
            _require(_int(first, previous_end) and _int(last, first + 1) and last <= end,
                     "R9 phase time")
            previous_end = last
            next_run += 1
        _require(phases[0]["start_ns"] == start and previous_end == end
                 and end - phases[-1]["start_ns"] == 30_000_000_000, "R9 window duration")
        if label != "idle":
            _require(phases[-1]["start_ns"] == window["background"]["start_ns"] + 2000000000,
                     "R9 background warmup")
        if label == "write-128-util_50":
            _require((window["operation"], window["route"], window["size"], window["point"]) ==
                     ("write", "owner", 128, "util_50"), "R9 canonical profile")
        elif label.startswith("read-"):
            size, point = label[5:].split("-", maxsplit=1)
            _require((window["operation"], window["route"], window["size"], window["point"]) ==
                     ("read", binding["route"], int(size), point), "R9 read profile")
        elif label == "idle":
            _require(window["operation"] == "idle" and window["background"] is None,
                     "R9 idle profile")
        values[label] = _window_p99(phases[2])
    required = {"idle", "write-128-util_50"} | {"read-" + key for key in KEYS}
    _require(required <= set(values) and all(label in required or label.startswith("cost-")
                                             for label in values), "R9 labels")
    _require(values["idle"] >= 900 * binding["rtt_us"], "R9 idle RTT floor")
    return values


def _audit(bundle):
    _require(bundle["schema"] == "od7-group-model-v2", "campaign schema")
    passport = bundle["passport"]
    scope = passport["scope"]
    _require(scope in ("pilot", "reads"), "campaign scope")
    scenarios = bundle["scenarios"]
    expected_rtts = (200,) if scope == "pilot" else RTTS
    rtts = [scenario["rtt_us"] for scenario in scenarios]
    _require(all(type(rtt) is int for rtt in rtts) and sorted(rtts) == list(expected_rtts),
             "campaign RTT inventory")
    results = []
    seen_groups = set()
    seen_registrations = set()
    bound_groups = []
    paired_ids = set()
    for scenario in scenarios:
        rtt = scenario["rtt_us"]
        groups = scenario["groups"]
        routes = [group["binding"]["route"] for group in groups]
        expected_routes = ("owner",) if scope == "pilot" else ROUTES
        _require(set(routes) == set(expected_routes) and len(routes) == len(expected_routes),
                 "campaign route inventory")
        for group in groups:
            binding = group["binding"]
            bound_groups.append(binding)
            route = binding["route"]
            _require(type(binding["rtt_us"]) is int and binding["rtt_us"] == rtt,
                     "group RTT")
            _require(binding["group"] not in seen_groups, "duplicate group")
            _require(binding["registration"] not in seen_registrations, "duplicate registration")
            seen_groups.add(binding["group"])
            seen_registrations.add(binding["registration"])
            for identity in ("campaign", "build", "host"):
                _require(binding[identity] == passport[identity], f"passport {identity}")
            values = _rtt_values(group["r9"], binding)
            cells = group["cells"]
            _require(len(cells) == len(KEYS) and {cell["key"] for cell in cells} == set(KEYS),
                     "group cell inventory")
            calibrations = {}
            for cell in cells:
                key = cell["key"]
                size = key.split("-")[0]
                cal = cell["d1"]["calibration"]
                triple = cal["rates"]
                _require(calibrations.setdefault(size, triple) == triple and len(triple) == 3,
                         "B74 calibration differs by load")
                _require(sorted(r["ops_s"] for r in triple)[1] == cal["saturation_ops_s"],
                         "B74 median")
                local = _local(cell["d1"], binding, key, paired_ids)
                get = cell["get_ns"]
                _require(_int(get), "GET p99")
                idle = values["idle"]
                budget = local + (2 if route == "owner" else 3) * idle + 300_000
                results.append(dict(rtt_us=rtt, route=route, key=key, local_ns=local,
                                    idle_ns=idle, loaded_ns=values["read-" + key], get_ns=get,
                                    budget_ns=budget, margin_ns=budget - get))
    _require(bound_groups == passport["groups"], "passport group inventory")
    return results


def audit(bundle):
    """Return read budgets computed from compact synthetic sample populations."""
    try:
        return _audit(bundle)
    except (AttributeError, IndexError, KeyError, TypeError) as error:
        raise ValueError(f"malformed independent input: {error}") from error
