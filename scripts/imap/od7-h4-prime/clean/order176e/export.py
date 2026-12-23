"""Extend the pinned S2 controller and replay its evidence transfer offline."""

import argparse
from contextlib import redirect_stdout
import csv
import hashlib
import json
from pathlib import Path
import tarfile
from tempfile import TemporaryDirectory
from types import ModuleType, SimpleNamespace

ROOT = Path(__file__).resolve().parents[5]
PIPELINE = ROOT / "target/od7-pipeline-075"
RECEIPT = "export-receipt.json"
ARCHIVE = "evidence.tar.gz"
INDEX = ROOT / "docs/testing/imap/0.75/od7-local-175d/tables/positions.csv"
MATRIX = ROOT / "docs/testing/imap/0.75/od7-local-176a/tables/matrix.csv"
EXTRA = (
    "evidence/order176b.json",
    "evidence/order176e-issue.json",
    "evidence/warmup-plan.json",
    "order176e-consumed.json",
)
CONTROLLERS = {
    "calibration": ("cal", "b3bd62ab2754ea7a9e0b01bc889b6cec966d0167d35c1431051a6d31cc27ca95"),
    "aa": ("aa", "07112af25b6e7dd80d8a8f0bb8d1d37f797009fa8f6aebfe909edeaef8e1cb2d"),
    "policy_comparison": ("be", "df245496dcbb7618db2ccbc73b56131994794b0327cca9758ba35ccb7a041c46"),
}
HISTORICAL = (
    "calibration-e-linux", *(f"aa-e-linux-{i}" for i in range(1, 5)),
    *(f"comparison-e-linux-{i}" for i in range(1, 3)),
)
PREFLIGHT_FILES = {"manifest.json", "order176b.json", "owners-reference.json", "plan.json", "warmup-plan.json"}
OFFLINE_MARKER = "preflight.json"


def need(condition, reason):
    if not condition:
        raise ValueError(reason)


def extend_controller(raw):
    """Apply after S2 composition, before hashing the executable controller."""
    header = "def export_allowed(area, name):\n"
    start = raw.index(header)
    end = raw.index("\ndef export_identity(request):\n", start)
    original = raw[start:end]
    anchor = '    if head == "evidence" and PRIME_EVIDENCE.fullmatch(tail):'
    need(original.count(anchor) == 1 and "'evidence/s2-admission.json'" in original and repr(EXTRA) not in original,
         "S2 export allowlist anchor differs or has already been extended")
    insert = f'    if area == "attempts" and name in {EXTRA!r}:\n        return True\n'
    result = raw[:start] + original.replace(anchor, insert + anchor) + raw[end:]
    compile(result, "order176e-controller.py", "exec")
    return result


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def save(path, doc):
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(doc, stream, sort_keys=True, indent=2)
        stream.write("\n")


def load_controller(path, expected, *, extended=False):
    """Load the retained single-file controller only under an inert module name."""
    raw = path.read_bytes()
    need(hashlib.sha256(raw).hexdigest() == expected, "retained S2 controller SHA differs")
    if extended:
        raw = extend_controller(raw.decode("utf-8")).encode("utf-8")
    module = ModuleType("_offline_s2_export")
    module.__file__ = str(path)
    exec(compile(raw, str(path), "exec"), vars(module))
    return module


def phase_controller(root, phase, extended=False):
    suffix, pin = CONTROLLERS[phase]
    phase_root = root / f"s2-175c-{suffix}"
    return phase_root, load_controller(phase_root / "controller.py", pin, extended=extended)


def verify_transfer(controller, archive, output, request, expected):
    """Check trusted transport pins and run the original S2 receiver."""
    need(not output.exists() and not output.is_symlink(), "new extraction path required")
    need(sha(archive) == expected["archive_sha256"], "compressed transfer SHA differs")
    with tarfile.open(archive, "r|gz") as stream:
        marker = stream.next()
        need(marker is not None and marker.name == RECEIPT and marker.isfile()
             and 0 <= marker.size <= 32 * 1024**2, "transfer must start with the export receipt")
        with stream.extractfile(marker) as seal:
            data = seal.read()
    need(hashlib.sha256(data).hexdigest() == expected["manifest_sha256"], "export receipt SHA differs")
    need(len(json.loads(data)["files"]) == expected["files_checked"], "export receipt count differs")
    checked = controller.verify_export(archive, output, request)
    need(all(checked[key] == expected[key] for key in checked), "verified transfer differs from trusted pins")
    return checked


def check_order_receipts(data):
    """Check the extension's mandatory paths and the two copies of the issue receipt."""
    seal = read(data / RECEIPT)
    need(set(EXTRA) <= seal["files"].keys(), "missing required order176e export member")
    issue = data / "evidence/order176e-issue.json"
    consumed = data / "order176e-consumed.json"
    need(issue.read_bytes() == consumed.read_bytes(), "issued and consumed receipt bytes differ")


def export_local(controller, stage, archive, request):
    """Exercise S2 export with a local stage instead of its remote workspace lookup."""
    need(stage.is_dir() and stage.resolve() == stage, "canonical local export stage required")
    original = controller.export_identity

    def local_identity(current):
        need(current == request, "unexpected local export identity")
        return stage.parent, stage

    controller.export_identity = local_identity
    try:
        with archive.open("xb") as stream, redirect_stdout(SimpleNamespace(buffer=stream)):
            controller.export(request)
    finally:
        controller.export_identity = original


def transfer_pins(stage, archive):
    marker = stage / RECEIPT
    return dict(archive_sha256=sha(archive), manifest_sha256=sha(marker), files_checked=len(read(marker)["files"]))


def historical(output):
    root = PIPELINE / "section-175c"
    with INDEX.open(encoding="utf-8", newline="") as stream:
        rows = {r["name"]: r for r in csv.DictReader(stream) if r["policy"] == "E" and r["mode"] == "linux"}
    need(tuple(rows) == HISTORICAL, "historical E/Linux index differs")
    controllers = {phase: phase_controller(root, phase, extended=True) for phase in CONTROLLERS}
    report = []
    for key, row in rows.items():
        phase_root, controller = controllers[row["phase"]]
        original = phase_root / "attempts" / key / "archive"
        trust = read(original / "verified-transfer.json")
        need(trust["archive_sha256"] == row["archive_sha256"] and trust["manifest_sha256"] == row["transfer_sha256"],
             f"historical index and saved transfer differ: {key}")
        request = {name: trust[name] for name in ("area", "session", "scope", "key", "byte_limit")}
        need(request["key"] == key and request["scope"] == phase_root.name, "historical identity differs")
        case = output / key
        case.mkdir()
        with TemporaryDirectory(prefix="roundtrip-", dir=case) as private:
            trial = Path(private).resolve()
            stage = trial / "stage"
            original_archive = original / ARCHIVE
            verify_transfer(controller, original_archive, stage, request, trust)
            before = (stage / RECEIPT).read_bytes()
            need(not set(EXTRA) & read(stage / RECEIPT)["files"].keys(), "historical archive contains new receipts")
            block = read(stage / "evidence/block-000.json")
            need(not {"order176b", "warmup_plan_sha256"} & block.keys(), "historical block unexpectedly carries split plans")
            # Test a fresh seal as well as receiver reconstruction. The original archive is read-only.
            (stage / RECEIPT).unlink()
            repeated = case / ARCHIVE
            export_local(controller, stage, repeated, request)
            need((stage / RECEIPT).read_bytes() == before, f"re-export changed historical manifest: {key}")
            pins = transfer_pins(stage, repeated)
            verify_transfer(controller, repeated, trial / "verified", request, pins)
            need(sha(original_archive) == trust["archive_sha256"], f"historical input changed: {key}")
            (case / RECEIPT).write_bytes(before)
        receipt = dict(request, **pins, original_archive_sha256=trust["archive_sha256"],
                       original_manifest_sha256=trust["manifest_sha256"], historical_only=True, can_close_position=False)
        save(case / "local-transfer.json", receipt)
        report.append(receipt)
        print(f"{key}: {pins['files_checked']} members, identical export receipt", flush=True)
    return report


def preflight(output, trial):
    """Re-export the allowlisted subset of all 14 native offline preflights."""
    _, controller = phase_controller(PIPELINE / "section-175c", "calibration", extended=True)
    verified_index = read(trial / "preflight-index.json")
    with MATRIX.open(encoding="utf-8", newline="") as stream:
        positions = [row["position"] for row in csv.DictReader(stream)]
    need(len(positions) == len(verified_index) == 14 and verified_index.keys() == set(positions),
         "native preflight coverage differs from the 14-position matrix")
    report = []
    for key in positions:
        source = trial / key / "export"
        original = {p.name: sha(p) for p in source.iterdir()}
        need(original.keys() == PREFLIGHT_FILES | {OFFLINE_MARKER} and original == verified_index[key],
             f"native preflight SHA inventory differs: {key}")
        manifest = read(source / "manifest.json")
        guard = read(source / OFFLINE_MARKER)
        need(manifest == dict(schema_version=1, files={n: h for n, h in original.items() if n != "manifest.json"})
             and guard["mode"] == "offline-preflight" and guard["synthetic"] is True and guard["issued"] is False
             and guard["position"] == key and guard["get_count"] == guard["preload_operations"] == 0
             and guard["execution_authorized"] is guard["qualification"] is False,
             f"native preflight provenance differs: {key}")
        case = output / key
        case.mkdir()
        with TemporaryDirectory(prefix="roundtrip-", dir=case) as private:
            stage = Path(private).resolve() / "stage"
            evidence = stage / "evidence"
            evidence.mkdir(parents=True)
            for name in original:
                (evidence / name).write_bytes((source / name).read_bytes())
            request = dict(area="attempts", key=key, scope="order176e-offline-preflight",
                           session="od7-h4-000000000000000000000000")
            archive = case / ARCHIVE
            export_local(controller, stage, archive, request)
            expected = transfer_pins(stage, archive)
            data = case / "data"
            verify_transfer(controller, archive, data, request, expected)
            files = read(data / RECEIPT)["files"]
            need({name: row["sha256"] for name, row in files.items()} ==
                 {f"evidence/{name}": original[name] for name in PREFLIGHT_FILES},
                 f"offline preflight exported bytes differ: {key}")
            try:
                check_order_receipts(data)
            except ValueError as exc:
                rejection = str(exc)
                need(rejection == "missing required order176e export member", "unexpected issued receipt rejection")
            else:
                raise ValueError(f"unissued preflight passed the issued receipt guard: {key}")
        need({p.name: sha(p) for p in source.iterdir()} == original, f"preflight input changed: {key}")
        receipt = dict(request, **expected, source_files_sha256=original, preflight_only=True, synthetic=True,
                       issued=False, get_count=0, execution_authorized=False, qualification=False,
                       can_close_position=False, issued_transfer_refusal=rejection)
        save(case / "local-transfer.json", receipt)
        report.append(receipt)
        print(f"{key}: 6 native inputs verified, 5 transferred, issued receipt guard refused", flush=True)
    return report


def dry(output):
    """Reuse offline cycle documents for transport coverage without a runnable attempt."""
    _, controller = phase_controller(PIPELINE / "section-175c", "calibration", extended=True)
    models = PIPELINE / "section-176d/legacy-tests/previous-cycle"
    cases = (
        ("original-complete", "matrix/calibration-1-original"),
        ("cap4-complete", "matrix/calibration-1-cap4"),
        ("original-partial", "controls/warmup-and-before-issue"),
        ("cap4-partial", "controls/before-issue-late"),
    )
    report = []
    for key, model in cases:
        variant, state = key.split("-")
        model = models / model
        case = output / key
        case.mkdir()
        with TemporaryDirectory(prefix="roundtrip-", dir=case) as private:
            stage = Path(private).resolve() / "stage"
            evidence = stage / "evidence"
            evidence.mkdir(parents=True)
            copied = {}
            for path in sorted(model.glob("*.json")):
                name = f"evidence/{path.name}"
                if path.name != "manifest.json" and controller.export_allowed("attempts", name):
                    raw = path.read_bytes()
                    (stage / name).write_bytes(raw)
                    copied[name] = hashlib.sha256(raw).hexdigest()
            blocks = sorted(evidence.glob("block-*.json"))
            need(blocks and all({"order176b", "warmup_plan_sha256"} <= read(b).keys() for b in blocks),
                 "model is missing the split-plan block shape")
            block = read(blocks[-1])
            need(block["passed"] is (state == "complete"), "model outcome differs from dry case")
            verdict = read(evidence / "verdict.json")
            need(verdict["passed"] is block["passed"] and verdict["attempted_blocks"] == len(blocks),
                 "model verdict and persisted block coverage differ")
            refusal = None
            if state == "partial":
                gate = read(evidence / f"owners-block-{block['index']:03}-before-issue.json")
                need(block["measurement"] is None and block["issue"] and gate["passed"] is False and gate["issue"],
                     "partial case must preserve the blocked measurement and owner refusal")
                refusal = dict(block=block["index"], phase_issue=block["issue"],
                               before_issue=gate["issue"], verdict_error=verdict["error"], measurement=None)
            dry_marker = dict(synthetic=True, issued=False, execution_authorized=False, qualification=False,
                              scope="local_scripted_transitions", variant=variant, state=state)
            save(evidence / "plan.json", dry_marker | {"phase": "measurement"})
            save(evidence / "warmup-plan.json", dry_marker | {"phase": "warmup"})
            save(evidence / "order176b.json", dry_marker | {"binding": block["order176b"]})
            save(evidence / "order176e-issue.json", dry_marker)
            (stage / "order176e-consumed.json").write_bytes((evidence / "order176e-issue.json").read_bytes())
            # These model-only files stay out even if present on disk.
            for path in ("evidence/preflight.json", "evidence/scope.json", "evidence/cleanup-local.json"):
                save(stage / path, dry_marker)
            native = {p.name: sha(p) for p in evidence.iterdir() if controller.export_allowed("attempts", f"evidence/{p.name}")}
            save(evidence / "manifest.json", dict(schema_version=1, files=native))
            request = dict(area="attempts", key=key, scope="order176e-dry-export",
                           session="od7-h4-000000000000000000000000")
            archive = case / ARCHIVE
            export_local(controller, stage, archive, request)
            expected = transfer_pins(stage, archive)
            data = case / "data"
            verify_transfer(controller, archive, data, request, expected)
            check_order_receipts(data)
            expected_paths = {f"evidence/{n}" for n in native} | {"evidence/manifest.json", "order176e-consumed.json"}
            need(read(data / RECEIPT)["files"].keys() == expected_paths, "model export inventory differs")
        receipt = dict(request, **expected, **dry_marker, blocks=len(blocks), model_source=model.relative_to(ROOT).as_posix(),
                       copied_sha256=copied, can_close_position=False, model_refusal=refusal)
        save(case / "local-transfer.json", receipt)
        report.append(receipt)
        print(f"{key}: {expected['files_checked']} dry members, {len(blocks)} blocks", flush=True)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("history", "preflight", "dry"))
    parser.add_argument("output", type=Path)
    parser.add_argument("--trial", type=Path, default=PIPELINE / "section-176e/trial-01")
    args = parser.parse_args()
    args.output.mkdir()
    if args.mode == "preflight":
        report = preflight(args.output, args.trial)
    else:
        report = {"history": historical, "dry": dry}[args.mode](args.output)
    save(args.output / "summary.json", dict(mode=args.mode, executions=0, issued=0, qualification=False, transfers=report))


if __name__ == "__main__":
    main()
