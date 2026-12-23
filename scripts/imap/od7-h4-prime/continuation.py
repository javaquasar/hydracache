"""One sealed continuation after the pre-load leader mismatch in §160.

The two original profiles and every issued result remain read-only. Only the
three previously unissued, independent positions can enter the new registry.
"""
import argparse
from pathlib import Path
from types import SimpleNamespace
import sys

import campaign as c
import profile_campaign as profile
import profile_pair as pairs

HERE = Path(__file__).resolve().parent
OLD, NEXT = "paired-01", "paired-02"
ORIGINAL = (2, 3, 5)
SELECTION = {("B", "linux"), ("C", "c1"), ("E", "linux")}
EXPECTED = ("b-linux-1", "c-c1-1", "e-linux-1", "e-linux-2", "c-c1-2", "b-linux-2")
SNAPSHOT = "ac4396cd198df06026184f97c055594f58db8db605fcbb91ddfdbde40319ae73"
FAILURE = "b49a7e5aace6657f3568f8e9064fea138543d656ae4a9e1c2ac7b07ce3305724"
MANIFEST = "5df5811cd6baec1117fb4425898a12847d0bcf7d8d1a66c39fb59e80b210af18"


def validate_stop(execution, spec, verdict, owners, reference):
    seen = owners["observation"]["Ok"]
    c.need(execution["attempt"] == spec and spec["attempt_id"] == "observation-c-c1-1"
           and spec["profile"] == "plain" and execution["scope"] == spec["scope"]
           and execution["host_qdisc_unchanged"] is execution["placement_before"] is True
           and execution["status"] == "failed" and execution["exit_code"] == 101
           and execution["placement_after"] is False, "wrong failed attempt")
    c.need(owners["boundary"] == "initial" and owners["passed"] is verdict["passed"] is False
           and verdict["attempted_blocks"] == 0 and verdict["planned_blocks"] == 8
           and verdict["error"] == owners["error"]
           and verdict["reference_sha256"] == owners["reference_sha256"] == spec["reference_sha256"]
           and spec["map_sha256"] == reference["map_sha256"] == verdict["map_sha256"] == c.MAP
           and owners["map_sha256"] != c.MAP and reference["leader_slot"] == 2 and seen["leader_slot"] == 0
           and seen["owners"] == reference["owners"] and len(reference["owners"]) == 271,
           "expected a pre-load leader-only mismatch")


def validate_disposal(folder, transfer):
    path = folder/"journal-disposal.json"
    c.need(c.file_sha(path) == c.file_sha(folder/"ssh.stdout")
           == "f2d8675c49968de6ac556898637a71f1c890f3476f3065397e4f1f533d1d8169",
           "journal disposal response changed")
    disposal = c.read(path)
    c.need(disposal["session"] == transfer["session"] and disposal["journal_removed"] is True,
           "wrong journal session or disposition")
    return disposal


def predecessor(work):
    index = work/"stop-placements-01/input-hashes.json"
    c.need(c.file_sha(index) == SNAPSHOT, "historical receipt list changed")
    for rel, digest in c.read(index).items():
        c.need(c.file_sha(work/rel.replace(chr(92), "/")) == digest, "predecessor changed: "+rel)
    parent, plan, _, regs = pairs.open_paired(work, OLD)
    c.need(not pairs.read_history(work, parent, plan, regs, 1)
           and c.read(parent/"pairs/000/outcome.json")["status"] == "observed"
           and c.read(parent/"pairs/001/outcome.json")["status"] == "technical_stop",
           "unexpected initial dispositions")
    c.need({x.name for x in (parent/"pairs").iterdir()} == {"000", "001"}, "closed predecessor resumed")
    for label, count in (("P", 2), ("I", 1)):
        entries = regs[label]
        actual = {f.name for f in (work/entries[0]["scope"]/"attempts").iterdir()}
        c.need(tuple(x["attempt_id"] for x in entries) == tuple("observation-"+x for x in EXPECTED)
               and actual == {r["attempt_id"] for r in entries[:count]}, "reissued predecessor slot")
    spec = regs["P"][1]
    folder = pairs.output_for(work, spec)
    export = folder/"archive/data"
    evidence = export/"evidence"
    receipt = c.read(folder/"attempt-receipt.json")
    transfer = c.read(folder/"archive/verified-transfer.json")
    disposal = validate_disposal(work/"held-04-disposition", transfer)
    c.need(c.file_sha(folder/"archive/evidence.tar.gz") == transfer["archive_sha256"] == FAILURE
           and c.file_sha(export/"export-receipt.json") == transfer["manifest_sha256"] == MANIFEST
           and disposal["transfer_manifest_sha256"] == MANIFEST and disposal["journal_removed"]
           and disposal["attempt_id"] == spec["attempt_id"] and disposal["scope"] == spec["scope"]
           and receipt == c.read(export/"attempt-receipt.json")
           and receipt["registration_sha256"] == c.file_sha(work/spec["scope"]/"registration.json")
           and not list(evidence.glob("block-*.json")), "leader mismatch has unbound data")
    for name in ("owners-reference.json", "owners-initial.json", "verdict.json"):
        key = "evidence/"+name
        c.need(c.file_sha(evidence/name) == c.read(export/"export-receipt.json")["files"][key]["sha256"],
               "failure record changed")
    reference = c.read(work/spec["scope"]/"references"/(spec["attempt_id"]+".json"))
    c.need(reference == c.read(evidence/"owners-reference.json")["reference"], "failure reference changed")
    validate_stop(receipt, spec, c.read(evidence/"verdict.json"), c.read(evidence/"owners-initial.json"), reference)
    return parent, plan, regs


def project(plan, label):
    c.need(label in ("I", "P") and plan["scope"] == OLD and len(plan["rows"]) == 6,
           "unknown historical scope")
    result = []
    for slot, old in enumerate(ORIGINAL):
        row = plan["rows"][old]
        item = row[label]
        c.need(row["index"] == item["slot"] == old and item["attempt_id"] == "observation-"+EXPECTED[old]
               and profile.pair_key(item) in SELECTION - {("C", "c1")}
               and row["order"] == (["P", "I"] if old == 2 else ["I", "P"]),
               "withheld or misordered position")
        result.append(dict(item, scope=NEXT+"-"+label.lower(), slot=slot))
    return result


def joint(plan):
    # Load a private copy. Only its roster source differs. All generation,
    # input, history, threshold, ordering and diagnostic checks are unchanged.
    engine = c.mod("registered_remainder", HERE/"profile_pair.py")

    def selection(scope, build, cells):
        c.need(scope == NEXT and cells == SELECTION - {("C", "c1")}, "wrong continuation selection")
        both = {label:project(plan, label) for label in "PI"}
        for label, rows in both.items():
            key = "plain_build_receipt_sha256" if label == "P" else "build_receipt_sha256"
            c.need(all(r["build_receipt_sha256"] == build[key] for r in rows), "profile binary changed")
        return both, [dict(index=i, order=plan["rows"][old]["order"], P=both["P"][i], I=both["I"][i])
                      for i, old in enumerate(ORIGINAL)]

    engine.pair_roster = selection
    return engine


def declaration(work, plan):
    controls = c.read(work/"execution-controls-03.json")
    c.need(controls["scope"] == NEXT and controls["observer"] == profile.anchors(work)
           and controls["proposal"] == c.file_sha(c.PROTOCOL.with_name("DECISIONS.md"))
           and all(c.file_sha(Path(name.replace(chr(92), "/"))) == value
                   for name, value in controls["other_inputs"].items()), "continuation controls changed")
    return dict(predecessor=OLD, scope=NEXT, snapshot_sha256=SNAPSHOT, qualification=False,
                plan_sha256=c.file_sha(work/OLD/"pair-plan.json"), failed_archive_sha256=FAILURE,
                continuation_sha256=c.file_sha(Path(__file__)), previous_positions=list(ORIGINAL),
                consumed=[0, 1], unissued_after_stop=["1:I", "4:I", "4:P"],
                order=[plan["rows"][i] for i in ORIGINAL],
                controls_sha256=c.file_sha(work/"execution-controls-03.json"))


def register(work, offline):
    _, plan, _ = predecessor(work)
    paths = {k:profile.checked_path(work, Path(v["path"])) for k,v in plan["inputs"].items()}
    args = SimpleNamespace(offline=offline, build=plan["profiles"]["I"]["label"], scope=NEXT)
    build = profile.build_proof(work, args.build, paths["overlay_receipt"])
    allowed = profile.verify_plain_admission(work, paths["plain_admission"], build)
    admitted, proof = profile.calibration_receipts(work, paths["calibration_admission"], build,
                                                    c.file_sha(paths["plain_admission"]), allowed)
    c.need(admitted == SELECTION and proof["budget"] == plan["budget"] and
           proof["tmpfs_forecast_per_run"] == plan["tmpfs_forecast_per_run"], "eligibility changed")
    paths["continuity"] = work/"continuation-02.json"
    c.need(c.read(paths["continuity"]) == declaration(work, plan), "wrong continuity receipt")
    return joint(plan).prepare_paired(work, args, build, paths, admitted - {("C", "c1")},
                                      proof["budget"], proof["tmpfs_forecast_per_run"])


def same_input(old, new, idx, label):
    c.need(new == dict(old, scope=NEXT+"-"+label.lower(), slot=idx), "observation inputs changed")


def current(work):
    original, prior, history = predecessor(work)
    engine = joint(prior)
    parent, plan, seal, regs = engine.open_paired(work, NEXT)
    c.need(plan["inputs"]["continuity"]["path"] == "continuation-02.json"
           and c.read(work/"continuation-02.json") == declaration(work, prior)
           and all(plan[k] == prior[k] for k in ("plain_admission_sha256", "budget", "tmpfs_forecast_per_run"))
           and all(plan["inputs"][k] == v for k,v in prior["inputs"].items()), "broken continuity")
    for label in "PI":
        c.need(len(regs[label]) == len(ORIGINAL), "wrong continuation length")
        for idx, old in enumerate(ORIGINAL):
            same_input(history[label][old], regs[label][idx], idx, label)
    return engine, (original, prior, history), (parent, plan, seal, regs)


def evidence(work, original, selected, validate):
    import decision
    c.need(selected == SELECTION, "unexpected profile admission")
    engine, (previous, old_plan, before), (parent, plan, seal, regs) = current(work)
    admission = profile.checked_path(work, Path(plan["inputs"]["plain_admission"]["path"]))
    c.need(c.read(admission) == decision.admission(original), "wrong source observations")
    engine.read_history(work, parent, plan, regs, len(ORIGINAL))
    found = {key: [] for key in selected}
    for old, row in enumerate(old_plan["rows"]):
        spec = row["P"]
        item = dict(index=old, replicate=spec["replicate"])
        if old == 4:
            item.update(status="unissued", reason="predecessor_C_C1_leader_mismatch", dependency=1)
        else:
            folder, registry, slot = ((previous, before, old) if old < 2 else
                                      (parent, regs, ORIGINAL.index(old)))
            path = folder/"pairs"/f"{slot:03}"/"outcome.json"
            outcome = c.read(path)
            item.update(status=outcome["status"], scope=folder.name, local_index=slot,
                        outcome_sha256=c.file_sha(path))
            if item["status"] == "observed":
                item["rows"] = {letter:validate(work, registry[letter][slot]) for letter in "PI"}
            elif old == 1:
                item.update(failed_profile="P", unissued_profile="I", archive_sha256=FAILURE)
            else:
                c.need(item["status"] in ("pair_stop", "unissued"), "new technical incident")
        found[profile.pair_key(spec)].append(item)
    c.need(all([x["replicate"] for x in seq] == [1, 2] for seq in found.values()), "incomplete accounting")
    return found, dict(kind="fresh_profile_pairs", scope=NEXT, seal_sha256=c.file_sha(parent/"pair-seal.json"),
                       plan_sha256=seal["plan_sha256"], predecessor_sha256=SNAPSHOT,
                       continuity_sha256=c.file_sha(work/"continuation-02.json"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", required=True, choices=[NEXT])
    parser.add_argument("--work", type=Path, default=c.DEFAULT)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("declare")
    commands.add_parser("prepare").add_argument("--offline", action="store_true")
    commands.add_parser("check")
    run = commands.add_parser("run")
    run.add_argument("first", type=int)
    run.add_argument("last", type=int)
    args = parser.parse_args()
    work = args.work.resolve(strict=True)
    c.need(__debug__, "diagnostic checks required")
    if args.action == "declare":
        _, plan, _ = predecessor(work)
        c.save(work/"continuation-02.json", declaration(work, plan))
    elif args.action == "prepare":
        packet = register(work, args.offline)
        if args.offline:
            sys.stdout.buffer.write(c.json_bytes(packet))
    else:
        engine, _, (parent, plan, _, regs) = current(work)
        if args.action == "run":
            return engine.run_paired(work, NEXT, args.first, args.last)
        print("verified continuation", len(plan["rows"]), list(ORIGINAL))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
