"""Count work and mark coverage in a stopped local GET trial."""
import argparse
from collections import Counter
import json
from pathlib import Path

from local_audit import check, members, read, sha


def replay(path):
    bodies, count = members(path)
    receipt = read(bodies, "receipt.json")
    verdict = read(bodies, "evidence/verdict.json")
    check(receipt["exit_code"] != 0 and not verdict["passed"], "expected a stopped fixture")
    blocks = []
    for name in sorted(
        n for n in bodies if n.startswith("evidence/block-") and n.endswith(".json")
    ):
        block = read(bodies, name)
        row = dict(index=block["index"], arm=block["arm"], passed=block["passed"], issue=block["issue"],
                   phases={})
        for period in ("warmup", "measurement"):
            if not isinstance(block[period], dict) or "phase" not in block[period]:
                continue
            window = block[period]
            phase = window["phase"]
            attempts = {r["id"]: r for r in phase["attempts"]}
            check(len(attempts) == len(phase["attempts"]), "duplicate attempt ID")
            served = {n for n, op in attempts.items() if op["issue"] is None and op["primary"]["issue"] is None
                      and op["primary"]["reply_ns"] is not None}
            marks = window.get("transport")
            ids = Counter(r["id"] for r in marks["rows"]) if marks is not None else None
            if ids is not None:
                check(ids.keys() <= set(attempts), "unbound SDK stage")
            failed = {str(n): op["issue"] or op["primary"]["issue"] for n, op in attempts.items()
                      if op["issue"] is not None or op["primary"]["issue"] is not None}
            row["phases"][period] = dict(planned=phase["planned"], issued=len(attempts), successful=len(served),
                                        released=len(window["releases"]), reaped=len(window["reaps"]),
                                        terminal_failures=failed, first_failure_id=phase["first_failure_id"],
                                        producer_terminal=window["timer"]["producer_terminal"],
                                        fully_observed_successes=len(served & ids.keys()) if ids is not None else None,
                                        duplicate_sdk_ids=sum(n-1 for n in ids.values()) if ids is not None else None,
                                        sdk_rows=sum(ids.values()) if ids is not None else None)
        blocks.append(row)
    check(verdict["attempted_blocks"] == len(blocks), "verdict block count")
    with path.open("rb") as file:
        import hashlib
        archive_sha = hashlib.file_digest(file, "sha256").hexdigest()
    return dict(qualification=False, archive_sha256=archive_sha, files_checked=count,
                attempt=receipt["tag"], native_exit=receipt["native_exit"], verdict=verdict,
                receipt_sha256=sha(bodies["receipt.json"]), blocks=blocks)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("archive", type=Path)
    cli.add_argument("--result", required=True, type=Path)
    args = cli.parse_args()
    result = replay(args.archive)
    with args.result.open("x", encoding="utf-8") as file:
        json.dump(result, file, indent=2, sort_keys=True)
        file.write("\n")
    print(result["attempt"], len(result["blocks"]), "blocks, archive verified")
