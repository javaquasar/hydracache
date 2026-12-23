"""Reproduce the compact §156 table from the sealed, already analysed campaign."""
import argparse
import hashlib
import json
from pathlib import Path


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def select(d, *fields):
    return {name: d[name] for name in fields}


def transport(read, row):
    run = row["id"]
    result = {}
    if row["clock"]["rejected"]:
        root = f"h5-01/{run}-staged-01"
        summary = read(root + "/summary.json")
        require(summary["tcp_delivery_attribution"] is False and row["status"] == "technical_stop",
                "cannot infer missing TCP evidence")
        for arm, data in summary["arms"].items():
            metric = data["metrics"]["schedule_to_reply"]
            result[arm] = {"application_only": True, "readiness": data["population"]["readiness"],
                           **select(metric, "p99_ns", "strict_rank_tail", "strict_rank_tail_post")}
    else:
        root = f"h5-01/{run}-prefix-02"
        tails = read(root + "/tail/tail-summary.json")["arms"]
        independent = read(f"coordinator-01/{run}-next-02/summary.json")
        for arm, data in tails.items():
            metric = data["metrics"]["schedule_to_reply"]
            t = metric["strict_rank_tail"]
            require(sum(v["n"] for v in independent[arm].values()) == t["rows"] == 491, "incomplete tail")
            require({k: v["n"] for k, v in independent[arm].items()} == t["outstanding"], "class mismatch")
            entry = {"application_only": False,
                     **select(metric, "p99_ns", "post_reply_poll_majority_in_tail"),
                     "tail": select(t, "rows", "joins", "outstanding", "server_readiness",
                                    "next_poll_within_200us_before_decode_after_reply_poll"),
                     "above_7ms": metric["exceedance_cohorts_ns"]["7000000"],
                     "ordered": independent[arm]}
            if run.startswith("h56r-"):
                proof = read(root + "/strict-identity-check.json")
                delivery = read(root + "/delivery/delivery-summary.json")["arms"][arm]
                strict = delivery["strict_ordered_ack_carrier_rank_tail"]
                require(proof["passed"] and proof["tail_identities"] == 982 and
                        proof["strict_same_id_matches_by_arm"][arm] == strict["rows"] ==
                        independent[arm]["previous_reply_data"]["ordered_with_next_poll_payload"],
                        "ACK witnesses differ")
                entry["all"] = select(delivery["population"], "status", "outstanding_classes")
                entry["ack_carrying_successor"] = {
                    "n": strict["rows"],
                    **select(strict["ordered_boundary_intervals_ns"], "next_poll_to_prior_ack_ns",
                             "prior_ack_to_final_tx_ns", "final_write_completed_to_prior_ack_ns")}
            result[arm] = entry
    require(set(result) == {"A", "B"}, "missing arm")
    for arm in "AB":
        require(result[arm]["p99_ns"] == row["p99_ns"]["all"]["reply_from_schedule"][arm.lower()+"_p99_ns"],
                "H5 and native p99 differ")
    return result


def read_index(read, row, index):
    run = row["id"]
    entry = index[run]
    stats = read("h6-01/" + entry["files"]["cohorts"])
    require(stats["marked_requests"] == entry["complete_marked_requests"] == 49152 and
            stats["tail_count"] == 491 and entry["minimum_path_slack_to_OFF_ns"] > 0 and
            stats["scheduled_reply_p99_ns"] == row["p99_ns"]["all"]["reply_from_schedule"]["b_p99_ns"],
            "H6 observations differ from marked arm")
    slots = {}
    for number, slot in stats["physical_slots"].items():
        tail = slot["cohorts"]["tail_after_p99"]
        excess, = [v for v in stats["tail_same_block_owner_excess"] if v["slot"] == int(number)
                   and v["stage"] == "owner_read_index" and v["block"] == "all"]
        require(tail["count"] == excess["matched_ids"], "missing middle controls")
        slots[number] = {"role": slot["role"],
                         "all": select(slot["cohorts"]["all"], "count", "batched_ack",
                                       "owner_or_remote_leader_overlap_definite"),
                         **select(tail, "count", "batched_ack", "owner_health_overlap", "owner_probe_end_unobserved",
                                  "leader_probe_end_unobserved", "owner_or_remote_leader_overlap_definite"),
                         "read_index_excess_p50_ns": excess["excess_p50"]}
    require(sum(s["count"] for s in slots.values()) == 491, "H6 slots do not reconcile")
    effects = {k: {"original": v["observed_exceedances"],
                   "read_index": v["one_interval_replacements"]["owner_read_index"]}
               for k, v in stats["historical_sensitivity_ns"].items()}
    report = {"marked_gets": 49152, "tail": slots, "sensitivity_ns": effects,
              "slack_to_OFF_ns": entry["minimum_path_slack_to_OFF_ns"]}
    if row["clock"]["complete"]:
        io = read(f"coordinator-01/{run}-io-01/summary.json")
        report["member_io"] = select(io, "claim", "reasons")
    return report


def assemble(root):
    sources = {}

    def read(name):
        raw = (root / name).read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        require(sources.setdefault(name, digest) == digest, "input changed during replay")
        return json.loads(raw)

    registry = read("coordinator-01/ax42-registry.json")
    require(sources["coordinator-01/ax42-registry.json"] ==
            "11603899dac81f2d648f92235395bee4ea2645418de207ddbb4026212572dd90",
            "expected the closed §156 campaign registry")
    require(registry["closed_to_further_runs"] and not registry["admit_ab"] and not registry["qualification"],
            "wrong scope")
    attempts = registry["attempts"]
    require(len(attempts) == 11 and len({(r["scope"], r["id"]) for r in attempts}) == 11 and
            sum(r["measured"] for r in attempts) == registry["measured_including_calibration"] == 794624,
            "incomplete campaign")
    fix = read("fixture-01/compact-observations.json")
    index = {x["attempt"]: x for x in read("h6-01/runs-index.json")["runs"]}
    results = []
    for row in attempts:
        out = select(row, "id", "scope", "measured", "status", "tar_sha256")
        results.append(out)
        if not row["measured"]:
            continue
        if "clock" in row:
            out["tcp"] = select(row["clock"], "complete", "raw", "rejected", "widest_accepted_ns")
        if row["measured"] != 98304:
            continue
        out.update(select(row, "p99_ns", "outside"))
        if row["profile"] == "instrumented":
            out["h5"] = transport(read, row)
            out["h6"] = read_index(read, row, index)
    require(sum("h6" in r for r in results) == 5 and sum("p99_ns" in r for r in results) == 8,
            "wrong observations")
    return {"schema_version": 1, "section": "156", "scope": "stock socket diagnostics only",
            "qualification": False, "admit_ab": False, "attempts": results,
            "placement_across_restarts": {k: v["placement"] for k, v in fix["variant_comparisons"].items()},
            "sources_sha256": sources}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    data = assemble(args.root)
    with args.output.open("x", encoding="utf-8", newline="\n") as out:
        json.dump(data, out, sort_keys=True, indent=2)
        out.write("\n")
    print("Verified", len(data["attempts"]), "attempts from", len(data["sources_sha256"]), "inputs")
