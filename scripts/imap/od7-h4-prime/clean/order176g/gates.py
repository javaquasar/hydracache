"""Local guards for section 176g. No launch, network, or disposal calls."""
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from order176g import transition as tr
from order176e import s2_adapter as ap, stops
from order176d import matrix as m

HANDOFF = "fea3f1bc1f0f02f1567e0f69217d9585378fa498134e5f0bce37c6efe8bdfb1a"
need, read, sha = m.need, m.read, m.sha
NAMES = tr.NAMES


def history(section, link):
    old, phase, owner = tr.pins(section)
    need(sha(section / "transition.json") == HANDOFF and read(section / "transition.json") == link
         and owner["approved"] == link["series"] and owner["stage_plan_sha256"] == link["plan"]
         and sha(phase / "controller.py") == link["prior_controller"]
         and sha(phase / "registration.json") == link["prior_stage"]
         and sha(old / "forecast-02.json") == link["prior_decision"]
         and link["forecast"] == read(old / "forecast-02.json")["control_implementation"],
         "incorrect history transition")
    prior = read(section / "coordinator/prior-manifest.json")
    results = []
    for item in link["evidence"]:
        name = item["position"]
        folder = phase / "attempts" / name
        dev = old / "developer" / name
        closed = read(dev / "closed.json")
        verified = read(folder / "archive/verified-transfer.json")
        stops.check_cleanup(folder, verified)
        need(sha(folder / "archive/evidence.tar.gz") == verified["archive_sha256"] == item["archive"]
             and sha(folder / "archive/data/export-receipt.json") == verified["manifest_sha256"] == item["export"]
             and sha(old / "issued" / (name+".json")) == item["marker"]
             and sha(folder / "journal/journal-disposal.json") == closed["cleanup_receipt_sha256"] == item["cleanup"]
             and sha(dev / "closed.json") == item["primary"] and closed["independent_report_sha256"] == item["report"]
             and sha(old / "tester" / (name.split("-")[-1]+"-closed-01.json")) == item["report"],
             "missing archived calibration or cleanup")
        for p in (folder / "passport.json", folder / "attempt-receipt.json",
                  folder / "archive/verified-transfer.json", folder / "journal/ssh.exit-code"):
            need(sha(p) == prior[p.resolve().relative_to(tr.ROOT).as_posix()], "changed calibration chain")
        results.append(closed)
    need(stops.forecast(results) == link["forecast"], "forecast does not follow from the calibrated positions")
    return results


def decide(rows, prefix):
    """Stop at the end of A/A even if the global matrix would advance further."""
    need(len(prefix) >= 2 and len(prefix) <= 10 and
         [p["position"] for p in prefix[:2]] == tr.ca.fix.SLOTS
         and all(p["position"] in NAMES for p in prefix[2:]), "outside authorized history")
    verdict = stops.decide(rows, prefix)
    nxt = verdict["next_position"]
    if nxt not in NAMES:
        verdict["next_position"] = None
    verdict["aa_passed"] = (len(verdict["checks"]) == 48 and all(x["passed"] for x in verdict["checks"]))
    verdict["authorized_for_comparison"] = False
    return verdict


def verify_files(ledger_names, attempts, accepted):
    expected = [entry["position"] for entry in accepted]
    need(len(set(expected)) == len(expected) and all(s in NAMES for s in expected)
         and set(ledger_names) == {s+".json" for s in expected} and set(attempts) == set(expected),
         "pending issue, unexpected folder or duplicate acceptance")


def validate_request(packet, adapter, controller, registration, decision, authority):
    attempt = packet["attempt"]
    name = attempt["attempt_id"]
    need(name in NAMES and name == decision["next_position"] and decision["envelope"]["budget"] == registration["budget"],
         "unapproved or out of order")
    expected = next(row for row in registration["attempts"] if row["attempt_id"] == name)
    desired = dict(session=adapter.build["session"], scope=tr.STAGE, build=adapter.build, action="attempt",
                   attempt=expected, budget=registration["budget"], protocol_sha256=adapter.protocol,
                   registration_sha256=ap.digest(registration), order176e_authority=authority)
    need(ap.raw(packet) == ap.raw(desired) and adapter.protocol == registration["protocol_sha256"]
         and registration["scope"] == controller.REPEAT_SCOPE == tr.STAGE
         and registration["qualified"] is False and expected["stage"] == "aa"
         and decision["envelope"]["scratch"] == controller.REPEAT_SCRATCH, "attempt or envelope changed")
    controller.prime_inputs(attempt, tr.STAGE, adapter.build)
    controller.e_authority(packet)
    dispatch = dict(position=name, scope=tr.STAGE, authority_sha256=controller.E_AUTHORITY_SHA,
                    reference_sha256=attempt["reference_sha256"], stage_registration_sha256=ap.digest(registration),
                    registration_sha256=controller.E_REG_SHA, protocol_sha256=adapter.protocol)
    full = packet | dict(order176e_dispatch=dispatch)
    controller.e_dispatch(full)
    need(len(ap.raw(full)) < 128*1024 and len(controller.__controller_bytes__) < 1024*1024, "wire limit")
    return full


def same_reports(name, result, independent, closed):
    native = result["outcome"]
    pin = result["pin"]
    exported = result["transfer"]
    need(independent["position"] == native["position"] == name
         and independent["technical_result"] == native["technical_result"] == "PASS"
         and independent["status"] == native["status"] == "complete"
         and independent["s2_id"] == result["witness"]["s2_id"]
         and independent["qualification"] is native["qualification"] is False
         and independent["can_advance"] is closed and independent["cleanup"]["removal_confirmed"] is closed
         and independent["reason"] == ("reader-and-cleanup-pass" if closed else "cleanup-pending")
         and independent["authorization_granted_by_reader"] is False and independent["blocks_attempted"] == 8,
         "technical outcome or cleanup differs")
    for key in ("elapsed_ns", "drain_ns", "p99_ns", "denominator", "blocks_attempted"):
        m.same(independent[key], native[key], "different reader result "+key)
    for key in ("raw", "temp", "persistent", "mem", "free"):
        m.same(independent["peaks"][key], native["peaks"][key], "different volume "+key)
    for key in ("reference_sha256", "authority_sha256", "stage_registration_sha256", "build_receipt_sha256", "build"):
        m.same(independent[key], pin[key], "reader pin differs "+key)
    need(all(independent[k] == exported[k] for k in ("scope", "session", "archive_sha256"))
         and independent["transfer_manifest_sha256"] == exported["manifest_sha256"], "reader export differs")
    tests = stops.tests(native["p99_ns"])
    for row in tests:
        check = independent["gates"][row["role"]][row["clock"]]
        need(row["passed"] is check["passed"], "A/A judgment differs")
    passed = sum(x["passed"] for x in tests)
    need(independent["gates_passed"] == passed and independent["aa_result"] == ("PASS" if passed == 6 else "FAIL")
         and independent["order_can_continue"] is (closed and passed == 6), "A/A decision differs")
    return tests


def chronology(reports, current):
    need(current["started_utc"] >= reports[-1]["cleanup_utc"], "launch precedes accepted cleanup")
    previous = {tuple(v) for row in reports for v in row["s2_child_incarnations"]}
    children = {tuple(v) for v in current["s2_child_incarnations"]}
    need(len(children) == 3 and not previous.intersection(children) and
         current["s2_id"] not in {row["s2_id"] for row in reports}, "S2 reuse")
