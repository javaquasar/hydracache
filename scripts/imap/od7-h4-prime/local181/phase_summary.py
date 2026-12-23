"""Direct reduction of §181 sample files. A sample is one recorder call, never a GET."""
from collections import defaultdict
from pathlib import Path
from statistics import median
import json
import sys
import phase_cost as pc


def aggregate(folder, output):
    groups = defaultdict(list)
    calls = defaultdict(list)
    tags = set()
    for top in json.loads((folder / "report.json").read_bytes()):
        tag = top["tag"]
        scope = "full_tsv" if tag.startswith("t0") else "export_only"
        pc.require(tag not in tags and len(top["windows"]) == 12, "invalid windows")
        tags.add(tag)
        for w in top["windows"]:
            relative = f'{tag}-b{w["block"]:02}-s{w["slot"]}'
            for step in w["runs"]:
                mode = step["mode"]
                label = step["sample_file"]
                samples = (folder / relative / label).read_bytes()
                pc.require(pc.old.digest(samples) == step["samples_sha256"], "sample mismatch")
                xs = [int(x) for x in samples.splitlines()]
                pc.require(pc.quantile(xs) == step["p99_ns"] and len(xs) == step["samples"], "p99")
                ordinal = int(label.split("-")[0])
                pc.require(ordinal // 3 == step["iteration"] and step["rows"] == w["rows"] and
                           step["sha256"] == w["sha256"], "order or output differs")
                for group in (tag, scope):
                    groups[group,mode].append((relative, ordinal // 3, step))
                    calls[group,mode].extend(xs)
    rows = []
    for (group,mode),spec in sorted(groups.items()):
        tape = calls[group,mode]
        pairs = {(label,c):r for label,c,r in spec}
        pc.require(len(pairs) == len(spec), "duplicate comparison")
        v = list(pairs.values())
        n = sum(q["rows"] for q in v)
        stats = dict(group=group,mode=mode,windows=len(v),rows_counting_repeats=n,
                     samples=len(tape),sample_p99_ns=pc.quantile(tape),
                     median_window_p99_ns=median(q["p99_ns"] for q in v),
                     min_window_p99_ns=min(q["p99_ns"] for q in v),
                     max_window_p99_ns=max(q["p99_ns"] for q in v),
                     max_staging_bytes=max(q["staging_bytes"] for q in v))
        for name in ("setup", "hot", "drain"):
            col = name + "_ns"
            stats[name + "_ns_per_row"] = (round(sum(q[col] for q in v)/n, 3)
                                           if all(col in q for q in v) else None)
        if stats["setup_ns_per_row"] is not None:
            stats["mean_setup_ms"] = round(sum(q["setup_ns"] for q in v)/len(v)/1e6, 3)
            stats["reserve_bytes"] = max(q["reserve_bytes"] for q in v)
            stats["total_ns_per_row"] = round(sum(q["hot_ns"] + q["setup_ns"] + q["drain_ns"]
                                                  for q in v)/n, 3)
        for ref in ("legacy", "buffer162"):
            other = {(label, c):s for label,c,s in groups[group,ref]}
            pc.require(other.keys() == pairs.keys(), "missing baseline")
            stats["lower_p99_than_"+ref] = sum(v["p99_ns"] < other[k]["p99_ns"] for k,v in pairs.items())
            stats["equal_p99_to_"+ref] = sum(v["p99_ns"] == other[k]["p99_ns"] for k,v in pairs.items())
        rows.append(stats)
    pc.old.table(output, rows)
    for result in rows:
        if result["group"] in ("full_tsv","export_only"):
            print(result)


if __name__ == "__main__":
    aggregate(Path(sys.argv[1]), Path(sys.argv[2]))
