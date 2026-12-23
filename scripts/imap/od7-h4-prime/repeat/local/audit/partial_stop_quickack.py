"""Reconcile SDK counters against successful GETs in a partially completed block."""
import argparse
from collections import Counter
import json
from pathlib import Path
import tarfile

from local_audit import check, sha
from partial_stop import replay


def reconcile(path):
    checked = replay(path)
    with tarfile.open(path, "r:gz") as archive:
        pins = {}
        for line in archive.extractfile("SHA256SUMS").read().decode().splitlines():
            pin, name = line.split(maxsplit=1)
            pins[name.lstrip("*")] = pin

        def document(name):
            raw = archive.extractfile(name).read()
            check(sha(raw) == pins[name], "file differs from primary hash")
            return json.loads(raw)

        verdict = checked["verdict"]
        result = []
        for row in checked["blocks"]:
            index = row["index"]
            block_name = f"block-{index:03}"
            block = document(f"evidence/{block_name}.json")
            for period in row["phases"]:
                if period not in {"warmup", "measurement"}:
                    raise ValueError(period)
                window = f"{block_name}-{period}"
                counter = document(f"evidence/quickack-{window}.json")
                check(counter["window"] == window and counter["map_sha256"] == verdict["map_sha256"]
                      and counter["reference_sha256"] == verdict["reference_sha256"]
                      and counter["quickack_variant"] == "E", "wrong QuickACK receipt")
                phase = block[period]["phase"]
                ok = Counter(op["owner_slot"] for op in phase["attempts"] if op["issue"] is None
                             and op["primary"]["issue"] is None and op["primary"]["reply_ns"] is not None)
                check(sum(ok.values()) == row["phases"][period]["successful"], "GET success count drift")
                check([r["slot"] for r in counter["slots"]] == [0, 1, 2], "wrong QUICKACK slots")
                slots = []
                for item in counter["slots"]:
                    slot = item["slot"]
                    check(item["variant"] == "E", "wrong QUICKACK slot variant")
                    deltas = {}
                    for category in ("value", "window_update"):
                        before, after = (item[b][category] for b in ("before", "after"))
                        delta = {key: after[key] - before[key] for key in ("attempts", "successes", "failures",
                                                                        "skipped", "unbound")}
                        check(delta["attempts"] == delta["successes"] and delta["failures"] == delta["unbound"] == 0
                              and min(delta.values()) >= 0, "QUICKACK option call failed")
                        deltas[category] = delta
                    check(deltas["value"]["successes"] == ok[slot], "Value QUICKACK differs from successful GETs")
                    slots.append(dict(slot=slot, successful_get=ok[slot], registered_value_count=item["expected_values"],
                                      receipt_passed=item["passed"], **deltas))
                result.append(dict(window=window, slots=slots, receipt_passed=counter["passed"],
                                   incomplete_window=sum(ok.values()) != counter["planned"]))
    return dict(qualification=False, archive_sha256=checked["archive_sha256"], attempt=checked["attempt"],
                windows=result)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("archive", type=Path)
    cli.add_argument("--result", required=True, type=Path)
    args = cli.parse_args()
    result = reconcile(args.archive)
    with args.result.open("x", encoding="utf-8") as file:
        json.dump(result, file, indent=2, sort_keys=True)
        file.write("\n")
    print(result["attempt"], len(result["windows"]), "counter windows checked")
