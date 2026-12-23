"""Descriptive context for slow GETs. Block counters do not timestamp an individual ACK."""

import argparse
from collections import Counter
from pathlib import Path

import campaign as c
from analyse import placement


def contextualize(path, spec):
    proof = c.read(path / "archive/verified-transfer.json")
    record = c.read(path / "analysis.json")
    root = path / "archive/data"
    seal = c.read(root / "export-receipt.json")
    c.need(c.file_sha(root / "export-receipt.json") == proof["manifest_sha256"]
           and c.file_sha(path / "archive/evidence.tar.gz") == proof["archive_sha256"]
           and spec == c.read(root / "attempt-receipt.json")["attempt"]
           and seal["key"] == spec["attempt_id"] and seal["scope"] == spec["scope"], "wrong raw evidence")

    def get(name):
        key = "evidence/" + name + ".json"
        data = (root / key).read_bytes()
        c.need(c.digest(data) == seal["files"][key]["sha256"], "raw digest " + name)
        return c.load(data)

    gaps = placement(get("plan")["slots"])
    slow = []
    windows = []
    for index, label in enumerate(spec["order"]):
        block = get(f"block-{index:03}")
        raw = block["measurement"]
        rows = raw["phase"]["attempts"]
        marked = block["marked"]
        polls = {r["id"]:r for r in get(f"owners-block-{index:03}-measurement-poll-successors")["rows"]} if marked else {}
        c.need(len(polls) == (len(rows) if marked else 0), "observer coverage")
        counts = record["fixed_owners"]["windows"][f"block-{index:03}-measurement"]["quickack"]
        ranks, pauses = Counter(), Counter()
        for row in rows:
            i, slot = row["id"], row["endpoint_slot"]
            ranks[slot] += 1
            reply = row["primary"]["reply_ns"]
            elapsed = reply - row["scheduled_ns"]
            if elapsed < 25_000_000:
                continue
            pauses[slot] += 1
            poll = polls.get(i)
            c.need(not poll or poll["endpoint"] == slot, "poll owner")
            call = row["primary"]["start_ns"]
            observation = None if not poll else dict(generation=poll["generation"], correlation=poll["correlation"],
                successor_id=poll["successor_id"], before_poll_ns=poll["poll_ns"] - call,
                poll_to_decode_ns=poll["decoded_ns"] - poll["poll_ns"], after_decode_ns=reply - poll["decoded_ns"])
            slow.append(dict(block=index, label=label, id=i, slot=slot, endpoint_rank=ranks[slot], k=gaps[i],
                             reply_ns=elapsed, before_sdk_ns=call-row["scheduled_ns"], observed=observation))
        for slot in range(3):
            q = counts[str(slot)]["window_update"]
            windows.append(dict(block=index, label=label, slot=slot, get=ranks[slot], operations_ge_25ms=pauses[slot],
                                skipped=q["skipped"], successes=q["successes"]))
    return dict(attempt_id=spec["attempt_id"], scope=spec["scope"], policy=spec["quickack_variant"],
                mode=spec["arm_a"]["generator"], archive_sha256=proof["archive_sha256"],
                slow=slow, windows=windows, over_40ms=sum(r["reply_ns"] > 40_000_000 for r in slow),
                terminal_over_40ms=sum(r["reply_ns"] > 40_000_000 and r["k"] is None for r in slow))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("scope", type=Path)
    cli.add_argument("output", type=Path)
    cli.add_argument("--first", type=int, default=0)
    cli.add_argument("--last", type=int, default=19)
    args = cli.parse_args()
    reg = c.read(args.scope / "registration.json")
    c.need(0 <= args.first <= args.last < len(reg["attempts"]), "row interval")
    results = []
    for spec in reg["attempts"][args.first:args.last+1]:
        name = spec["attempt_id"]
        attempt = args.scope / "attempts" / name
        report = contextualize(attempt, spec)
        results.append(report)
        print(name, len(report["slow"]), report["over_40ms"], report["terminal_over_40ms"],
              [sum(w["skipped"] + w["successes"] for w in report["windows"] if w["label"] == label)
               for label in "AB"], flush=True)
    c.save(args.output, dict(registration_sha256=c.file_sha(args.scope / "registration.json"), rows=results))
