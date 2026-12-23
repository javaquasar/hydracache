"""Build and read full-cardinality, synthetic §212 native receipts. No SDK or server."""
import argparse
import gzip
import hashlib
import json
from pathlib import Path
import tempfile
import zipfile

from binding212 import inspect_binding, match_cycle, match_primary, KEYS
from cycle212 import inspect_cycle
from passport212 import check, encode, example, pin
from test_binding212 import write_campaign, write_controller_group


def read(p):
    return json.loads(p.read_bytes())


def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def crosscheck(grid, reg, binding, raw, end):
    """Map numeric virtual aliases to native identities by the registered slot."""
    check((reg["scope"], reg["route"], reg["rtt_us"], reg["sdk"]) == ("pilot", "owner", 200, "E")
          and binding["route"] == "owner" and binding["candidate"] == "E", "wrong route or group")
    roster, topology = reg["roster"], reg["r11"]
    check(grid["registration_sha256"] == reg["registration_sha256"]
          and grid["build_sha256"] == reg["executable_sha256"]
          and (grid["term"], grid["epoch"], grid["map_sha256"]) ==
          (topology["term"], topology["epoch"], topology["owners_sha256"])
          and roster[grid["leader_slot"]]["node_id"] == topology["leader"], "foreign topology")
    for slot, (virtual, native) in enumerate(zip(roster, grid["members"], strict=True)):
        check(slot == virtual["slot"] == native["slot"] and virtual["pid"] == native["pid"]
              and virtual["generation"] == native["generation"]
              and virtual["certificate_sha256"] == native["tls_leaf_sha256"]
              and native["quickack_variant"] == "E" and native["hc2_connections"] == 1,
              "slot identity")
    anchor = binding["clock"]
    check(anchor["mono_ns"] == reg["valid_from_ns"]
          and grid["not_before_unix_ms"] * 1_000_000 == anchor["unix_ns"]
          and (grid["expires_unix_ms"] - grid["not_before_unix_ms"]) * 1_000_000 ==
          reg["expires_ns"] - reg["valid_from_ns"]
          and raw["events"][-1]["observed_ns"] == end["finished_mono_ns"], "wrong lifetime")


def match_ladders(process, raw):
    events = {e["label"]: e for e in raw["events"]}
    idle = events["idle/preflight"]["start_ns"]
    for size in (128, 4096):
        prefix = process / "i5-native"
        event = events[f"ladder/read-{size}"]
        rows = event["body"]
        check(event["end_ns"] <= idle and len(rows) == 3, "missing or late ladder")
        for i, (row, duration) in enumerate(zip(rows, (20, 10, 10), strict=True)):
            step = read(prefix / f"{size}-saturation-{2**i}" / "level.json")
            native = [step[k] for k in ("workers", "started_ns", "ended_ns", "completed", "failures")]
            check(encode(native + ["ok"]) == encode(row)
                  and step["ended_ns"] - step["started_ns"] == duration * 10**9
                  and step["decision"] == ("below_gain" if i == 2 else "continue"),
                  "native and controller ladder disagree")


def match_cpu(roles, d1_plan, timer, key):
    check(encode(d1_plan["cpu"]) == encode(roles["d1"]), "foreign D1 CPU")
    if key.endswith("inflight_1"):
        check(timer is None, "paced timer in C1")
    else:
        check(encode(timer["thread"]["affinity"]) == encode([roles["r8"]]), "foreign R8 CPU")


def recount(root, group):
    """Independent D1 rank and byte denominator check across every role."""
    campaign = root/"d1"
    end = read(campaign/"completed.json")
    check(len(end["receipts"]) == 150, "campaign cardinality")
    result = {}
    for key in KEYS:
        row = group["cells"][key]
        ref = row["d1_reference"]
        check(ref["cell"] == key and len(ref["arms"]) == 27 and
              ref["completed_sha256"] == sha(campaign/"completed.json"), "foreign D1")
        durations = []
        gross = 0
        for arm, seal in ref["arms"].items():
            folder = campaign/arm
            path = folder/"receipt.json"
            check(sha(path) == seal == end["receipts"][arm], "arm hash")
            record = read(path)
            raw = folder/"rows.json"
            check(record["rows_sha256"] == sha(raw), "row hash")
            data = read(raw)
            calibration = arm.startswith("calibration/")
            count = 90000 if calibration else 25000
            candidate = not calibration and "/ab/" in arm and arm.endswith("/b")
            check(record["role"] == ("static" if candidate else "b74") and
                  len(data["rows"]) == count == data["allocation"]["operations"],
                  "role or denominator")
            if candidate:
                gross += data["allocation"]["gross_allocated_bytes"]
                durations.extend(answer - due for due, _, answer, _ in data["rows"])
        check(len(durations) == row["d1_samples"] == 150000 and row["d1_rank"] == 148500
              and sorted(durations)[148499] == row["d1_p99_ns"], "candidate rank")
        n = row["get"]["successful"]
        check(n >= 10000 and row["get"]["rank"] == (n*99+99)//100
              and row["r9_idle"]["n"] == row["r9_loaded"]["n"] == 10002
              and all(row[k] is None for k in ("local_p99_ns", "budget_ns", "margin_ns", "verdict")),
              "native cardinality or improper admission")
        result[key] = dict(candidate_samples=len(durations), model_bytes_per_op=gross/len(durations),
                           model_candidate_p99_ns=row["d1_p99_ns"], reference_arms=27)
    return result


def inspect(root, pins):
    check(sha(root/"control.json") == pins["control_sha256"] and
          sha(root/"journal.json") == pins["journal_sha256"], "control or journal changed")
    result = inspect_binding(root/"d1", root/"build", root/"process",
                             registration_sha256=pins["registration_sha256"],
                             manifest_sha256=pins["manifest_sha256"])
    check(result["status"] == "complete" and not result["release_eligible"]
          and result["r9_canonical"]["n"] == 10002, "incomplete native model")
    frozen = read(root/"control.json")
    check(sha(root/"virtual.json.gz") == frozen["raw_sha256"], "raw controller bytes")
    with gzip.open(root/"virtual.json.gz") as stream:
        raw = json.load(stream)
    reg = frozen["registration"]
    process = root/"process"
    crosscheck(read(process/"grid.json"), reg, read(process/"binding.json"), raw, read(process/"end.json"))
    plan, _ = example(pin(reg), reg["valid_from_ns"], reg)
    journal = read(root/"journal.json")
    full = inspect_cycle(raw, reg, journal["plan"], journal["receipt"], pin(plan))
    for key in KEYS:
        phase = read(process/"i5-native"/key/"phase.json")
        match_cpu(plan["roles"], read(root/"d1/plan.json"), phase["measurement"]["timer"], key)
        check(sha(process/"i5-native"/key/"phase.json") == result["cells"][key]["get_phase_sha256"],
              "phase changed during CPU check")
    match_cycle(result, full["cycle"])
    match_primary(result, raw)
    match_ladders(process, raw)
    return dict(pins=pins, group=result, controller=full, independent_d1=recount(root, result))


def generate(out, scratch):
    out.mkdir()
    with tempfile.TemporaryDirectory(dir=scratch) as name:
        root = Path(name)
        try:
            completed = write_campaign(root/"d1", root/"build")
            print("synthetic D1 complete", flush=True)
            binding, manifest, raw, reg = write_controller_group(
                root/"process", root/"d1", root/"build", completed)
            (root/"virtual.json.gz").write_bytes(gzip.compress(encode(raw), compresslevel=3, mtime=0))
            del raw
            plan, journal = example(pin(reg), reg["valid_from_ns"], reg)
            (root/"journal.json").write_bytes(encode(dict(plan=plan, receipt=journal)))
            (root/"control.json").write_bytes(encode(dict(
                registration=reg, raw_sha256=sha(root/"virtual.json.gz"))))
            pins = dict(registration_sha256=binding, manifest_sha256=manifest,
                        control_sha256=sha(root/"control.json"), journal_sha256=sha(root/"journal.json"))
            (out/"pins.json").write_text(json.dumps(pins, indent=2))
            print("native format complete", flush=True)
            result = inspect(root, pins)
            (out/"summary.json").write_text(json.dumps(result, indent=2))
            print("joined and independently recounted", flush=True)
        finally:
            with zipfile.ZipFile(out/"primary.zip", "x", zipfile.ZIP_DEFLATED, compresslevel=5) as z:
                for p in sorted(root.rglob("*")):
                    if p.is_file():
                        z.write(p, p.relative_to(root))
            print("archive", sha(out/"primary.zip"), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    parser.add_argument("--scratch", type=Path, required=True)
    parser.add_argument("--replay", action="store_true")
    args = parser.parse_args()
    if args.replay:
        with tempfile.TemporaryDirectory(dir=args.scratch) as name:
            with zipfile.ZipFile(args.out/"primary.zip") as z:
                z.extractall(name)
            actual = inspect(Path(name), read(args.out/"pins.json"))
            check(encode(actual) == encode(read(args.out/"summary.json")), "native replay changed")
            print("replayed all six native model keys")
    else:
        generate(args.out, args.scratch)
