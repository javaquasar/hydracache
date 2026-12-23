"""Only read existing S2 and native §184 files. Historical data cannot authorize an attempt."""
from hashlib import sha256
import csv
import json
from pathlib import Path
import shutil
import stat
import sys
import tarfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "local185"))
import common
import importlib.util
_control = importlib.util.spec_from_file_location('controls185', HERE.parent / 'local185/controls.py')
controls = importlib.util.module_from_spec(_control)
_control.loader.exec_module(controls)
import c1_readback
import c1_receipt
import p_export
from common import OLD, ROOT, need, equal, emit, digest, read, encode

DATA = OLD.parent / "section-186"
PREV = OLD.parent / "section-185"
TICKET = ROOT / "docs/testing/imap/0.75/od7-local-185/tables/calibrations.csv"
REG_PIN = "4e31e27026a16089e33ae1f2a4318397f0b7d1df10607b037ef82dc441c7c2c4"
SEALED = {"P": "52476a2c2353e2bab00b01470b0e2e9f60bb1abcbe59a43de692e53709bda655",
          "C1": "08c933092f4a6f6823f44895e87efce906368020ecadfacee69fd15a31bfdc0a"}


def index(folder):
    need(stat.S_ISDIR(folder.lstat().st_mode), "real directory required")
    files = {}
    for p in sorted(folder.rglob("*")):
        mode = p.lstat().st_mode
        need(not p.is_symlink() and not p.is_junction(), "unexpected link")
        if not stat.S_ISDIR(mode):
            files[p.relative_to(folder).as_posix()] = [digest(p), p.stat().st_size]
    return files


def positions():
    need(digest(TICKET) == "00069d363e77d678e3f476fda08faa6ab242912ae80655ef3ca89c267649cb5e",
         "short order changed")
    with TICKET.open(encoding="utf8") as f:
        rows = list(csv.DictReader(f))
    matrix = read(common.ROSTER, REG_PIN)
    for row in rows:
        spec = matrix["branches"][row["kind"]]["positions"][int(row["branch_ordinal"])-1]
        equal([spec["position"], spec["order"], spec["warmup"], spec["measured"],
               sha256(encode(spec)).hexdigest(), spec["execution_authorized"]],
              [row["position"], "ABBA", 271, 1024, row["specification"], False], "specification")
    return rows, matrix


def reference():
    need(digest(common.ARCHIVE) == common.ARCHIVE_SHA, "prior S2 hash")
    with tarfile.open(common.ARCHIVE) as ar:
        def data(name):
            return json.load(ar.extractfile(name + ".json"), object_pairs_hook=common.prior.unique)
        return dict(run=data("evidence/run"), plan=data("evidence/plan"),
                    stamp=data("evidence/owners-before-preload"), admission=data("evidence/s2-admission"),
                    control=data("control/placement_ready"), attempt=data("attempt-receipt"),
                    network=data("evidence/network-active"), block=data("evidence/block-000"))


def check_reference(x, spec):
    run, stamp = x["run"], x["stamp"]
    common.roster(run, x["admission"], x["control"], x["attempt"], spec)
    common.placement(run, x["plan"], stamp, spec, "before-preload")
    block = x["block"]
    placement, _, _ = c1_readback.check_placement(block["write_counters"], block["readiness"],
        block["placement"], spec, run, None, "native_capture")
    equal(placement, x["plan"]["placement"], "placement differs from pre-load")
    ports = [int(m["node_id"].rsplit("-", 1)[1]) for m in run["members"]]
    common.shaping(x["network"], ports)
    return dict(scope="historical_S2_only", archive_sha256=common.ARCHIVE_SHA,
                owner_pairs=stamp["observation"]["Ok"]["owners"], leader_slot=spec["leader_slot"],
                leader_term=placement["leader"]["term"], epoch=placement["leader"]["epoch"],
                cluster_generations=[m["generation"] for m in placement["members"]],
                requested_hc2=[m["connection_generation"] for m in run["members"]],
                historical_roles=[[p["role"], p["slot"], p["pid"]] for p in run["processes"]],
                historical_reactor_cpus=[m["mask"] for m in x["control"]["after"]],
                archived_filters=6, current_routes_proven=0, current_connections_proven=0)


def binding(row, matrix, ref):
    spec = matrix["branches"][row["kind"]]["positions"][int(row["branch_ordinal"])-1]
    build = spec["binding"]
    binaries = {}
    for name, pin in build["binaries"].items():
        path = OLD / build["build_directory"] / name
        with path.open("rb") as stream:
            need(stream.read(4) == b"\x7fELF", "not ELF")
        binaries[name] = digest(path)
        equal(binaries[name], pin, "binary hash")
    equal(sorted(binaries.values()), sorted([row["harness"],row["daemon"]]), "binary pair")
    directory = OLD / build["build_directory"]
    receipt = directory / ("build.json" if row["kind"] == "C1" else "build-receipt.json")
    equal(digest(receipt), row["build"], "build receipt")
    return dict(position=row["position"], specification=row["specification"], branch=row["kind"],
                ordinal=int(row["branch_ordinal"]), build=row["build"], registration=REG_PIN,
                files=binaries, s2=check_reference(ref, spec), order=row["order"],
                current_member_pids=None, current_leader=None, current_owners=None,
                issued_gets=0, execution_authorized=False)


def sources(branch, late=False):
    base = OLD / branch.lower()
    sums = base / "SHA256SUMS"
    equal(digest(sums), SEALED[branch], "source index")
    pins = {line[66:]: line[:64] for line in sums.read_text(encoding="utf8").splitlines()}
    if branch == "P":
        tag = "native-local-late" if late else "native-local-ok"
        files = {k.split(tag+"/")[1]: k for k in pins if k.startswith("optimized-03/"+tag+"/")}
        need(len(files) == 19, "P source files")
    else:
        files = {"natively-local.json": "check-01/export/natively-local.json"}
    partial, pin = controls.PARTIALS[branch]
    files["partial.json"] = partial.relative_to(base).as_posix()
    equal(pins[files["partial.json"]], pin, "partial pin")
    return {name: (base/path,pins[path]) for name,path in files.items()}


def copy_files(folder, branch, late=False):
    folder.mkdir()
    for name, (src, pin) in sources(branch, late).items():
        target = folder / name
        target.parent.mkdir(parents=True, exist_ok=True)
        with src.open("rb") as fh, target.open("xb") as dest:
            shutil.copyfileobj(fh, dest)
        equal(digest(target), pin, "native copy")


def native(folder, branch, late=False):
    originals = sources(branch, late)
    equal({k: v[0] for k,v in index(folder).items()},
          {n: p for n,(_,p) in originals.items()}, "incomplete or altered primary export")
    counts = controls.restored(branch, read(folder / "partial.json"))
    if branch == "P":
        p_export.check_evidence(folder / "evidence")
        raw = p_export.streams(folder / "diag")
        detail = p_export.audit_selftest(folder / "evidence", folder, raw, "local-no-issue")
        result = dict(tsv_bytes=raw, cpu_samples=5, storage_samples=len(detail["snapshots"]))
    else:
        receipt = c1_receipt.local(read(folder / "natively-local.json"))
        result = dict(calls=receipt["success"]["calls"], failed_calls=receipt["failed_call"]["calls"])
    return dict(scope="historical_export_no_issue", files=len(originals),
                prior_refusal=counts, observed=result, current_calibration=False)
