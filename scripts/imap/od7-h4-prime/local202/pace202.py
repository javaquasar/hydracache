"""Descriptive timing contrasts. No live probes or fixture entry points."""
import csv
from pathlib import Path
import sys
from itertools import groupby

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "local195"))
from audit import load_json as read, need, samples, sha

ROOT = Path("target/od7-pipeline-075")
DOC = Path("docs/testing/imap/0.75")
PLAN = "42af1c5fc58577e836e3c01d7f2399510669ae553ba6a60fd86a0764449c003f"
SERVER = "ad05b39e312dc47fd9d409c5a5bc3c135c57b8ea0d3eefca9f6744163c27f005"
R11 = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"
SECOND = 10**9


def table(out, name, rows):
    need(bool(rows), "empty result")
    with (out / name).open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def pct(x, y):
    need(x > 0, "empty baseline")
    return 100 * (y - x) / x


def rank(values):
    seq = sorted(values)
    need(bool(seq), "empty selection")
    return seq[(99*len(seq)-1)//100]


def checked(path, pin):
    need(sha(path) == pin, "source pin mismatch " + path.name)
    return read(path)


def input_rows(section, i):
    path = ROOT / f"section-{section}"
    evidence = path / "attempt-01/evidence"
    v = read(DOC / f"od7-local-{section}/verification.json")
    if section == 191:
        meta = next(x for x in v["attempts"] if x["name"] == str(i))
        need(meta["variant"] == "C" and meta["leader"] == 2, "foreign historical variant")
        manifest = path / f"attempt-{i}.sha256"
        need(sha(manifest) == v["all_attempts"][manifest.name], "historical pins")
        names = {line[68:]: line[:64] for line in manifest.read_text().splitlines()}
        folder = path / f"unpacked/{i}"
        phase = checked(folder / "c1-off/phase.json", names["c1-off/phase.json"])
        grid = checked(folder / "grid.json", names["grid.json"])
        count, p99 = meta["completed"], meta["all"]["p99"]
    else:
        pin = v["export"]["source_sha256"] if section == 195 else v["source_sha256"]
        names = checked(evidence.parent / "source.json", pin)["files"]["evidence"]
        name = f"block-{i:03}/c1-off/phase.json"
        phase = checked(evidence / name, names[name][1])
        grid = checked(evidence / "grid.json", names["grid.json"][1])
        meta = v["blocks"][i-1]
        need(meta["index"] == i, "block order")
        if section == 195:
            count, p99 = meta["scored"], meta["stats"]["all"]["p99_ns"]
        else:
            count, p99 = meta["issue"]["scored"], meta["p99_ns"]
    profile = phase["profile"]
    need(grid["build_sha256"] == SERVER and grid["map_sha256"] == R11 and
         grid["leader_slot"] == 2 and grid["term"] == 1 and phase["plan_sha256"] == PLAN and
         profile["seed"] == 75007 and profile["payload_bytes"] == 128 and
         profile["run_id"] == grid["registration_sha256"], "incomparable scope")
    data, counts = samples(phase)
    need(counts["scored"] == count and rank(v[1] for v in data.values()) == p99, "ledger disagreement")
    raw = phase["measurement"]["ledger"]["attempts"]
    rows = {k: (slot, ns, raw[k]["done_ns"]-2*SECOND, raw[k]["primary"]["reply_ns"] -
                raw[k]["primary"]["start_ns"]) for k, (slot, ns) in data.items()}
    need(len(rows) == max(rows)-min(rows)+1, "interior ID loss")
    return rows


def metrics(data, ids):
    if not ids:
        return dict(n=0, first=None, last=None, start_ms=None, end_ms=None, p99_ns=None,
                    sdk_p99_ns=None, over2=0, over5=0)
    seq = [data[i] for i in ids]
    return dict(n=len(seq), first=min(ids), last=max(ids),
                start_ms=data[min(ids)][2]/1e6, end_ms=data[max(ids)][2]/1e6,
                p99_ns=rank(x[1] for x in seq), sdk_p99_ns=rank(x[3] for x in seq),
                over2=sum(x[1] > 2_000_000 for x in seq), over5=sum(x[1] > 5_000_000 for x in seq))


def episodes(a, b, threshold):
    """a is the faster block and b is the slower one by full-block p99."""
    need(len(a) == len(b) == 30 and min(*a, *b) > 0, "missing second")
    flags = [100*y <= (100-threshold)*x for x, y in zip(a, b)]
    result = []
    for low, seq in groupby(range(30), key=flags.__getitem__):
        positions = list(seq)
        if low:
            result.append((positions[0]+1, positions[-1]+1, len(positions)))
    return result


def segment(section, pair, blocks, seconds):
    x, y = pair
    slow = max(pair, key=lambda i: rank(z[1] for z in blocks[i].values()))
    fast = y if slow == x else x
    a, b = seconds[fast], seconds[slow]
    series = []
    for cutoff in (5, 10, 15):
        spans = episodes([z["n"] for z in a], [z["n"] for z in b], cutoff)
        sustained = {k for lo, hi, length in spans if length >= 3 for k in range(lo, hi+1)}
        peaks = {i for i, (f, s) in enumerate(zip(a, b), 1) if 4*s["p99_ns"] >= 5*f["p99_ns"]}
        series.append(dict(section=section, pair=f"{x}-{y}", slower=slow, cutoff_pct=cutoff,
                           lower_seconds=sum(s["n"] < f["n"] for f, s in zip(a, b)),
                           sustained_seconds=len(sustained), short_seconds=sum(n for _, _, n in spans if n < 3),
                           sustained=" ".join(f"{lo}-{hi}" for lo, hi, n in spans if n >= 3),
                           short=" ".join(f"{lo}-{hi}" for lo, hi, n in spans if n < 3),
                           spikes=len(peaks), spikes_outside=len(peaks-sustained),
                           outside_seconds=" ".join(map(str, sorted(peaks-sustained)))))
    return series


def compare(section, pair, blocks, core):
    x, y = pair
    common = set(blocks[x]).intersection(blocks[y])
    need(bool(core) and core <= common and len(core) == max(core)-min(core)+1, "empty or broken core")
    need(all(blocks[x][i][0] == blocks[y][i][0] for i in common), "owner mismatch")
    lo, hi = min(core), max(core)
    left = {k for k in common if k < lo}
    right = common - core - left
    need(all(k > hi for k in right), "non-contiguous series")
    parts = dict(pair=common, core=core, left=left, right=right,
                 core_left=core | left, core_right=core | right)
    rows = []
    for i in pair:
        data = blocks[i]
        # Include every tie at the p99 threshold in the ranking audit.
        q = rank(data[k][1] for k in core)
        boundary = rank(data[k][1] for k in common)
        for label, ids in parts.items():
            rows.append(dict(section=section, pair=f"{x}-{y}", block=i, part=label, **metrics(data, ids),
                             above_core=sum(data[k][1] > q for k in ids),
                             above_pair=sum(data[k][1] > boundary for k in ids),
                             equal_pair=sum(data[k][1] == boundary for k in ids)))
    return rows


def analyze(out):
    windows, thirds, regions, portions = [], [], [], []
    for section, order in [(191, [11, 14]), (195, range(1, 9)), (201, range(1, 9))]:
        blocks = {i: input_rows(section, i) for i in order}
        core = set.intersection(*(set(data) for data in blocks.values()))
        need(all(len({data[k][0] for data in blocks.values()}) == 1 for k in core), "changed owner")
        seconds = {}
        for i, data in blocks.items():
            bins = [set() for _ in range(30)]
            for k, row in data.items():
                need(0 <= row[2] < 30*SECOND, "outside window")
                bins[row[2]//SECOND].add(k)
            seconds[i] = [metrics(data, ids) for ids in bins]
            windows.extend(dict(section=section, block=i, second=j, **v)
                           for j, v in enumerate(seconds[i], 1))
            for j in range(3):
                ids = set.union(*bins[j*10:j*10+10])
                for slot in ("all", 0, 1, 2):
                    keep = {k for k in ids if slot == "all" or data[k][0] == slot}
                    thirds.append(dict(section=section, block=i, part=j+1, slot=slot, **metrics(data, keep)))
        for pair in zip(order[::2], order[1::2]):
            regions.extend(segment(section, pair, blocks, seconds))
            portions.extend(compare(section, pair, blocks, core))
    for section, path, count, q in [(195, "od7-local-196/seconds.csv", "completions", "p99_total_ns"),
                                    (201, "od7-local-201/seconds.csv", "count", "p99_ns")]:
        with (DOC / path).open(encoding="utf-8") as f:
            old = [(int(v["block"]), int(v["second"]), int(v[count]), int(v[q]))
                   for v in csv.DictReader(f) if v.get("slot", "all") == "all"]
        need(old == [(v["block"], v["second"], v["n"], v["p99_ns"]) for v in windows
                     if v["section"] == section], "second-level disagreement")
    for name, rows in (("windows.csv", windows), ("thirds.csv", thirds),
                       ("episodes.csv", regions), ("id-ranges.csv", portions)):
        table(out, name, rows)
    return {name: len(rows) for name, rows in (("windows", windows), ("thirds", thirds),
                                               ("contrasts", regions), ("populations", portions))}


if __name__ == "__main__":
    output = Path(sys.argv[1])
    output.mkdir()
    print(analyze(output))
