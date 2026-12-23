"""§181. Match the four adjacent A/B windows. The pooled p99 gate is kept separate."""
import csv
from pathlib import Path
from statistics import median
import sys
import phase_cost as pc


def read(source, label):
    with (source / (label + ".csv")).open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def compare(source, dest):
    gates = read(source, "gates")
    proc = {(x["attempt"], x["role"], int(x["block"])): x for x in read(source, "process")
            if x["phase"] == "measurement" and x["role"] != "generator"}
    blocks = {(x["attempt"], x["role"], int(x["block"])): x for x in read(source, "blocks")}
    tails = read(source, "tail")
    pc.require(len(proc) == 144 and len(blocks) == 192 and len(gates) == 48, "incomplete inputs")
    pairs, summary = [], []
    for gate in gates:
        role, key, clock = gate["role"], gate["attempt"], gate["clock"]
        if role == "all":
            continue
        def value(block):
            return int(blocks[key,role,block][clock + "_p99_ns"])
        current = []
        for start in range(0, 8, 2):
            left, right = sorted((start, start+1), key=lambda i: proc[key, role, i]["arm"])
            a, b = proc[key, role, left], proc[key, role, right]
            pc.require(a["arm"] + b["arm"] == "AB" and a["pin"] == b["pin"]
                       and a["pid"] == b["pid"] and a["thread"] == b["thread"], "unmatched windows")
            def diff(name):
                return int(b[name]) - int(a[name])
            current.append(dict(attempt=key, role=role, pin=a["pin"], clock=clock,
                a=left, b=right, a_p99_ns=value(left), b_p99_ns=value(right),
                change_ns=value(right)-value(left), tick_delta=diff("ticks"),
                wait_delta_ns=diff("scheduler_wait_ns"), reactor_delta_ns=diff("on_cpu_ns"),
                b_written=b["written"], b_retained=b["exported"], b_bytes=b["bytes_delta"]))
        pairs.extend(current)
        summary_row = dict(gate)
        for k in ("change_ns", "tick_delta", "wait_delta_ns", "reactor_delta_ns"):
            summary_row[k+"_positive"] = sum(row[k]>0 for row in current)
            if k != "change_ns":
                summary_row[k+"_sum"] = sum(row[k] for row in current)
        # Exclude the boundary observation from the top floor(N/100) by rank.
        data = [v for v in tails if v["attempt"] == key and v["role"] == role and
                v["arm"] == "B" and v["clock"] == clock and v["p99_boundary"] == "False"]
        pc.require(len(data) == (0 if role == "L2" else int(gate["n"])//100), "wrong tail cardinality")
        marked = role != "L2" and gate["sensors"] in ("server", "both")
        pc.require(all(bool(v["generation"]) == marked for v in data), "tail identity")
        summary_row["marked_tail_n"] = len(data) if marked else None
        for col in ("dispatch_to_poll_ns","dispatch_to_quorum_ns","quorum_to_done_ns","done_to_poll_ns",
                    "index_elapsed_ns","quorum_field_ns"):
            summary_row["median_"+col] = median(int(v[col]) for v in data) if marked else None
        summary_row["index_over_half_sdk"] = (sum(2*int(v["index_elapsed_ns"]) > int(v["sdk"])
                                               for v in data) if marked else None)
        summary.append(summary_row)
    dest.mkdir()
    pc.old.table(dest / "pairs.csv", pairs)
    pc.old.table(dest / "windows.csv", summary)
    print("adjacent pairs by clock", len(pairs), "profile rows", len(summary))


if __name__ == "__main__":
    compare(Path(sys.argv[1]), Path(sys.argv[2]))
