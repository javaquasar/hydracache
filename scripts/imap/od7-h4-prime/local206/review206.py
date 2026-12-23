"""Offline §206 robustness, never refits the original §205 gates."""
from pathlib import Path
import csv
from statistics import median
import sys
import c1_206
import fixed206
from analysis204 import table

PAIRS = ((1, 2), (4, 3), (6, 5), (7, 8))
METRICS = ("inner_cpu", "inner_wall", "outer_cpu", "outer_wall")


def read(dest, name):
    with (dest/(name+".csv")).open() as stream:
        return list(csv.DictReader(stream))


def cohort(positions):
    keyed = {(int(p["series"]), int(p["index"])): p for p in positions if p["section"] == "205"}
    indices = sorted(k for s, k in keyed if s == 1)
    if len(keyed) != 128 or len(indices) != 16:
        raise ValueError("fixed cohort")
    return keyed, indices


def omitted(data, ids):
    for series in (7, 8, 3):
        others = set(range(1, 9)) - {series}
        cases = [("base", set())]+[("series", {s}) for s in sorted(others)]+[("pair", set(p)) for p in PAIRS]
        for kind, remove in cases:
            ref = sorted(others-remove)
            for clock in METRICS[:2]:
                ratios = []
                for i in ids:
                    value = int(data[series, i][clock])
                    baseline = median(int(data[j, i][clock]) for j in ref)
                    ratios.append(value/baseline)
                for threshold in (5, 10, 20):
                    longest = streak = count = 0
                    for ratio in ratios:
                        hit = ratio >= 1+threshold/100
                        count += hit
                        streak = streak+1 if hit else 0
                        longest = max(longest, streak)
                    yield dict(series=series, clock=clock, kind=kind, omitted="-".join(map(str, sorted(remove))),
                               peer_count=len(ref), threshold_pct=threshold, first_ratio=ratios[0],
                               following_ratio=ratios[1], exceeding=count, longest=longest)


def shift(data, ids, series, clock, length):
    halves = [[int(data[series, i][clock]) for i in ids if int(data[series, i]["iterations"]) == length
               and int(data[series, i]["half"]) == half] for half in (1, 2)]
    if not all(len(h) == 4 for h in halves):
        raise ValueError("incomplete half")
    return 100*(median(halves[1])/median(halves[0])-1)


def signs(data, ids):
    for clock in METRICS:
        for n in (10_000_000, 20_000_000):
            deltas = [shift(data, ids, a, clock, n)-shift(data, ids, b, clock, n) for a, b in PAIRS]
            for omit in range(5):
                rest = [x for i, x in enumerate(deltas, 1) if i != omit]
                yield dict(clock=clock, iterations=n, omitted_pair=omit or None,
                           positive=sum(x > 0 for x in rest), negative=sum(x < 0 for x in rest),
                           zero=rest.count(0), min_pp=min(rest), median_pp=median(rest), max_pp=max(rest))


def main(dest):
    dest.mkdir()
    fixed206.export(dest)
    c1_206.export(dest)
    data, ids = cohort(read(dest, "fixed-positions"))
    table(dest/"peer-omissions.csv", list(omitted(data, ids)))
    table(dest/"pair-omissions.csv", list(signs(data, ids)))
    from plot206 import plot
    plot(dest, data, ids, read(dest, "c1-cuts"), read(dest, "c1-runs"))


if __name__ == "__main__":
    main(Path(sys.argv[1]))