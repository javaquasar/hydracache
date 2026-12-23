"""Audit raw server evidence in the stopped server-only trial."""
import argparse
from collections import Counter
import json
from pathlib import Path

from local_audit import check, members, read, server_window, verify_ids


def replay(path):
    data, files = members(path)
    receipt = read(data, "receipt.json")
    verdict = read(data, "evidence/verdict.json")
    check(receipt["exit_code"] != 0 and not verdict["passed"] and receipt["mask"] == "server",
          "expected a stopped server-only trial")
    raw = [data[f"raw/member-{slot}/od7-read-trace.tsv"] for slot in range(3)]
    before, epoch, windows, seen = [0, 0, 0], 0, [], set()
    for i in range(verdict["attempted_blocks"]):
        block = read(data, f"evidence/block-{i:03}.json")
        window = block["measurement"]
        ops = {op["id"]: op for op in window["phase"]["attempts"] if op["issue"] is None
               and op["primary"]["issue"] is None and op["primary"]["reply_ns"] is not None}
        marked = block["marked"]
        bridges = {}
        kind = "disabled"
        if marked and block["passed"]:
            bridges = verify_ids(window, ops, "server", seen, None)
            kind = "client_to_server"
        elif marked:
            check(window.get("request_identities") is None, "partial bridge available, check direct binding")
            dispatches = [r for r in block["server_marks"]["rows"] if r["event"] == "hc2_dispatch"]
            by_slot = Counter(r["slot"] for r in dispatches)
            check(by_slot == Counter(op["owner_slot"] for op in ops.values()), "partial role totals differ")
            bridges = {n: dict(generation=int(row["fields"][0]), correlation=int(row["fields"][1]))
                       for n, row in enumerate(dispatches)}
            joined = set()
            for row, bridge in zip(dispatches, bridges.values(), strict=True):
                key = bridge["generation"], bridge["correlation"]
                check(key[0] == 75001 + row["slot"] and key[1] > 0 and key not in seen and key not in joined,
                      "invalid partial raw dispatch identity")
                joined.add(key)
            kind = "server_only_with_matching_success_counts_by_slot"
        epoch, before, types, count, sends = server_window(block, marked, bridges, epoch, before, raw)
        windows.append(dict(index=i, arm=block["arm"], marked=marked, passed=block["passed"], joins=count,
                            successful=len(ops), raw_events=types, binding=kind, sends=sends))
    check(before == list(map(len, raw)), "unaccounted raw data")
    return dict(qualification=False, archive_files_checked=files, attempt=receipt["tag"], windows=windows)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("archive", type=Path)
    cli.add_argument("--result", required=True, type=Path)
    args = cli.parse_args()
    result = replay(args.archive)
    with args.result.open("x", encoding="utf-8") as file:
        json.dump(result, file, indent=2, sort_keys=True)
        file.write("\n")
    print(result["attempt"], len(result["windows"]), "counter windows checked")
