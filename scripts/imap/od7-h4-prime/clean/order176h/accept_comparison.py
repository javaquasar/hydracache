"""Read an issued S2 comparison export before journal disposal."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from order176d import matrix as m
from order176e import export, reader, s2_adapter as ap, stops
from order176f import accept as calibration
from order176g import accept_aa as full


POSITIONS = ("comparison-1-original", "comparison-1-cap4", "comparison-2-cap4", "comparison-2-original")
SCOPE = "order176e-176h-comparison"
ORDERS = ("ABBABAAB", "BAABABBA")
need = m.need


def registered(adapter, controller, frozen, phase_dir, envelope):
    budget, scratch = envelope["budget"], envelope["scratch"]
    approved_budget = dict(ext4_peak_bytes=256 * stops.MIB, drain_reserve_bytes=64 * stops.MIB,
                           local_peak_bytes=2048 * stops.MIB, max_seconds=600, drain_seconds=30)
    m.same(dict(budget=budget, scratch=scratch), dict(budget=approved_budget, scratch=1024 * stops.MIB),
           "forecast differs from the approved comparison resource envelope")
    build = adapter.build
    need(build["purpose"] == "final" and type(build["exit_code"]) is int and build["exit_code"] == 0
         and build.get("execution_authorized") is not False and build["source_files_checked"] == 1056
         and controller.TOKEN.fullmatch(build["session"]), "successful stand build required")
    m.same(m.catalog(frozen), adapter.rows, "frozen matrix differs from the adapter")
    registration = adapter.registration
    reg_sha = ap.digest(registration)
    common = {k: v for k, v in registration.items() if k != "positions"}
    authority_sha = ap.digest(common | dict(registration_sha256=reg_sha, externally_authorized=True))
    build_sha = ap.digest(build)
    protocol = ap.digest(dict(scope=adapter.scope, registration=reg_sha, build=build_sha,
                              source=build["source_lock_sha256"], controller_inputs=adapter.dependencies,
                              authority=authority_sha, qualification=False))
    need(registration["build"] == ap.build_identity(build) and controller.E_REG == registration
         and controller.E_REG_SHA == reg_sha and controller.E_AUTHORITY_SHA == authority_sha
         and controller.PRIME_SHA == adapter.protocol == protocol and controller.TEST == ap.ISSUED,
         "build, authority or controller is unbound")
    source, specs = adapter.compose("comparison", budget=budget, scratch=scratch)
    private = Path(controller.__file__)
    controller_bytes = source.encode("utf-8")
    need(private.read_bytes() == controller_bytes
         and getattr(controller, "__controller_bytes__", controller_bytes) == controller_bytes,
         "private controller differs from the comparison composition")
    expected_specs = [ap.spec(p, i, SCOPE, protocol, build_sha) for i, p in enumerate(adapter.rows.values())
                      if p["phase"] == "comparison"]
    m.same(specs, expected_specs, "generated comparison specs differ from frozen slots")
    need(tuple(spec["attempt_id"] for spec in specs) == POSITIONS
         and tuple(spec["slot"] for spec in specs) == (10, 11, 12, 13) and all(
         spec["stage"] == "policy_comparison" and spec["order"] == ORDERS[spec["replicate"] - 1]
         and spec["operations_per_block"] == 12288 and spec["warmup_operations"] == 1024
         and spec["quickack_variant"] == "E" and spec["sensors"] == "off"
         and spec["arm_a"] == spec["arm_b"] == {"generator": "linux", "marked": False} for spec in specs),
         "unexpected comparison roster, order or dimensions")
    stage_path = phase_dir / "registration.json"
    stage = m.read(stage_path)
    need(adapter.scope + "-comparison" == controller.REPEAT_SCOPE == phase_dir.name == stage["scope"] == SCOPE
         and set(stage) == {"attempts", "scope", "controller_sha256", "protocol_sha256", "budget",
                            "preflight_sha256", "qualified"}
         and stage["protocol_sha256"] == protocol and stage["qualified"] is False
         and stage["controller_sha256"] == m.sha(private) and reader.is_digest(stage["preflight_sha256"])
         and stage_path.read_bytes() == ap.raw(stage), "wrong comparison registration or controller")
    m.same(stage["budget"], budget, "registered comparison budget differs from approved forecast")
    bound = []
    for spec in specs:
        ref = phase_dir / "references" / (spec["attempt_id"] + ".json")
        controller.e_reference(spec, m.read(ref))
        bound.append(spec | {"reference_sha256": m.sha(ref)})
    m.same(stage["attempts"], bound, "comparison registration rows or reference bytes differ")
    return {spec["attempt_id"]: spec for spec in bound}, dict(
        authority_sha256=authority_sha, registration_sha256=reg_sha,
        stage_registration_sha256=m.sha(stage_path), build_receipt_sha256=build_sha)


def collect_pins(adapter, controller, frozen, phase_dir, name, envelope):
    """Return pin, transfer and identity for an intact transfer of a full or technical prefix."""
    need(name in POSITIONS, "only the four comparison positions are in scope")
    specs, pins = registered(adapter, controller, frozen, phase_dir, envelope)
    spec = specs[name]
    folder = phase_dir / "attempts" / name
    identity = dict(area="attempts", key=name, scope=spec["scope"], session=adapter.build["session"],
                    byte_limit=envelope["budget"]["local_peak_bytes"] // 3)
    transfer = full.verify_transfer(controller, folder, identity)
    pin = full.prefix_pins(controller, adapter.build, folder, spec, pins, adapter.registration, adapter.rows[name], transfer)
    return dict(pin=pin, transfer=transfer, identity=identity)


def precheck(adapter, controller, frozen, phase_dir, name, envelope):
    """Accept only a complete technical comparison and report measured arms independently."""
    result = collect_pins(adapter, controller, frozen, phase_dir, name, envelope)
    folder = phase_dir / "attempts" / name
    data = folder / "archive/data"
    pin, transfer = result["pin"], result["transfer"]
    receipt = m.read(folder / "attempt-receipt.json")
    spec = receipt["attempt"]
    need(receipt["status"] == "completed" and type(receipt["exit_code"]) is int and receipt["exit_code"] == 0
         and receipt["stop_reason"] is None, "technical comparison stop in the attempt receipt")
    export.check_order_receipts(data)
    runtime_keys = ("authority_sha256", "registration_sha256", "stage_registration_sha256", "build_receipt_sha256")
    launch = calibration.launch_pins(controller, adapter.build, adapter.rows[name], phase_dir, folder,
                                     spec, {k: pin[k] for k in runtime_keys})
    m.same(launch, {k: pin[k] for k in launch}, "full launch differs from collected pins")
    outcome = reader.position(data, pin, frozen)
    need(outcome["reader_validated"] is True and outcome["qualification"] is False
         and outcome["status"] == "complete" and outcome["technical_result"] == "PASS"
         and outcome["blocks_attempted"] == 8 and outcome["cpu_windows"] == len(outcome["windows"]) == 16
         and outcome["final_boundary_accepted"] is True and outcome["first_execution_error"] is None
         and outcome["controller_stop_reason"] is None, "refused or incomplete comparison")
    calibration.verify_transcript(data, spec, pin["build"])
    full.verify_reserves(data, outcome, envelope)
    computed = full.measure(data, spec["order"])
    m.same({k: computed[k] for k in ("p99_ns", "denominator", "rank")},
           {k: outcome[k] for k in ("p99_ns", "denominator", "rank")}, "comparison ranks disagree with full measured IDs")
    witness = ap.s2.check_s2(folder)
    need(witness["result"] == "PASS" and witness["archive_sha256"] == transfer["archive_sha256"]
         and witness["export_sha256"] == transfer["manifest_sha256"], "S2 evidence missing")
    return result | dict(outcome=outcome | computed, witness=witness)
