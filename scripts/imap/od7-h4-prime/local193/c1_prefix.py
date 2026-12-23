"""OD-7 §193. Offline, pinned §191 serial owner GET receipts. No H6 inference."""
import hashlib
import json
from pathlib import Path
import tarfile

ROOT = Path("target/od7-pipeline-075")
TIMELINE = "2eafd249f311f29020114235b38baa32cbf1b4b3455bb969136f75851464ff82"
SIZE = 100_000


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def digest(blob):
    return hashlib.sha256(blob).hexdigest()


def read_attempt(ref):
    folder = ROOT / "section-191"
    manifest = folder / ref["manifest"]
    raw = manifest.read_bytes()
    require(digest(raw) == ref["sha256"], "manifest pin")
    entries = {}
    for line in raw.decode().splitlines():
        h, name = line.split("  ", 1)
        require(name not in entries, "duplicate manifest entry")
        entries[name] = h
    require(len(entries) == ref["count"], "manifest count")
    keep = {}
    with tarfile.open(manifest.with_suffix(".tar.gz"), "r|gz") as archive:
        for member in archive:
            if member.isdir():
                continue
            key = member.name
            require(member.isfile() and key in entries, "unexpected file")
            data = archive.extractfile(member).read()
            require(digest(data) == entries.pop(key), "archive digest")
            if key.startswith(("./c1-off/", "./results/ready-")) or key in ("./exit", "./grid.json"):
                keep[key[2:]] = data
    require(not entries, "incomplete archive")
    return keep


def validate_dispatch(ledger, dispatch, slots, *, warm_ns=2_000_000_000, end_ns=32_000_000_000):
    rows = ledger["attempts"]
    n = len(rows)
    require(0 < warm_ns < end_ns and 0 < n < len(slots) == ledger["planned"] == SIZE,
            "prefix length")
    require(ledger["first_failure_id"] is None and ledger["peak_active"] == 1, "failed or concurrent")
    releases, reaps = dispatch["releases"], dispatch["reaps"]
    require(len(releases) == n == len(reaps), "missing or surplus dispatch")
    close, elapsed = dispatch["window_end_ns"], ledger["elapsed_ns"]
    require(end_ns <= close <= elapsed, "controller window")
    done = reaped = warm = scored = drained = 0
    by_slot = [0, 0, 0]
    for i, (row, release, reap) in enumerate(zip(rows, releases, reaps, strict=True)):
        slot = slots[i]
        rpc = row["primary"]
        require(row["id"] == release["id"] == reap["id"] == slot["id"] == i, "ID gap or duplicate")
        require(slot["operation"] == "get" and slot["owner"] in (0, 1, 2)
                and slot["owner"] == slot["endpoint"] == row["owner_slot"] == row["endpoint_slot"],
                "owner or endpoint")
        require(row["issue"] is None and rpc["issue"] is None and row["restore"] is None,
                "unsuccessful GET")
        require(release["sequence"] == 2*i and reap["sequence"] == 2*i+1, "concurrent issue")
        require(row["scheduled_ns"] == done and reaped <= release["decision_ns"]
                <= row["released_ns"] <= row["permit_ns"] < end_ns, "C1 scheduling")
        wake = release["wake_ns"]
        require((wake is None and release["wake_kind"] == "closed") or
                (i == 0 and release["wake_kind"] == "slept"
                 and release["decision_ns"] <= wake <= row["released_ns"]), "wake order")
        done, reaped = row["done_ns"], reap["reaped_ns"]
        require(row["permit_ns"] <= row["worker_start_ns"] <= row["key_ready_ns"]
                <= rpc["start_ns"] <= rpc["reply_ns"] <= done <= reaped <= elapsed, "GET clocks")
        if done < warm_ns:
            warm += 1
        elif done < end_ns:
            scored += 1
            by_slot[slot["owner"]] += 1
        else:
            drained += 1
    active = dispatch["active_at_window_end"]
    require(active in (0, 1) and (reaped <= close if not active else
            rows[-1]["released_ns"] <= close <= reaped), "drain sequence")
    require(warm >= 4 and scored >= 20, "too few completed GET")
    require(drained == 1 and done >= end_ns, "last completion before close")
    return dict(issued=n, warm=warm, scored=scored, drained=drained, unused=SIZE-n,
                by_slot=by_slot, close_overshoot_ns=done-end_ns)


def verify_plan(plan, phase, grid):
    placement = plan["placement"]
    profile = phase["profile"]
    leader = grid["leader_slot"]
    require(phase["schema_version"] == 1 and phase["mode"] == "closed"
            and phase["in_flight_limit"] == 1 and phase["offered_ops_per_sec"] is None
            and phase["measurement"]["stop_reason"] is None, "profile")
    require(profile["run_id"] == grid["registration_sha256"] and profile["placement"] == placement
            and profile["seed"] == plan["seed"] == 75007
            and profile["payload_bytes"] == plan["payload_bytes"] == 128
            and (plan["family"], plan["route"], plan["phase"]) == ("read", "owner", "c1-off"),
            "registration mismatch")
    primary = placement["primary"]
    require(placement["leader"]["node_id"] == grid["members"][leader]["node_id"]
            and placement["leader"]["term"] == grid["term"] == 1 and grid["quorum_ok"]
            and len(primary) == len(plan["keys"]) == 271
            and primary == [r["primary"] for r in grid["owners"]], "role or map")
    counts = [0]*271
    require(len(plan["slots"]) == SIZE, "short plan")
    for i, slot in enumerate(plan["slots"]):
        part, = slot["partitions"]
        require(0 <= part < 271 and i == slot["id"] and slot["operation"] == "get"
                and slot["owner"] == slot["endpoint"] == primary[part]
                and slot["use_index"] == counts[part] and not slot["predecessors"], "invalid plan slot")
        counts[part] += 1
    require(max(counts)-min(counts) <= 1, "uneven partition count")


def inspect(files, ref):
    def read(name):
        return json.loads(files["c1-off/"+name+".json"])
    phase, plan, grid = read("phase"), read("plan"), json.loads(files["grid.json"])
    preload = read("preload")
    plan_hash = digest(files["c1-off/plan.json"])
    require(plan_hash == phase["plan_sha256"] == preload["plan_sha256"], "plan hash")
    verify_plan(plan, phase, grid)
    require(preload["confirmed"] == list(range(271)) and preload["failure"] is None, "preload")
    for i in range(3):
        receipt = json.loads(files[f"results/ready-{i}.json"])
        require(receipt["slot"] == i and receipt["registration_sha256"] == phase["profile"]["run_id"],
                "registration")
    for name in ("before", "after", "after-readback"):
        edge = read(name)
        require(edge["placement"] == plan["placement"] and len(edge["status"]) == 3
                and all(s["leader"] == plan["placement"]["leader"]["node_id"]
                        and s["term"] == 1 and s["quorum"] is True for s in edge["status"]), "role changed")
    m = phase["measurement"]
    pre, post = read("state-before"), read("state-after")
    keys = pre["keys"]
    require(len(keys) == 271 and keys == post["keys"], "readback")
    for i, key in enumerate(keys):
        require(key["partition"] == i and key["owner"] == plan["placement"]["primary"][i]
                and not key["has_expiry"] and key["key"] == digest(plan["keys"][i][0].encode()), "key")
    ledger = m["ledger"]
    start = m["clock"]["start_mono_ns"]
    require(pre["finish_ns"] <= start == ref["phase_origin_ns"]
            and start + ledger["elapsed_ns"] <= post["started_ns"], "readback time")
    rows = ledger["attempts"]
    require(len(rows) == ref["issued"] and rows[-1]["done_ns"] == ref["last_completion_ns"],
            "timeline cross-check")
    for row, slot in zip(rows, plan["slots"]):
        require(row["observed_value_sha256"] == keys[slot["partitions"][0]]["value"], "value digest")
    result = dict(attempt=ref["attempt"], plan_sha256=plan_hash, source_status=ref["status"],
                  h6="absent", causal_paths=0, issued=len(rows), leader=grid["leader_slot"])
    try:
        checked = validate_dispatch(ledger, m["dispatch"], plan["slots"])
    except ValueError as exc:
        require(ref["attempt"] == "15" and int(files["exit"]) == 1
                and str(exc) == "last completion before close", f"unexpected rejection: {exc}")
        return dict(result, closed=False, reason=str(exc), short_ns=32_000_000_000-rows[-1]["done_ns"])
    require(checked["scored"] == ref["scored"] and checked["by_slot"] ==
            [r["count"] for r in ref["by_slot"]] and int(files["exit"]) == 0, "accepted counts")
    return dict(result, closed=True, **checked)


def replay():
    raw = (ROOT / "section-192/c1/timeline-01.json").read_bytes()
    require(digest(raw) == TIMELINE, "timeline pin")
    index = json.loads(raw)
    expected = {f"{i:02}" for i in range(1,19) if i != 16}
    refs = {r["attempt"]: r for r in index["attempts"]}
    require(set(refs) == expected, "attempt set")
    manifest = {r["manifest"]: r for r in index["inputs"]}
    results = [inspect(read_attempt(manifest[f"attempt-{i}.sha256"]), refs[i]) for i in sorted(refs)]
    require([r["attempt"] for r in results if not r["closed"]] == ["15"], "control")
    totals = {k:sum(r[k] for r in results if r["closed"])
              for k in ("issued","scored","warm","drained","unused","causal_paths")}
    return dict(scope="section-191 archived C1 OFF", release_eligible=False, totals=totals,
                timeline_sha256=TIMELINE, attempts=results)


if __name__ == "__main__":
    print(json.dumps(replay(), indent=2))
