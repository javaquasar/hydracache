from pathlib import Path
import argparse

import campaign as c
import analyse
import decision


def replay(work, folder, report_path, independent, output):
    """Compare separately reduced rows to the actual in-scope registration."""
    scope = folder.name
    reg = c.read(folder / "registration.json")
    seal = c.read(folder / "seal.json")
    source = c.read(folder / "plan.json")
    detail = c.read(report_path)
    check = c.read(independent)
    sha = c.file_sha
    c.need(c.file_sha(c.PROTOCOL) == c.compose.PROTOCOL == reg["protocol_sha256"] and
           sha(folder / "registration.json") == detail["registration_sha256"] == seal["registration_sha256"] and
           seal["plan_sha256"] == sha(folder / "plan.json") and seal["preflight_sha256"] == sha(folder / "preflight.json")
           and sha(folder / "controller.py") == c.digest(c.compose.compose()) == source["sha256"]
           and source["checks"] == c.anchors(work) and source["phase"] == "observation"
           and reg["scope"] == scope == detail["scope"] and reg["qualified"] is False
           and detail["qualification"] is False and check["qualification"] is False, "parent seals")
    c.need(sha(Path(analyse.__file__)) == detail["analysis_sha256"] and
           sha(Path(decision.__file__)) == detail["decision_sha256"], "reader drift")
    build, _, build_sha = c.check.verify_build(work/"transfer-plain-01/data")
    c.need(build == source["build"] and detail["build_receipt_sha256"] == build_sha, "build drift")
    expected = c.roster(scope, build_sha, "observation")
    c.need(detail["observed"] == len(detail["rows"]) == len(reg["attempts"]) == len(expected) ==
           len(check["attempts"]) == 20 and expected == source["attempts"], "incomplete paired traversal")
    records = []
    for item, spec, row in zip(expected, reg["attempts"], detail["rows"], strict=True):
        name = spec["attempt_id"]
        other = check["attempts"][name]
        attempt = folder / "attempts" / name
        raw = attempt / "archive"
        verification = c.read(raw / "verified-transfer.json")
        reference = folder / "references" / (name + ".json")
        c.check_reference(c.read(reference), spec, build)
        c.need(spec == dict(item, reference_sha256=sha(reference)) and row["id"] == name and
               verification["archive_sha256"] == row["archive_sha256"] == other["inputs"]["archive"] ==
               sha(raw / "evidence.tar.gz") and other["inputs"]["build"] == build_sha and
               other["official_comparison"] == "matched", "independent replay drift " + name)
        vote = row["gate"]
        c.need(vote == decision.gate(row) and vote["stops"] == other["gate"]["stops"] and
               vote["passed"] == other["gate"]["passed"] and row["within_five"] == other["p99_passes"]
               and vote["failed_p99"] == other["gate"]["failed_p99"], "decision mismatch " + name)
        c.need(sha(attempt/"analysis.json") == row["analysis_sha256"] and
               c.read(attempt/"journal/journal-disposal.json")["transfer_manifest_sha256"] ==
               verification["manifest_sha256"], "analysis or journal drift")
        records.append(dict(name=name, digest=row["analysis_sha256"], passed=vote["passed"]))
    c.need(decision.admission(detail) == c.read(folder / "profile-admission.json"), "next roster mismatch")
    c.save(output, dict(scope=scope, verified=len(records), decisions=detail["decisions"],
                        registration=seal["registration_sha256"], independent_sha256=sha(independent),
                        admission_sha256=sha(folder/"profile-admission.json"), report_sha256=sha(report_path),
                        rows=records, qualification=False))
    print("verified", len(records), "eligible", [(r["policy"],r["mode"]) for r in detail["decisions"] if r["admitted"]])


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description="Cross-check the registered plain H4′ results and both independent reductions.")
    cli.add_argument("--work", type=Path, default=c.DEFAULT)
    cli.add_argument("--folder", type=Path, required=True)
    cli.add_argument("--report", type=Path, required=True)
    cli.add_argument("--independent", type=Path, required=True)
    cli.add_argument("--out", type=Path, required=True)
    args = cli.parse_args()
    replay(args.work.resolve(strict=True), args.folder.resolve(strict=True), args.report, args.independent, args.out)
