"""Verify independent binding to the §161 ordered request plan."""
import argparse
from copy import deepcopy
import json
from pathlib import Path

if __package__:
    from .local_audit import check, map_digest, members, read, sha
else:
    from local_audit import check, map_digest, members, read, sha


BLOCK = ("name", "phase", "count", "prefix", "dispatch")
SLOT = ("id", "owner", "endpoint", "partitions", "operation", "use_index", "predecessors")


def compact(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode()


def rust_block(value):
    block = {k: value[k] for k in BLOCK}
    block["dispatch"] = dict(sorted(value["dispatch"].items()))
    if "arm" in block["dispatch"]:
        block["dispatch"]["arm"] = dict(sorted(block["dispatch"]["arm"].items()))
    return block


def verified_previous(work, mask, order, shape):
    short = shape == "short"
    reverse = order in {"BAAB", "BAABABBA"}
    check(not (short and reverse), "historical short controls were forward only")
    step = "rshort-02" if short else "rplain-01"
    prefix = "short" if short else "plain"
    historical_mask = "both" if mask == "off" else mask
    ident = f"{prefix}-e-linux-{historical_mask}-{2 if reverse else 1}-p"
    path = work / (step + "-p") / "attempts" / ident / "archive"
    exported = path / "data/export-receipt.json"
    transfer = json.loads((path / "verified-transfer.json").read_bytes())
    raw = exported.read_bytes()
    check(sha(raw) == transfer["manifest_sha256"], "old export manifest hash differs")
    export = json.loads(raw)["files"]
    def registered(name):
        body = (path / "data" / name).read_bytes()
        check(sha(body) == export[name]["sha256"], "historical export hash differs")
        return json.loads(body)
    prior = registered("evidence/owners-reference.json")["reference"]
    slots = registered("evidence/plan.json")["slots"]
    return prior, slots, ident, transfer["archive_sha256"]


def check_reference(new, previous_work, mask, order, shape, measured_slots=None):
    """Check a native registration before launch. Measured slots are optional after launch."""
    old, slots, ident, archive_sha = verified_previous(previous_work, mask, order, shape)
    check(old["map_sha256"] == new["map_sha256"] == map_digest(old) == map_digest(new),
          "historical map differs")
    for field in ("leader_slot", "owners", "roster", "cpu", "quickack_variant"):
        check(old[field] == new[field], "historical reference binding differs")
    if measured_slots is not None:
        check(slots == measured_slots, "executed full slot list differs from §161")
    ordered = [{k: s[k] for k in SLOT} for s in slots]
    comparison = []
    check(len(old["blocks"]) == len(new["blocks"]) == 2 * len(order), "block count changed")
    for left, right in zip(old["blocks"], new["blocks"], strict=True):
        historical = rust_block(left)
        current = rust_block(right)
        expected = deepcopy(historical)
        dispatch = expected["dispatch"]
        check(dispatch["namespace_isolated"] is True, "unexpected historical namespace")
        dispatch["namespace_isolated"] = False
        declared = ["namespace_isolated"]
        if mask == "off":
            dispatch["observation_sensors"] = "off"
            dispatch["server_request_events_observed"] = False
            dispatch["sdk_request_stages_observed"] = False
            dispatch["arm"]["marked"] = False
            declared.extend(["observation_sensors", "arm.marked",
                             "sdk_request_stages_observed", "server_request_events_observed"])
            if shape == "full":
                dispatch["stage"] = "aa"
                declared.append("stage")
        check(current == expected, "unexpected registered block difference " + right["name"])
        name = right["name"]
        before = old["plans"][name]
        after = new["plans"][name]
        values = {k for k in before if k != "schedule_sha256"}
        check(values == {"ordered_keys_sha256", "ordered_endpoints_sha256",
                         "k_histogram_by_endpoint", "terminal_ids_by_endpoint"}
              and all(before[k] == after[k] for k in values), "key, endpoint or k mismatch")
        windows = ordered[:right["count"]]
        check(len(windows) == right["count"], "wrong slot count")
        for plan, block in ((before, historical), (after, current)):
            check(sha(compact([block, windows])) == plan["schedule_sha256"], "schedule SHA does not reproduce")
        comparison.append(dict(block=name, prior_sha256=before["schedule_sha256"],
                               current_sha256=after["schedule_sha256"], declared_fields=declared,
                               ordered_keys_sha256=after["ordered_keys_sha256"],
                               ordered_endpoints_sha256=after["ordered_endpoints_sha256"]))
    return dict(qualification=False, historical_attempt=ident, historical_archive_sha256=archive_sha,
                window_comparisons=comparison, checked_measured_slots=measured_slots is not None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("previous_work", type=Path)
    parser.add_argument("--result", required=True, type=Path)
    args = parser.parse_args()
    data, _ = members(args.archive)
    receipt = read(data, "receipt.json")
    result = check_reference(read(data, "reference.json"), args.previous_work, receipt["mask"],
                             receipt["order"], receipt["shape"], read(data, "evidence/plan.json")["slots"])
    with args.result.open("x", encoding="utf-8") as file:
        json.dump(result, file, indent=2, sort_keys=True)
        file.write("\n")
    print("PASS", len(result["window_comparisons"]), "windows")


if __name__ == "__main__":
    main()
