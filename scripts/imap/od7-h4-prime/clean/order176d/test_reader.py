"""Independent negative controls for the local-only §176d reader."""
from argparse import ArgumentParser
from copy import deepcopy
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from unittest.mock import patch

import reader

from reader import (
    Refused, can_close_real_position, check_model_trial, contract_maps,
    deadlines, loopback_attempt, model_cycle, phase_outcome, read, series_inputs, sha, write,
)


def capture(reason, operation, label, rows):
    try:
        operation()
    except Refused as e:
        if reason not in str(e):
            raise AssertionError(f"{label}: wrong refusal: {e}") from e
        rows[label] = str(e)
        print(label, "REJECTED", str(e), flush=True)
    else:
        raise AssertionError(label + ": accepted mutated evidence")


def local_mutations(previous, dest):
    rows = {}
    catalog = series_inputs(previous / "rust02/export")
    position = "aa-1-cap4"
    raw = previous / "rust02/local-04-aa-1-cap4"
    ref = read(previous / "registration-01" / position / "reference.json")
    expected = catalog[position]
    summary = loopback_attempt(raw, expected, ref)
    assert summary["attempt_completed"] is False
    data = read(raw / "evidence/measurement.json")
    plan = expected["plans"]["measurement"]
    times = expected["mapping"]["scheduled_ns"]

    def trial(label, edit, reason):
        changed = deepcopy(data)
        edit(changed)
        capture(reason, lambda: phase_outcome(changed, plan, times), label, rows)

    trial("fake-completed-prefix", lambda x: x.update(passed=True), "timer termination")
    trial("missing-reap", lambda x: x["reaps"].pop(), "admitted ID not reaped once")
    trial("duplicate-release", lambda x: x["releases"].__setitem__(4, x["releases"][3]), "release count")
    trial("deadline-nanosecond", lambda x: x["releases"][7].__setitem__(
        "deadline_mono_ns", x["releases"][7]["deadline_mono_ns"] + 1), "absolute deadline")
    trial("wrong-endpoint", lambda x: x["phase"]["attempts"][8].__setitem__("endpoint_slot", 9), "route or payload")
    trial("wrong-value", lambda x: x["phase"]["attempts"][12].__setitem__("observed_value_sha256", "0" * 64), "route or payload")
    trial("sdk-after-refusal", lambda x: x["phase"]["attempts"][-1]["primary"].__setitem__(
        "start_ns", x["phase"]["attempts"][-1]["released_ns"]), "genuine refusal")
    trial("wrong-timer-core", lambda x: x["timer"]["thread"].__setitem__("affinity", [3]), "timer witness")
    trial("missing-window-completion", lambda x: x.__setitem__(
        "active_at_window_end", x["active_at_window_end"]-1), "window active and observed reaps")
    from reader import ORDINAL, ORDINAL_SHA, csv_rows
    perm = [int(x["original_id"]) for x in csv_rows(ORDINAL, ORDINAL_SHA)]
    orig = catalog["aa-1-original"]["plans"]["measurement"]
    scope = expected["doc"]["binding"]["position"]
    bad_warmup = catalog["calibration-1-cap4"]["plans"]["measurement"]
    capture("warmup must be original", lambda: contract_maps(plan, orig, bad_warmup, perm, scope),
            "cap4-as-warmup", rows)
    perm[1] = perm[0]
    capture("dropped ID", lambda: contract_maps(plan, orig, expected["plans"]["warmup"], perm, scope),
            "permutation-duplicate", rows)
    capture("historical local execution", lambda: can_close_real_position({"historical_loopback_only": True}),
            "historical-locally-valid-cannot-close", rows)
    bad = dest / "one-removed-member"
    shutil.copytree(raw, bad)
    victim = bad / "evidence/owners-before-issue.json"
    old = sha(victim)
    victim.unlink()
    capture("missing or extra manifest member", lambda: loopback_attempt(bad, expected, ref),
            "missing-before-issue-witness", rows)
    assert old == sha(raw / "evidence/owners-before-issue.json")
    write(dest / "negative-results.json", {"failed_controls": 0, "rejected": rows, "absolute_deadlines": len(deadlines(12288))})


def model_mutations(trial, frozen, pin, dest):
    rows = {}
    positions = series_inputs(frozen / "export")
    position = "calibration-1-cap4"
    case = position
    ref_path = trial / "registration" / case / "reference.json"
    evidence = trial / "matrix" / case / "evidence"
    stamp = sha(ref_path)
    ref = read(ref_path)
    expected = positions[position]
    config_sha = sha(ref_path.parent / "config.json")
    baseline = model_cycle(evidence, expected, ref, stamp, case, config_sha)
    assert baseline["local_model_completed"]
    capture("foreign registry", lambda: check_model_trial(trial, frozen, "0"*64), "foreign-registry", rows)

    def mutant(label, filename, mutate, reason):
        folder = dest / label
        shutil.copytree(evidence, folder)
        file = folder / filename
        source = read(file)
        pin = sha(file)
        mutate(source)
        file.unlink()
        write(file, source)
        manifest = folder / "manifest.json"
        data = read(manifest)
        data["files"][filename] = sha(file)
        manifest.unlink()
        write(manifest, data)
        capture(reason, lambda: model_cycle(folder, expected, ref, stamp, case, config_sha), label, rows)
        assert sha(evidence / filename) == pin

    mutant("wrong-run-reference", "run.json", lambda o: o.update(reference_sha256="0"*64), "receipt stamp")
    mutant("wrong-boundary-reference", "owners-block-000-before-issue.json",
           lambda o: o.update(reference_sha256="0"*64), "receipt stamp")
    mutant("swapped-maps", "order176b.json", lambda o: o["mapping"].__setitem__(
        "ordinal_by_original", o["mapping"]["original_by_ordinal"]), "mapping")
    mutant("changed-timestamp", "order176b.json", lambda o: o["mapping"]["scheduled_ns"].__setitem__(
        7, o["mapping"]["scheduled_ns"][7]+1), "scheduled times")
    mutant("measurement-mislabeled", "block-000.json", lambda o: o.update(index=2), "bound phase plans")
    mutant("null-phase-status", "owners-block-000-before-issue.json", lambda o: o.update(passed=None), "boundary identity or outcome")
    mutant("null-block-status", "block-000.json", lambda o: o.update(passed=None), "block verdict")
    for value, note in ((0, "integer"), ("true", "text")):
        mutant(f"{note}-boundary-passed", "owners-block-000-before-issue.json",
               lambda o: o.update(passed=value), "boundary identity or outcome")
        mutant(f"{note}-block-passed", "block-000.json",
               lambda o: o.update(passed=value), "block verdict")
    mutant("removed-model-kind", "run.json", lambda o: o.update(synthetic=False), "model scope")
    mutant("missed-after-placement", "events.json", lambda o: o.__delitem__(-3), "event ID sequence")
    mutant("false-positive-cleanup", "cleanup-local.json", lambda o: o.update(passed=False), "cleanup")
    mutant("promoted-verdict", "verdict.json", lambda o: o.update(attempted_blocks=0), "masks incomplete")
    capture("model cannot close", lambda: can_close_real_position(read(evidence / "run.json")),
            "complete-model-cannot-close", rows)

    for removed in ("placement-after.json", "placement-threads-after.json"):
        with TemporaryDirectory(prefix="trial-copy-", dir=dest) as work:
            copied = Path(work) / "trial"
            shutil.copytree(trial, copied)
            box = copied / "matrix" / case / "evidence"
            victim = box / removed
            original_sha = sha(victim)
            victim.unlink()
            manifest_file = box / "manifest.json"
            changed = read(manifest_file)
            changed["files"].pop(removed)
            manifest_file.unlink()
            write(manifest_file, changed)
            ledger_file = copied / "ledger.json"
            ledger = read(ledger_file)
            changed_step, = [step for step in ledger["transitions"] if step["case"] == case]
            changed_step["manifest_sha256"] = sha(manifest_file)
            ledger_file.unlink()
            write(ledger_file, ledger)
            write(dest / ("drop-" + removed), dict(deleted_from=case, deleted_sha256=original_sha,
                  removed=removed, replacement_manifest=changed, replacement_ledger=ledger))
            capture("missing required native receipt: " + removed,
                    lambda: check_model_trial(copied, frozen, pin), "drop-" + removed, rows)
            assert sha(evidence / removed) == original_sha

    ledger_path = trial / "ledger.json"
    starting = sha(ledger_path)

    def wrong_ledger(label, mutate, reason):
        path = dest / (label + ".json")
        ledger = read(ledger_path)
        mutate(ledger)
        write(path, ledger)

        def altered(p):
            return read(path) if p == ledger_path else read(p)

        with patch.object(reader, "read", altered):
            capture(reason, lambda: check_model_trial(trial, frozen, pin), label, rows)
        assert sha(ledger_path) == starting

    wrong_ledger("missing-control-row", lambda o: o["controls"].pop(), "incomplete control ledger")
    wrong_ledger("reordered-control-rows", lambda o: o["controls"].reverse(), "control ledger status, order or identity")
    for value, note in ((None, "null"), (0, "integer"), ("false", "text")):
        wrong_ledger(f"{note}-control-status", lambda o: o["controls"][0].update(passed=value),
                     "control ledger status, order or identity")
    for value, note in ((None, "null"), (1, "integer"), ("true", "text")):
        wrong_ledger(f"{note}-transition-status", lambda o: o["transitions"][0].update(passed=value),
                     "advance after failure, reorder or replay")
    write(dest / "negative-results.json", dict(rejected=rows, failed_controls=0))


if __name__ == "__main__":
    cli = ArgumentParser(description=__doc__)
    modes = cli.add_subparsers(dest="mode", required=True)
    local = modes.add_parser("loopback")
    local.add_argument("previous", type=Path)
    local.add_argument("output", type=Path)
    model = modes.add_parser("model")
    model.add_argument("trial", type=Path)
    model.add_argument("preceding_build", type=Path)
    model.add_argument("registry_sha256")
    model.add_argument("output", type=Path)
    args = cli.parse_args()
    args.output.mkdir()
    if args.mode == "loopback":
        local_mutations(args.previous, args.output)
    else:
        model_mutations(args.trial, args.preceding_build, args.registry_sha256, args.output)
