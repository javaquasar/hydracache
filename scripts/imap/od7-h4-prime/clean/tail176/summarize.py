"""Aggregate immutable Linux timelines. Preserve both clocks, negatives, and full denominators."""
import argparse
from pathlib import Path
import numpy as np
import pandas as pd
from timeline import csv_out, nearest, need, read, sha

PAIR = ["phase", "policy"]
BLOCK = [*PAIR, "order", "round_id", "name", "arm", "block"]


def load(timelines, phases):
    frames = []
    for path in sorted(timelines.glob("*.csv.gz")):
        v = pd.read_csv(path)
        v["zone"] = "unfitted"
        if v.policy.iloc[0] == "E":
            timings = pd.read_csv(phases / path.name)
            need(timings[["name", "block", "id"]].equals(v[["name", "block", "id"]]), "time join mismatch")
            v = pd.concat([v, timings.iloc[:, 3:]], axis=1)
            v["zone"] = np.where(v.held_block_distance_ns <= 2_000_000, "inside", "outside")
        frames.append(v)
    frame = pd.concat(frames, ignore_index=True)
    for k in ("elapsed_plan_ns", "phase_ns", "held_block_distance_ns", "forward_distance_ns", "warmup_distance_ns"):
        frame[k] = frame[k].fillna(-1).astype("int64")
    frame["state"] = np.select([frame.same > 0, frame.other > 0], ["same", "other"], default="empty")
    frame["role"] = np.where(frame.owner == 2, "leader", "follower")
    frame["position"] = np.minimum(frame.streak, 5)
    frame["later"] = np.select([(frame.later_other > 0) & (frame.later_same > 0),
                                frame.later_same > 0, frame.later_other > 0],
                               ["both", "same", "other"], default="none")
    frame["isolated"] = (frame.state.eq("empty") & frame.later.eq("none") & frame.start_ties.eq(0)).astype(int)
    frame["no_same_interval"] = ((frame.same + frame.later_same + frame.start_ties) == 0).astype(int)
    frame["both_tail"] = frame.sdk_tail & frame.schedule_tail
    frame["isolated_tail"] = frame.isolated & frame.sdk_tail
    frame["no_same_interval_tail"] = frame.no_same_interval & frame.sdk_tail
    frame["over"] = (frame.sdk_tail.eq(1) & (frame.after_prior_ns > frame.sdk_cut_ns)).astype(int)
    frame["order_flip"] = (frame.reply_gap_ns.lt(0) & frame.previous_id.ge(0)).astype(int)
    frame["fixed"] = (frame.sdk_ns >= 1_200_000).astype(int)
    return frame


def counts(v, keys):
    df = v.groupby(keys, as_index=False, sort=True).agg(
        n=("id", "size"), sdk_tail=("sdk_tail", "sum"), schedule_tail=("schedule_tail", "sum"),
        both_tail=("both_tail", "sum"), fixed=("fixed", "sum"), isolated=("isolated", "sum"),
        isolated_tail=("isolated_tail", "sum"), no_same_interval=("no_same_interval", "sum"),
        no_same_interval_tail=("no_same_interval_tail", "sum"), above_cut_after_prior=("over", "sum"),
        reply_reversals=("order_flip", "sum"))
    for clock in ("sdk", "schedule"):
        df[clock + "_tail_pct"] = (df[clock + "_tail"] * 100 / df.n).round(6)
    return df


def timings(v, keys, fields):
    output = []
    for key, group in v.groupby(keys, sort=True):
        row = dict(zip(keys, key, strict=True))
        row["n"] = len(group)
        for field in fields:
            values = group[field].to_numpy()
            row[field + "_median"] = nearest(values, 50)
            row[field + "_p99"] = nearest(values, 99)
            row[field + "_min"] = int(values.min())
            row[field + "_max"] = int(values.max())
        output.append(row)
    return pd.DataFrame(output)


def cadence(frame):
    rows = []
    relevant = frame[frame.policy.eq("E") & frame.streak.ge(2)]
    for keys, v in relevant.groupby(["phase", "role", "position"]):
        gap_delta = v.reply_gap_ns - v.start_gap_ns
        rows.append(dict(phase=keys[0], role=keys[1], position=keys[2], n=len(v),
                         same=int(v.same.gt(0).sum()), tails=int(v.sdk_tail.sum()),
                         starts_median_ns=nearest(v.start_gap_ns, 50), replies_median_ns=nearest(v.reply_gap_ns, 50),
                         delta_median_ns=nearest(gap_delta, 50), interval_grew=int((gap_delta > 0).sum()),
                         delta_total_ns=int(gap_delta.sum()), prior_span_median_ns=nearest(v.prior_span_ns, 50),
                         sdk_median_ns=nearest(v.sdk_ns, 50), after_prior_median_ns=nearest(v.after_prior_ns, 50)))
    return pd.DataFrame(rows)


def run(directory, out):
    need(read(directory / "join/agreement.json")["matched"] == 11784, "independent replay missing")
    out.mkdir()
    x = load(directory / "timeline", directory / "phase")
    need(len(x) == 1179648 and x.sdk_tail.sum() == 11784 and x.schedule_tail.sum() == 11784,
         "unexpected totals")
    e = x[x.policy == "E"]
    primary = e[e.phase == "comparison"]
    residual = primary[(primary.same == 0) & (primary.sdk_tail == 1)].copy()
    deep = primary[(primary.owner < 2) & (primary.position == 5)]
    need(len(primary) == 196608 and len(residual) == 321 and primary.sdk_tail.sum() == 1964
         and len(deep) == 2896 and deep.sdk_tail.sum() == 888, "§175d accounting differs")
    output = {
        "arms": counts(x, BLOCK[:-1] + ["state"]),
        "blocks": counts(x, BLOCK + ["owner", "streak", "state"]),
        "states": counts(x, PAIR + ["state"]),
        "roles": counts(x, PAIR + ["owner", "state"]),
        "depth": counts(x, PAIR + ["role", "same", "other"]),
        "runs": counts(x, PAIR + ["order", "role", "position", "state"]),
        "streaks": counts(x, PAIR + ["role", "position"]),
        "isolation": counts(x, PAIR + ["role", "state", "later"]),
        "cohorts": counts(e, ["phase", "state", "zone"]),
        "by-order": counts(e, ["phase", "order", "state", "zone"]),
        "phase-roles": counts(e, ["phase", "owner", "position", "state", "zone"]),
        "phase-runs": counts(e, ["phase", "role", "position", "zone"]),
        "separation": counts(e, ["phase", "role", "position", "same", "zone"]),
        "cadence": cadence(e),
        "time-bounds": counts(x, PAIR + ["first_owner", "start_ties", "reply_ties", "reply_end_ties"]),
    }
    fields = ["pre_ns", "release_lag_ns", "admission_ns", "worker_wait_ns", "setup_ns", "sdk_ns",
              "schedule_ns", "same_age_ns", "other_age_ns", "since_same_reply_ns", "since_any_reply_ns",
              "prior_span_ns", "after_prior_ns"]
    output["timing"] = timings(e, ["phase", "state", "sdk_tail"], fields)
    output["latencies"] = timings(e, ["phase", "role", "position", "zone"],
                                   ["pre_ns", "sdk_ns", "schedule_ns", "prior_span_ns", "after_prior_ns"])
    output["tail-times"] = timings(e[e.sdk_tail == 1], ["phase", "role", "state", "zone"], fields)
    output["boundaries"] = x[(x.start_ties + x.reply_ties + x.reply_end_ties) > 0]
    output["residual-321"] = residual
    output["outside-33"] = residual[residual.zone == "outside"]
    output["tail-ids"] = primary[(primary.sdk_tail | primary.schedule_tail) == 1]
    output["repeat"] = counts(e, ["phase", "name", "block", "state", "zone"])
    for name in ("periods", "centers", "windows"):
        source = directory / "phase" / (name + ".csv")
        with (out / source.name).open("xb") as f:
            f.write(source.read_bytes())
    for name, result in output.items():
        csv_out(result, out / (name + ".csv"))
    for key in ("states", "cadence", "cohorts"):
        print(key, len(output[key]), sha(out / (key + ".csv")))
    print("counts", residual.groupby(["state", "zone"]).size().to_dict(), "depth", int(deep.same.min()))
    print("unique ID across two orders", len(residual.drop_duplicates(["block", "id"])))
    print("overlap of clocks", int(primary.both_tail.sum()), "max same", int(primary.same.max()))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("directory", type=Path)
    cli.add_argument("out", type=Path)
    opt = cli.parse_args()
    run(opt.directory, opt.out)
