"""Report the exact historical replay and results from two model prefixes."""

import argparse
from collections import Counter
import gzip
import hashlib
import json
from pathlib import Path

from h6_archive import verify
from h6_prefix import check_block, load_block, model_prefix


HISTORICAL_LEDGER_SHA = "cef03e2ae295a6c84f8b396dbefcb35ce4b5b37461b989aa77de9bcb616a40ec"
HISTORICAL_FIXTURE_SHA = "ebaedc4cab1525f9aaa766f00ba22b7535b2a2c9800576872040d36f7ec68b91"


def history(report_dir):
    summary = json.loads((report_dir / "summary.json").read_bytes())
    blocks = {}
    seen = set()
    later = []
    digest = hashlib.sha256()
    if "issue" in summary or summary["fixture_run_sha256"] != HISTORICAL_FIXTURE_SHA:
        raise ValueError("unexpected historical replay fixture")
    with gzip.open(report_dir / "requests.jsonl.gz", "rb") as f:
        for record in f:
            digest.update(record)
            row = json.loads(record)
            if "issue" in row:
                raise ValueError("unresolved historical H6 path")
            coordinate = (row["block"], row["id"])
            if coordinate in seen or row["fixture_run_sha256"] != HISTORICAL_FIXTURE_SHA:
                raise ValueError("duplicate or crossed historical GET")
            seen.add(coordinate)
            block = blocks.setdefault(row["block"], Counter())
            block[row["role"]] += 1
            if not row["decisive_ack"]["same_context"]:
                later.append(coordinate)
    if digest.hexdigest() != HISTORICAL_LEDGER_SHA or seen != {(b, i) for b in (1, 2, 4, 7) for i in range(12288)}:
        raise ValueError("unexpected historical replay ledger")
    return {"get_count": len(seen), "blocks": blocks, "fixture_sha256": HISTORICAL_FIXTURE_SHA,
            "ledger_uncompressed_sha256": digest.hexdigest(), "later_context_release_ids": later}


def report(input_dir, replay_dir, dest):
    source = verify(input_dir)
    historical = history(replay_dir)
    dest.mkdir(parents=True, exist_ok=False)
    case = load_block(input_dir, 1)
    experiments = {}
    for count in (64, 5000):
        model = model_prefix(case, count)
        summary = {}
        # Deterministic gzip metadata keeps replay artifacts directly comparable.
        with (dest / f"model-{count}.jsonl.gz").open("xb") as target:
            with gzip.GzipFile(fileobj=target, mode="wb", filename="", mtime=0) as stream:
                def emit(row):
                    stream.write((json.dumps(row, separators=(",", ":"), sort_keys=True) + "\n").encode())
                result = check_block(model, emit, issued_count=count)
                summary.update(issued=result["issued"], coverage=result["coverage"],
                               later_context_acks=result["later_context_acks"])
        summary["source_block"] = 1
        summary["sha256"] = hashlib.sha256((dest / f"model-{count}.jsonl.gz").read_bytes()).hexdigest()
        experiments[str(count)] = summary
    result = {"scope": "historical replay and shortened model copies", "source": source,
              "history": historical, "prefix_models": experiments,
              "new_measurements": False, "causal_trace_in_191": False}
    (dest / "report.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"history": historical, "prefix_models": experiments}, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inputs", type=Path, required=True)
    parser.add_argument("--historical", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    report(args.inputs, args.historical, args.out)
