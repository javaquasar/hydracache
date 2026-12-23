"""Reconstruct owner waits without assigning opaque work to the scheduler."""
import argparse
from bisect import bisect_left
from collections import Counter, defaultdict
from pathlib import Path
import json

from common import checked, emit, inputs, need, rank, save, stats, stream

FRONT = ["owner_wait_invocation", "raft_read_begin"]
FOLLOW = ["ready_message", "http_send_submit", "http_envelope_received", "raft_read_step",
          "heartbeat_ack_step", "quorum_response_generated", "ready_message", "http_send_submit",
          "http_envelope_received", "raft_read_step"]
BACK = ["ready_read_state", "proof_release", "proof_wait_resumed", "owner_wait_return",
        "owner_proof_received", "value_prefix_start", "value_prefix_finish",
        "lookup_start", "lookup_finish", "owner_read_finish"]
F_EDGES = ["begin_to_forward_ready", "forward_ready_to_submit", "forward_http",
           "forward_envelope_to_step", "leader_step_to_decisive_ack", "ack_to_generated",
           "generated_to_ready", "response_ready_to_submit", "response_http",
           "response_envelope_to_step", "step_to_read_state"]
L_EDGES = ["begin_to_decisive_ack", "ack_to_generated", "generated_to_read_state"]


def split(row):
    follower = row["role"] == "follower"
    p = row["causal_path"]
    owner, leader, term = row["owner_pid"], row["leader_pid"], row["term"]
    ack = row["decisive_ack"]
    need(row["arm"] == "B" and row["generation"] == 75001+row["slot"] and
         row["role"] == ("leader" if owner == leader else "follower"), "profile")
    pattern = FRONT + (FOLLOW if follower else ["heartbeat_ack_step", "quorum_read_state_generated"]) + BACK
    ready = {"ready_persisted_message", "ready_message", "light_ready_message"}
    need(["ready_message" if e["event"] in ready else e["event"] for e in p] == pattern, "event order")
    i = 6 if follower else 2
    for j, event in enumerate(p):
        need(event["pid"] == (leader if 4 <= j <= 9 and follower else owner)
             and event["epoch"] == row["epoch"] and event["context"] ==
             (ack["context"] if j == i else row["context"]), "crossed context or epoch")
    own, lead, begin_term, _ = p[1]["fields"]
    need(p[0]["fields"] == [str(row["generation"]), str(row["correlation"])] and
         (own != lead) == follower and int(begin_term) == term == ack["term"], "wrong begin or generation")
    need(p[i]["fields"] == list(map(str, (ack["id"], ack["source_node"], lead, term)))
         and str(ack["source_node"]) != lead and ack["same_context"] == (ack["context"] == row["context"]),
         "wrong decisive ACK")
    dest = [own] if follower else []
    need(p[i+1]["fields"] == [str(ack["id"]), lead, *dest, str(term), str(row["quorum_index"]), ack["context"]]
         and p[-10]["fields"] == [own, str(term), str(row["quorum_index"])], "wrong generation proof")
    if follower:
        for j, fields in ((2, ["MsgReadIndex", own, lead, "0", "0"]),
                          (8, ["MsgReadIndexResp", lead, own, str(term), str(row["quorum_index"])])):
            need(all(e["fields"][:5] == fields for e in p[j:j+4]), "message or endpoint")
    names = (["invocation_to_begin"] + (F_EDGES if follower else L_EDGES)
             + ["read_state_to_release", "release_to_resume", "proof_resume_to_return"])
    groups = {}
    local = 0
    intervals = row["intervals"]
    def name(e):
        return ("owner." if e["pid"] == owner else "leader.")+e["event"]
    for stage, a, b in zip(names, p, p[1:]):
        w = intervals[name(a)+":"+name(b)]
        lo, hi = w["lo_ns"], w["hi_ns"]
        need(lo <= hi and w["order_independently_proved"], "clock order")
        if a["pid"] == b["pid"]:
            need(0 <= lo == hi == b["ns"]-a["ns"], "local clock")
            groups[stage] = lo
            local += lo
        else:
            need(stage.endswith("_http"), "unexpected clock crossing")
            groups[stage+"_lo"], groups[stage+"_hi"] = lo, hi
    total = p[-7]["ns"]-p[0]["ns"]
    if follower:
        # Difference of elapsed times. Neither individual direction is a point estimate.
        pair = (p[10]["ns"]-p[3]["ns"])-(p[9]["ns"]-p[4]["ns"])
        need(pair == groups["forward_http_lo"]+groups["response_http_hi"] ==
             groups["forward_http_hi"]+groups["response_http_lo"], "uncancelled clock difference")
        groups["http_pair"] = pair
        local += pair
    need(total == local == row["owner_wait"]["lo_ns"] == row["owner_wait"]["hi_ns"], "sum mismatch")
    wait = row["proof_wait_start"]
    need(wait["pid"] == owner and wait["context"] == row["context"] and wait["epoch"] == row["epoch"]
         and p[0]["ns"] <= wait["ns"] <= p[-8]["ns"], "wait mismatch")
    groups.update(owner_wait=total, begin_to_read_state=p[-10]["ns"]-p[1]["ns"],
                  wait_to_resume=p[-8]["ns"]-wait["ns"], after_owner=p[-1]["ns"]-p[-7]["ns"],
                  schedule=row["schedule_to_reply_ns"], outside_wait=row["schedule_to_reply_ns"]-total)
    for attr in ("response_poll_to_decode", "client_to_dispatch"):
        groups[attr+"_lo"], groups[attr+"_hi"] = row[attr]
    groups["ack_phase"] = groups["leader_step_to_decisive_ack" if follower else "begin_to_decisive_ack"]
    groups["other_local"] = total-groups["ack_phase"]-groups["release_to_resume"]-groups.get("http_pair", 0)
    if follower:
        groups["both_ready_to_submit"] = groups["forward_ready_to_submit"] + groups["response_ready_to_submit"]
        groups["both_envelope_to_step"] = groups["forward_envelope_to_step"] + groups["response_envelope_to_step"]
        groups["other_local"] -= groups["both_ready_to_submit"] + groups["both_envelope_to_step"]
    need(groups["other_local"] >= 0, "negative remainder")
    groups["post_release_start"] = int(wait["ns"] > p[-9]["ns"])
    groups["later_context"] = int(not ack["same_context"])
    return groups

def matched(keys, trait):
    ordered = sorted(keys, key=lambda x: (keys[x][trait], *x[:2]))
    n = len(ordered)
    donors = defaultdict(list)
    # A global middle window can completely omit the faster leader. Use the
    # local §156 sensitivity cohort throughout, without per-ID fallbacks.
    for block, idx, slot in ordered:
        donors[block, slot].append(idx)
    for key, group in donors.items():
        m = len(group)
        donors[key] = sorted(group[(m*40-1)//100:(m*60+99)//100])
    for block, idx, slot in ordered[(n*99+99)//100:]:
        options = donors[block, slot]
        pos = bisect_left(options, idx)
        short = sorted(options[max(0, pos-5):pos+5], key=lambda i: (abs(i-idx), i))[:5]
        need(len(short) == 5 and idx not in short, "no five controls")
        yield (block, idx, slot), [(block, i, slot) for i in short]


def analyze(meta, dest, independent):
    tag = meta["label"]
    roles = {"leader": {}, "follower": {}}
    combined, ids, contexts, acks, labels, cohorts = {}, set(), set(), set(), Counter(), []
    for r in stream(checked(meta["ledger"])):
        need(r["fixture_run_sha256"] == meta["fixture"], "fixture")
        key = (r["block"], r["id"], r["slot"])
        ctx = (r["epoch"], r["context"])
        need(key[:2] not in ids and ctx not in contexts, "duplicate GET")
        ids.add(key[:2])
        contexts.add(ctx)
        acks.add((r["leader_pid"], r["epoch"], r["decisive_ack"]["id"]))
        groups = split(r)
        roles[r["role"]][key] = combined[key] = groups
        labels[f'b{r["block"]}-e{r["epoch"]}-s{r["slot"]}-{r["role"]}-term{r["term"]}'] += 1
        if r["role"] == "follower":
            for j in (2, 8):
                p = r["causal_path"]
                labels[f'ready{j}-{p[j]["event"]}-tid_changed{int(p[j]["tid"] != p[j+1]["tid"])}'] += 1
    need(len(ids) == meta["number"] and len(acks) == independent["unique_decisive_acks"], "coverage")
    checks = 0
    for role, records in roles.items():
        expected = independent["roles"][role]
        for name, value in expected.items():
            total = len(records) if name == "count" else sum(x[name.removesuffix("_sum_ns")] for x in records.values())
            need(total == value, f"independent {role} {name} mismatch")
            checks += 1
        emit(dest/(tag+"-"+role+".csv.gz"),
             (dict(block=b, id=i, slot=s, **z) for (b, i, s), z in records.items()))
    tail_cut = rank([x["schedule"] for x in combined.values()], 99)
    summaries, matches = [], []
    def add(role, scope, rows):
        if not rows:
            return
        for name in rows[0]:
            summaries.append(dict(run=tag, role=role, selection=scope, metric=name,
                                  **stats([x[name] for x in rows])))
    for role, records in roles.items():
        rows = list(records.values())
        add(role, "all", rows)
        add(role, "later", [z for z in rows if z["later_context"]])
        add(role, "same", [z for z in rows if not z["later_context"]])
        add(role, "strict", [z for z in rows if z["schedule"] > tail_cut])
        for b, s in sorted({(b, s) for b, _, s in records}):
            add(role, f"b{b}.s{s}", [z for (x, _, y), z in records.items() if x == b and y == s])
        for trait, source in [("schedule", combined), ("owner_wait", records)]:
            selected, controls, delta = [], [], []
            for key, donors in matched(source, trait):
                if key not in records:
                    continue
                z = records[key]
                pool = [records[a] for a in donors]
                selected.append(z)
                controls.extend(pool)
                # Five times the exact difference from the arithmetic mean, including negative values.
                diff = {m: 5*z[m]-sum(c[m] for c in pool) for m in z}
                parts = ["ack_phase", "release_to_resume", "other_local"]
                if role == "follower":
                    parts += ["both_ready_to_submit", "both_envelope_to_step", "http_pair"]
                need(sum(diff[m] for m in parts) == diff["owner_wait"] and
                     diff["owner_wait"]+diff["outside_wait"] == diff["schedule"], "excess imbalance")
                delta.append(diff)
                matches.append(dict(selection=trait, role=role, block=key[0], id=key[1], slot=key[2],
                                    controls=" ".join(str(a[1]) for a in donors)))
            add(role, trait+".top", selected)
            add(role, trait+".donors", controls)
            add(role, trait+".delta_x5", delta)
    emit(dest/(tag+"-matches.csv"), matches)
    save(dest/(tag+".json"), dict(n=len(ids), unique_ack=len(acks), independent_checks=checks,
         role_epoch_slot_and_ready=labels, p99_ns=tail_cut,
         strict=sum(z["schedule"] > tail_cut for z in combined.values())))
    print(tag, len(ids), len(acks), checks, tail_cut, flush=True)
    return summaries


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    parser.add_argument("independent", type=Path)
    args = parser.parse_args()
    args.out.mkdir()
    results = json.loads(args.independent.read_bytes())["cases"]
    emit(args.out/"stages.csv", (x for meta in inputs()["runs"] for x in analyze(
        meta, args.out, next(v for v in results.values() if v["archive_sha256"] == meta["raw"]["sha256"]
                             and v["ledger_sha256"] == meta["ledger"]["sha256"]))))


if __name__ == "__main__":
    main()
