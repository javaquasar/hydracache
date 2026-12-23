"""Reconstruct Linux client-side intervals and check the frozen §175d denominators."""
import argparse
import csv
import gzip
import hashlib
import io
import json
from pathlib import Path
import tarfile

import numpy as np
import pandas as pd

PLAN = "b467ce72f2753fb36c44a7b61f0f7843d194b371af9afd532122e08fe86958ec"
MAP = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"
CLOCKS = {"sdk": "reply_from_sdk", "schedule": "reply_from_schedule"}


def need(ok, message):
    if not ok:
        raise ValueError(message)


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def rows(path):
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def csv_out(frame, path):
    with path.open("x", encoding="utf-8", newline="") as f:
        frame.to_csv(f, index=False, lineterminator="\n")


def gzip_out(frame, path):
    with path.open("xb") as f, gzip.GzipFile(filename="", fileobj=f, mode="wb", mtime=0, compresslevel=3) as gz:
        with io.TextIOWrapper(gz, encoding="utf-8", newline="") as stream:
            frame.to_csv(stream, index=False, lineterminator="\n", chunksize=16384)


def nearest(values, percent):
    need(len(values) > 0, "empty rank population")
    i = (percent * len(values) + 99) // 100 - 1
    return int(np.partition(np.asarray(values), i)[i])


def consecutive(values):
    idx = np.arange(len(values))
    new = np.r_[True, values[1:] != values[:-1]]
    return idx - np.maximum.accumulate(np.where(new, idx, 0)) + 1


def timeline(starts, ends, owners, warm_replies):
    """All arrays in ID order. Strict endpoints, with simultaneous starts handled as a cohort."""
    s, r, o = (np.array(x, dtype=np.int64) for x in (starts, ends, owners))
    n = len(s)
    need(n and len(r) == len(o) == n and np.all(s < r) and np.all(s >= 0)
         and np.isin(o, [0, 1, 2]).all(), "invalid interval")
    need(len(warm_replies) == 3 and max(warm_replies) < 0, "warmup must have finished")
    order = np.argsort(s, kind="stable")
    rank = np.empty(n, dtype=np.int64)
    rank[order] = np.arange(n)
    sdk_streak = np.empty_like(rank)
    sdk_streak[order] = consecutive(o[order])
    # Prefix maxima give the first earlier call still outstanding even if replies reorder.
    out = dict(start_rank=rank, streak=consecutive(o), sdk_streak=sdk_streak)
    col = np.arange(n)
    active, later, equal_reply, equal_start, age, finished = (
        np.zeros((3, n), dtype=np.int64) for _ in range(6))
    for k in ("previous_id", "start_gap_ns", "reply_gap_ns", "signed_gap_ns",
              "latest_prior_gap_ns", "planned_pending", "same_reply_ties"):
        out[k] = np.full(n, -1, dtype=np.int64)
    for slot in range(3):
        ii = order[o[order] == slot]
        if not len(ii):
            finished[slot] = warm_replies[slot]
            continue
        ss, rr = s[ii], r[ii]
        stops = np.sort(rr)
        left = ss.searchsorted(s, side="left")
        right = ss.searchsorted(s, side="right")
        done = stops.searchsorted(s, side="right")
        active[slot] = left - done
        later[slot] = ss.searchsorted(r, side="left") - right
        equal_reply[slot] = done - stops.searchsorted(s, side="left")
        equal_start[slot] = right - left - (o == slot)
        finished[slot] = np.r_[warm_replies[slot], stops][done]
        latest = np.maximum.accumulate(rr)
        first = latest.searchsorted(s, side="right")
        used = first < left
        age[slot, used] = s[used] - ss[first[used]]
        need(np.array_equal(used, active[slot] > 0), "outstanding interval mismatch")
        # Previous by strict SDK start and the last reply among all earlier starters are distinct.
        previous = np.r_[-1, ii][left[ii]]
        out["previous_id"][ii] = previous
        has = previous >= 0
        jj, pp = ii[has], previous[has]
        out["start_gap_ns"][jj] = s[jj] - s[pp]
        out["reply_gap_ns"][jj] = r[jj] - r[pp]
        out["signed_gap_ns"][jj] = s[jj] - r[pp]
        out["latest_prior_gap_ns"][ii] = s[ii] - np.r_[warm_replies[slot], latest][left[ii]]
        ids = np.sort(ii)
        out["planned_pending"][ids] = (s[ids] < np.r_[-1, np.maximum.accumulate(r[ids])[:-1]])
        out["same_reply_ties"][ii] = equal_reply[slot, ii]
    need(active.min() >= 0 and later.min() >= 0, "negative counts")
    for mat, key in ((active, "same"), (later, "later_same")):
        out[key] = mat[o, col]
        out[key.replace("same", "other")] = mat.sum(axis=0) - out[key]
    out["owner0"], out["owner1"], out["owner2"] = active
    out["same_age_ns"] = age[o, col]
    age[o, col] = 0
    out["other_age_ns"] = age.max(axis=0)
    out["since_same_reply_ns"] = s - finished[o, col]
    out["since_any_reply_ns"] = s - finished.max(axis=0)
    out["reply_ties"], out["start_ties"] = equal_reply.sum(axis=0), equal_start.sum(axis=0)
    out["reply_end_ties"] = np.searchsorted(s[order], r, side="right") - np.searchsorted(s[order], r)
    out["first_owner"] = (out["previous_id"] < 0).astype(int)
    out["prior_span_ns"] = np.minimum(r-s, np.maximum(0, -out["latest_prior_gap_ns"]))
    out["after_prior_ns"] = r - s - out["prior_span_ns"]
    return out


def block_frame(block, slots, index, arm):
    warm, m = block["warmup"], block["measurement"]
    need(block["index"] == index and block["arm"] == arm and block["generator"] == "linux"
         and block["plan_sha256"] == PLAN and block["passed"] and not block["marked"]
         and block["server_marks"] is None and block["server_off"]["Ok"]["unchanged"]
         and m["passed"] and warm["passed"] and m["transport"] is None, "invalid block")
    wc, mc = warm["clock"], m["clock"]
    w = warm["phase"]["attempts"]
    wlast = [max(x["primary"]["reply_ns"] for x in w if x["owner_slot"] == j) for j in range(3)]
    low = (mc["bridge_before_ns"] + mc["start_lead_ns"] - wc["bridge_after_ns"]
           - wc["start_lead_ns"] - max(wlast))
    need(low > 0 and len(w) == 1024, "ambiguous warmup boundary")
    warm_replies = [v + wc["start_mono_ns"] - mc["start_mono_ns"] for v in wlast]
    samples = sorted(m["phase"]["attempts"], key=lambda a: a["id"])
    need(len(samples) == len(slots) == 12288, "wrong sample count")
    clocks = []
    for i, (a, spec) in enumerate(zip(samples, slots, strict=True)):
        p = a["primary"]
        need(a["id"] == spec["id"] == i and a["endpoint_slot"] == a["owner_slot"]
             == spec["owner"] == spec["endpoint"] and not a["issue"] and not p["issue"]
             and a["restore"] is None and spec["operation"] == "get", f"invalid ID {index}/{i}")
        clocks.append((i, spec["owner"], spec["partitions"][0], a["scheduled_ns"], a["released_ns"],
                       a["permit_ns"], a["worker_start_ns"], a["key_ready_ns"], p["start_ns"],
                       p["reply_ns"], a["done_ns"]))
    fields = ("id", "owner", "partition", "scheduled_ns", "released_ns", "permit_ns", "worker_ns",
              "key_ready_ns", "start_ns", "reply_ns", "done_ns")
    a = np.array(clocks, dtype=np.int64)
    need(np.all(np.diff(a[:, 3:], axis=1) >= 0) and np.all(np.diff(a[:, 3]) > 0), "non-monotone clocks")
    frame = dict(zip(fields, a.T))
    frame.update(timeline(a[:, 8], a[:, 9], a[:, 1], warm_replies))
    frame.update(block=index, arm=arm, pre_ns=a[:, 8]-a[:, 3], sdk_ns=a[:, 9]-a[:, 8],
                 schedule_ns=a[:, 9]-a[:, 3], release_lag_ns=a[:, 4]-a[:, 3],
                 admission_ns=a[:, 5]-a[:, 4], worker_wait_ns=a[:, 6]-a[:, 5],
                 setup_ns=a[:, 8]-a[:, 6], warm_gap_lower_ns=low)
    return pd.DataFrame(frame)

def check_arm(frame, record, gates, groups):
    for arm in "AB":
        u = frame[frame.arm == arm]
        for short, clock in CLOCKS.items():
            key = (record["name"], arm, clock)
            ref = gates[key]
            values = u[short + "_ns"].to_numpy()
            cut = nearest(values, 99)
            tail = values > cut
            compare = (len(u), cut, int(tail.sum()), int((tail & (u.same > 0)).sum()),
                       int((~tail & (u.same > 0)).sum()))
            expected = tuple(int(ref[k]) for k in ("n", "p99_ns", "tail_n", "overlap", "rest_overlap"))
            need(compare == expected, f"{key} observed {compare}, expected {expected}")
            frame.loc[u.index, short + "_tail"] = tail.astype(int)
            frame.loc[u.index, short + "_cut_ns"] = cut
            for slot in ("0", "1", "2", "followers"):
                base = (u.owner < 2) if slot == "followers" else (u.owner == int(slot))
                for label in ("all", "1", "2", "3", "4", "5+"):
                    mask = base if label == "all" else base & (
                        (u.streak >= 5) if label == "5+" else (u.streak == int(label)))
                    group = groups[key + (slot, label)]
                    vs = values[mask]
                    actual = (len(vs), nearest(vs, 50) if len(vs) else None, nearest(vs, 99) if len(vs) else None,
                              int((mask & tail).sum()), int((mask & tail & (u.same > 0)).sum()),
                              int((mask & ~tail & (u.same > 0)).sum()))
                    reference = tuple(int(group[k]) if group[k] else None for k in
                                      ("n", "median_ns", "p99_ns", "tail_n", "tail_overlap", "other_overlap"))
                    need(actual == reference, f"{key} {slot}/{label}: observed {actual}, expected {reference}")


def one(root, record):
    name = record["name"]
    scope = "s2-175c-aa" if record["phase"] == "aa" else "s2-175c-be"
    folder = root / scope / "attempts" / name
    file = folder / "archive/evidence.tar.gz"
    stamp = read(folder / "archive/verified-transfer.json")
    need(sha(file) == record["archive_sha256"] == stamp["archive_sha256"]
         and sha(folder / "crosscheck.json") == record["crosscheck_sha256"]
         and read(folder / "s2.json")["owners"]["map_sha256"] == MAP, name + " archive differs")
    with tarfile.open(file, "r:gz") as archive:
        manifest = archive.extractfile("export-receipt.json").read()
        need(hashlib.sha256(manifest).hexdigest() == stamp["manifest_sha256"], "manifest mismatch")
        export = json.loads(manifest)["files"]

        def item(key):
            raw = archive.extractfile("evidence/" + key).read()
            pin = hashlib.sha256(raw).hexdigest()
            need(pin == export["evidence/" + key]["sha256"], name + " mismatch " + key)
            if key == "plan.json":
                need(pin == PLAN, "different plan")
            return json.loads(raw)

        plan = item("plan.json")
        frames = []
        for i, arm in enumerate(record["order"]):
            frames.append(block_frame(item(f"block-{i:03}.json"), plan["slots"], i, arm))
    data = pd.concat(frames, ignore_index=True)
    data["name"] = name
    data["phase"] = "aa" if record["phase"] == "aa" else "comparison"
    data["policy"] = record["policy"]
    data["round_id"] = int(record["round"])
    data["order"] = record["order"]
    return data


def run(root, tables, out):
    out.mkdir()
    gates = {(r["name"], r["arm"], r["clock"]): r for r in rows(tables / "linux-tail.csv")}
    groups = {(r["name"], r["arm"], r["clock"], r["slot"], r["streak"]): r
              for r in rows(tables / "linux-streak.csv")}
    need(len(gates) == 48 and len(groups) == 1152, "wrong reference shape")
    records = [r for r in rows(tables / "positions.csv")
               if r["mode"] == "linux" and r["phase"] in ("aa", "policy_comparison")]
    need(len(records) == len({r["name"] for r in records}) == 12, "wrong roster")
    for record in records:
        name = record["name"]
        print("reading", name, flush=True)
        data = one(root, record)
        for k in ("sdk_tail", "sdk_cut_ns", "schedule_tail", "schedule_cut_ns"):
            data[k] = 0
        check_arm(data, record, gates, groups)
        need((data.start_rank == data.id).all() and (data.start_ties == 0).all()
             and (data.streak == data.sdk_streak).all()
             and ((data.same > 0) == data.planned_pending).all(), "unexpected start order " + name)
        dest = out / (name + ".csv.gz")
        gzip_out(data, dest)
        print(name, len(data), "SDK", data.sdk_tail.sum(), "no prior same",
              (data.sdk_tail & (data.same == 0)).sum(), sha(dest), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("root", "tables", "out"):
        parser.add_argument(key, type=Path)
    opt = parser.parse_args()
    run(opt.root, opt.tables, opt.out)
