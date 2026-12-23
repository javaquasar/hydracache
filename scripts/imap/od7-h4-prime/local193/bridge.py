"""An explicitly synthetic time window over marked §156 IDs, never a new receipt."""
from collections import Counter
from dataclasses import replace
import gzip
import json

from c1_prefix import ROOT, SIZE, digest, require, validate_dispatch
import h6_archive
import h6_prefix

INPUT = ROOT / "section-193/h6/inputs"
WARM, END = 2_000_000_000, 5_000_000_000
MODEL_SHA = "d80dd652072ec9e3f0e975f1bae21708c437f444dd9fc32bed5e9fbd5643203d"


def model_plan(original):
    # §156 B block 1 repeats a 271-partition cycle. Keep the actual prefix unchanged.
    cycle = original["slots"][:271]
    slots = [dict(cycle[i % 271], id=i, use_index=i//271) for i in range(SIZE)]
    require(slots[:len(original["slots"])] == original["slots"], "source plan mismatch")
    return dict(original, slots=slots)


def fingerprint(plan):
    return digest(json.dumps(plan, sort_keys=True, separators=(",", ":")).encode())


def bind(case, emit):
    require(fingerprint(case.plan) == MODEL_SHA, "full model plan hash")
    m = case.block["measurement"]
    checked = validate_dispatch(m["phase"], m, case.plan["slots"], warm_ns=WARM, end_ns=END)
    counts = Counter()

    def collect(row):
        done = m["phase"]["attempts"][row["id"]]["done_ns"]
        phase = "warm" if done < WARM else "scored" if done < END else "drained"
        counts[phase] += 1
        emit(row)

    summary = h6_prefix.check_block(case, collect, issued_count=checked["issued"])
    require(all(counts[k] == checked[k] for k in ("warm", "scored", "drained")), "H6 phase counts")
    return dict(scope="model only, section-156 block 1", release_eligible=False,
                synthetic_plan_sha256=MODEL_SHA, warm_ns=WARM, end_ns=END,
                window=checked, roles=summary["coverage"], later_context_acks=summary["later_context_acks"])


def prepare():
    h6_archive.verify(INPUT)
    source = h6_prefix.load_block(INPUT, 1)
    require(source.block["plan_sha256"] == digest((INPUT/"evidence/plan.json").read_bytes()),
            "historical plan hash")
    original = source.block["measurement"]
    n = next(i+1 for i, row in enumerate(original["phase"]["attempts"]) if row["done_ns"] >= END)
    case = h6_prefix.model_prefix(source, n)
    m = case.block["measurement"]
    # Synthesize the stop after reaping the last issued request. Preserve event clocks.
    m["releases"] = original["releases"][:n]
    m["reaps"] = original["reaps"][:n]
    m["window_end_ns"] = m["reaps"][-1]["reaped_ns"]
    m["active_at_window_end"] = 0
    m["phase"].update(planned=SIZE, elapsed_ns=m["window_end_ns"])
    return replace(case, plan=model_plan(source.plan))


def replay():
    case = prepare()
    ids = []
    # The truncated view changes session neighbours. Compare the causal path itself.
    fields = ("block", "arm", "id", "slot", "generation", "correlation", "context",
              "owner_pid", "leader_pid", "role", "partition", "term", "quorum_index",
              "decisive_ack", "causal_path", "owner_wait", "schedule_to_reply_ns")
    with gzip.open(INPUT.parent/"historical-01/requests.jsonl.gz") as ledger:
        def accept(row):
            historical = json.loads(next(ledger))
            view = json.loads(json.dumps({key: row[key] for key in fields}))
            require(all(view[key] == historical[key] for key in fields), "historical path mismatch")
            ids.append(row["id"])

        result = bind(case, accept)
    result["paths_equal_to_full_reader"] = len(ids)
    require(ids == list(range(result["window"]["issued"])), "joined ID order")
    case.plan["slots"][-1]["owner"] = 9
    try:
        bind(case, lambda _: None)
    except ValueError as exc:
        require(str(exc) == "full model plan hash", "wrong reason")
        result["unused_suffix_change_rejected"] = True
    else:
        raise AssertionError("accepted a modified unused plan slot")
    return result


if __name__ == "__main__":
    print(json.dumps(replay(), indent=2))
