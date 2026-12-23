"""Local binding checks for §176f. Never contacts a stand or issues a position."""
from argparse import ArgumentParser
import hashlib
from pathlib import Path
import sys
import tarfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from order176d import matrix as m
from order176e import s2_adapter as parent, stops
from order176f import freeze_calibration as fix

LOCK = "66f554ea6f8729f7bc0b0eb0a63de5f6d0f7782fe03fd28b0c18c181fd4dba92"
ARCHIVE = "8098b2046d520dd0874f65caf561bca3b34820d24de31f531ce8bf2dfd24a056"
SCOPE = "order176e-176f"
PARENT_PROGRAM = "8394a7790775bc3cea842ea1af4ba08ae180e620e84ab3d249c1ea884924952e"
INPUTS = "47c9210e380fa0ed06037752893557fd929e138cbba6a29f17361d289cd29855"
need = m.need


def source_check(folder):
    archive = folder / "source.tar.gz"
    need(m.sha(folder / "source-lock.json") == LOCK and m.sha(archive) == ARCHIVE, "calibration freeze changed")
    lock = m.read(folder / "source-lock.json")
    doc = m.read(folder / "fixture.json")
    need(lock["archive_sha256"] == ARCHIVE and lock["parent_source_lock_sha256"] == fix.PARENT_LOCK and
         m.sha(folder / "fixture.json") == lock["diagnostic"]["calibration_fixture_sha256"] and
         lock["diagnostic"]["overlay_sha256"] == doc["overlay_sha256"] == m.digest(doc["overlay_recipe"])
         and doc["overlay_recipe"]["calibration_freezer_sha256"] == m.sha(Path(fix.__file__)), "fixture identity")
    need(len(lock["files"]) == 1056 and doc["unchanged"] == 1054 and set(doc["changed"]) == {fix.ADAPTER, fix.HEADER}
         and doc["calibration_order"] == fix.SLOTS and doc["qualification"] is False, "calibration scope")
    with tarfile.open(archive, "r:gz") as source:
        entries = source.getmembers()
        need([e.name for e in entries] == sorted(lock["files"]), "inventory")
        for entry in entries:
            descriptor = lock["files"][entry.name]
            need(entry.isfile() and entry.size == descriptor["bytes"] and entry.mode == descriptor["mode"]
                 and parent.s2.original.base.c.parent.source_name(entry.name), "unlisted source")
            with source.extractfile(entry) as src:
                need(hashlib.file_digest(src, "sha256").hexdigest() == descriptor["sha256"], "member hash")
        adapter = source.extractfile(fix.ADAPTER).read()
        need(adapter.count(fix.PARALLEL) == 1 and adapter.count(fix.STAMP.encode()) == 1 and
             b"handle.metrics().num_workers(), 4" in adapter, "multi-thread runtime witness")
    return lock


def definition(section):
    """Keep the former controller and the calibration derivative in separate module instances."""
    path = Path(parent.__file__)
    seal = section.parent / "section-176e/rehearse-02/controller-inputs.json"
    need(m.sha(path) == PARENT_PROGRAM and m.sha(seal) == INPUTS and
         parent.pins() == m.read(seal), "unverified parent code")
    module = parent.s2.module("_calibration_only", path, path.read_text("utf8"))
    need(module.LOCK == fix.PARENT_LOCK and module.OWNER_PIN is None, "unexpected parent authority")
    module.LOCK = LOCK
    pins = module.pins
    paths = [HERE / name for name in ("freeze_calibration.py", "calibration.py", "accept.py", "independent.py")]

    def dependencies():
        return pins() | {p.relative_to(parent.s2.ctl.ROOT).as_posix(): m.sha(p) for p in paths}

    module.pins = dependencies
    # Retain the immutable matrix of 14 for the native binding. Only this stage may be composed.
    module.SUFFIX = {"calibration": "cal"}
    return module


def bind_stops(module, adapter):
    # This copy uses the same inputs as the new adapter. Keep the parent process unchanged.
    path = Path(stops.__file__)
    need(adapter.dependencies[path.relative_to(parent.s2.ctl.ROOT).as_posix()] == m.sha(path),
         "stop checker absent from sealed inputs")
    bound = parent.s2.module("_calibration_stop_checks", path, path.read_text("utf8"))
    bound.ap = module
    need(bound.ap.pins() == adapter.dependencies and bound.ap.OWNER_PIN is None and
         stops.ap is parent and parent.OWNER_PIN is None, "authority or input seal mismatch")
    return bound


def shape(adapter):
    src, specs = adapter.compose("calibration", **stops.SHORT)
    need([s["attempt_id"] for s in specs] == fix.SLOTS and all(
        s["scope"] == SCOPE + "-cal" and s["order"] == "ABBA" and s["quickack_variant"] == "E"
        and s["operations_per_block"] == 1024 and s["warmup_operations"] == 271
        and s["sensors"] == "off" and s["arm_a"] == s["arm_b"] == {"generator": "linux", "marked": False}
        for s in specs), "calibration schedule")
    return src, specs


def local_check(section, output):
    output.mkdir()
    module = definition(section)
    frozen = section / "rust01/export"
    lock = source_check(section / "source-01")
    trial = section / "trial-01"
    receipt = m.read(trial / "summary.json")
    need(receipt["issued"] is False and receipt["gets"] == 0 and receipt["entries"] == 14
         and receipt["phases"] == 208 and receipt["overlay_sha256"] == lock["diagnostic"]["overlay_sha256"],
         "native preflight scope differs")
    listing = [s.split()[0] for s in (section / "rust01/binaries.sha256").read_text().splitlines()]
    need(listing == [receipt["build"]["harness_sha256"], receipt["build"]["daemon_sha256"]], "native binaries")
    refused = (trial / "negative/no-issue/test.log").read_text()
    need(refused.count(fix.STAMP) == 1 and "HC_OD7_ORDER176E_ISSUE_SHA256" in refused,
         "runtime type and number of workers are not confirmed before refusal")
    need(not list(trial.rglob("run.json")) and not list(trial.rglob("order176e-consumed.json")),
         "unintended real attempt")
    build = dict(purpose="local-preflight", execution_authorized=False, source_lock_sha256=LOCK,
                 archive_sha256=ARCHIVE, source_files_checked=len(lock["files"]),
                 binaries={"hc2_daemon_process":dict(sha256=listing[0]), "hydracache-server":dict(sha256=listing[1])})
    adapter = module.Adapter(frozen, section / "source-01", build, SCOPE)
    bound = bind_stops(module, adapter)
    code, specs = shape(adapter)
    path = output / "closed-controller.py"
    with path.open("xb") as file:
        file.write(code.encode())
    controller = parent.s2.module("_unissued_calibration", path, code)
    need(controller.E_AUTHORITY_SHA is None and controller.TEST == parent.ISSUED, "unissued only")
    m.save(output / "inputs.json", adapter.dependencies)
    m.save(output / "local-only.json", build)
    m.save(output / "specs.json", specs)
    denied = []

    def reject(label, fn):
        try:
            fn()
        except (ValueError, KeyError) as error:
            denied.append(dict(case=label, error=str(error)))
        else:
            raise AssertionError("unexpected pass " + label)

    for spec in specs:
        name = spec["attempt_id"]
        controller.prime_inputs(spec, spec["scope"], build)
        ref = m.read(trial / "registration" / name / "reference.json")
        m.check_reference(ref, adapter.rows[name], receipt["build"])
        reject(name+"-local-affinity", lambda:controller.e_reference(spec,ref))
        for key, value in (("quickack_variant", "B"), ("attempt_id", "aa-1-original"), ("order", "BAAB"),
                           ("warmup_operations", 1024), ("operations_per_block", 12288), ("sensors", "server")):
            reject(name+"-"+key, lambda:controller.prime_inputs(spec | {key:value}, spec["scope"], build))
    for phase in ("aa", "comparison"):
        reject(phase, lambda:adapter.compose(phase, **stops.SHORT))
    reject("old source", lambda:source_check(section / "inputs"))
    for fn in (controller.remote_attempt, controller.prime_register, controller.private_attempt):
        reject(fn.__name__, lambda:fn({}))
        need("no separate owner" in denied[-1]["error"], "rejection happened too late")
    reject("no-calibration", lambda:stops.forecast([]))
    reject("cap4-first", lambda:stops.decide(adapter.rows, [dict(position=fix.SLOTS[1])]))
    stopped = stops.decide(adapter.rows, [dict(position=fix.SLOTS[0], technical_result="STOP")])
    need(stopped["next_position"] is None and stopped["reason"] == "technical-stop", "partial calibration")
    reject("incomplete-forecast", lambda:stops.forecast([dict(position=fix.SLOTS[0])]))
    reject("dispatch", lambda:bound.next_dispatch(adapter, frozen, controller, {}, None, [], {}))
    need(denied[-1]["error"] == "unissued package" and bound.ap is module, "unexpected dispatch path")
    summary = dict(qualification=False, execution_authorized=False, issued=0, measured_gets=0, forecast=None,
                   closed_controller_sha256=m.sha(path), worker_threads=4, runtime_verified_on_denied_entry=True,
                   registered_on_stand=False, eligible_shape=fix.SLOTS, matrix_positions=len(adapter.rows),
                   native_contracts=receipt["phases"], dependencies=len(adapter.dependencies),
                   first_technical_failure=stopped["reason"], denied=denied)
    m.save(output / "summary.json", summary)
    print("verified closed controller", len(specs), "rows", len(denied), "negative controls", m.sha(path))


if __name__ == "__main__":
    cli = ArgumentParser(description=__doc__)
    cli.add_argument("section", type=Path)
    cli.add_argument("output", type=Path)
    local_check(**vars(cli.parse_args()))
