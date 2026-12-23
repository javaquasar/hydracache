"""Local guards for section 176h. No launch, network, or disposal calls."""
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from order176h import transition as tr
from order176e import s2_adapter as ap, stops
from order176d import matrix as m

HANDOFF = "fbc895eb3414603c2f298ce3a724dd651edb753d612d86638edb6e7b0b94aa5c"
need, read, sha = m.need, m.read, m.sha
NAMES = tr.NAMES


def history(section, link):
    need(sha(section / "transition.json") == HANDOFF and read(section / "transition.json") == link,
         "incorrect history transition")
    prior, proof = tr.history(section)
    need(link["evidence"] == proof and link["forecast"] == stops.forecast(prior[:2]), "old inputs")
    return prior


def decide(rows, prefix):
    need(10 <= len(prefix) <= 14 and [p["position"] for p in prefix] == list(rows)[:len(prefix)]
         and tuple(rows)[10:] == NAMES, "outside approved sequence")
    verdict = stops.decide(rows, prefix)
    need(all(x["passed"] for x in verdict["checks"]) and len(verdict["checks"]) == 48
         and not verdict["skipped"] and not verdict["stopped_orders"], "invalid inherited A/A")
    nxt = verdict["next_position"]
    need(nxt is None or (nxt in NAMES and nxt == NAMES[len(prefix)-10]), "outside authorized slots")
    verdict["comparison_complete"] = len(prefix) == 14 and verdict["reason"] == "sequence-ended"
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
         and registration["qualified"] is False and expected["stage"] == "policy_comparison"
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
    m.same(independent["rank"], native["rank"], "rank differs")
    for arm in "AB":
        for role in ("all", "F0", "F1", "L2"):
            need(independent["sdk_at_or_above_threshold"][arm][role]["count"] ==
                 native["at_least_1_2ms"][arm][role]["sdk"], "SDK threshold count")
    return dict(blocks=8, ranks=16, sdk_counts=8, technical="PASS")


def chronology(reports, current):
    need(current["started_utc"] >= reports[-1]["cleanup_utc"], "launch precedes accepted cleanup")
    previous = {tuple(v) for row in reports for v in row["s2_child_incarnations"]}
    children = {tuple(v) for v in current["s2_child_incarnations"]}
    need(len(children) == 3 and not previous.intersection(children) and
         current["s2_id"] not in {row["s2_id"] for row in reports}, "S2 reuse")
