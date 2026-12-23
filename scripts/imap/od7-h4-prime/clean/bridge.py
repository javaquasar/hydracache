"""Translate a §174 roster into fixed-owner fixture inputs. Offline validation only."""
from copy import deepcopy
from functools import lru_cache
import sys
from pathlib import Path
import controller as ctl

HERE = Path(__file__).resolve().parent
REPEAT = HERE.parent / "repeat"
sys.path.insert(0, str(REPEAT))
import control as base
import reader as historical

PROTOCOL = ctl.ROOT / ctl.PROTOCOL
# Test-only envelope for exercising the generated input validator. Never a storage approval.
TEST_BUDGET = dict(ext4_peak_bytes=256 << 20, drain_reserve_bytes=64 << 20,
                   local_peak_bytes=2048 << 20, max_seconds=600, drain_seconds=30)


def pins():
    paths = [p for p in HERE.glob("*.py") if not p.name.startswith("test_")]
    return base.anchors() | {p.relative_to(ctl.ROOT).as_posix():ctl.file_sha(p) for p in paths}


SUFFIX = {"calibration":"cal", "aa":"aa", "policy_comparison":"be"}


def phase_scope(scope, stage):
    ctl.need(stage in SUFFIX, "unknown phase")
    name = scope+"-"+SUFFIX[stage]
    ctl.need(base.c.parent.ID.fullmatch(name), "invalid or too long phase scope")
    return name


def check_plan(plan):
    ctl.validate_plan(plan)
    for stage in SUFFIX:
        phase_scope(plan["scope"],stage)
    ctl.need(plan["protocol_sha256"] == ctl.file_sha(PROTOCOL) and plan["sources"] == pins(),
             "stale protocol or controller input")


@lru_cache(maxsize=1)
def clean_modules():
    """Private, exact-anchor adapters. Never modify the §161 reader or its admissible set."""
    reader_path, control_path = REPEAT/"reader.py", REPEAT/"control.py"
    def source(path, expected):
        text = path.read_text("utf8")
        ctl.need(base.c.digest(text.encode()) == expected, "changed dependency "+path.name)
        return text
    raw = source(reader_path, "9df4fd825349a33e71e1433e12cab43554eef99151900a868d656888630146c2")
    raw = base.once(raw, '(sensors != "off") is (stage in {"calibration", "observation"})',
                    'sensors == "off" and spec.get("profile") == "plain" and stage != "observation"'
                    ' and spec["quickack_variant"] in ("B", "E")')
    reader = base.private_module("_clean_reader", reader_path, raw)
    original = source(control_path, "e41df3031bda55bbe6b022c1d40859f8d76cda099d11446b6ded7aaee56e47d3")
    adapted = base.private_module("_clean_overlay", control_path, original)
    adapted.reader = reader
    adapted.PIN = ctl.file_sha(PROTOCOL)
    adapted.PROTOCOL = PROTOCOL
    adapted.Controller.PROTOCOL = adapted.PIN
    return reader, adapted


def specs(plan, stage):
    check_plan(plan)
    ctl.need(stage in ("calibration", "aa", "policy_comparison"), "unknown phase")
    result = []
    short = stage == "calibration"
    for r in plan["slots"]:
        if short and r["slot"] >= len(ctl.CELLS):
            break
        if not short and r["phase"] != ("aa" if stage=="aa" else "comparison"):
            continue
        variant, mode = r["policy"], r["mode"]
        name = f"calibration-{variant.lower()}-{mode}" if short else r["attempt_id"]
        row = dict(slot=r["slot"], scope=phase_scope(plan["scope"],stage), attempt_id=name,
                   cell=f"{variant.lower()}-{mode}-off", profile="plain",
                   replicate=r["replicate"], schema_version=2, group=stage+"-"+mode,
                   kind="owner_get", stage=stage, order="ABBA" if short else r["order"],
                   sensors="off", arm_a=deepcopy(r["arm_a"]), arm_b=deepcopy(r["arm_b"]),
                   operations_per_block=1024 if short else r["ops"],
                   warmup_operations=271 if short else r["warmup"], quickack_variant=variant,
                   map_sha256=ctl.MAP, protocol_sha256=plan["protocol_sha256"],
                   build_receipt_sha256=plan["build_sha256"],
                   network={"kind":"private_netns"}, control={"pacer_cpu":4}, requires_gates=[])
        clean_modules()[0].validate_spec(row,stage)
        result.append(row)
    return result


def compose(plan, stage, budget, scratch):
    """Compile the input checks on a pinned private copy. No session or execution entry point."""
    _, adapter = clean_modules()
    rows = specs(plan,stage)
    ctl.need(adapter.PIN == plan["protocol_sha256"], "protocol changed during preparation")
    base.c.parent.validate_budget(budget)
    ctl.need(type(scratch) is int and scratch > 0, "invalid scratch forecast")
    profile = dict(profile="plain", phase=stage, scope=phase_scope(plan["scope"],stage), attempts=rows,
                   budget=budget, scratch=scratch)
    raw = adapter.Controller(profile).compose().decode("utf8")
    raw = base.once(raw, 'spec["stage"] in ("calibration", "observation", "aa")',
                    'spec["stage"] == '+repr(stage)+' and spec["sensors"] == "off"')
    raw = base.once(raw, 'spec["kind"] == "owner_get" and spec["stage"] != "aa"', 'False')
    raw = base.once(raw, 'spec["quickack_variant"] in set("ABCDE")',
                    'spec["quickack_variant"] in ("B", "E")')
    raw = base.once(raw, 'in REPEAT_ROWS, "unregistered repeat measure")',
                    'in REPEAT_ROWS and all(type(spec[k]["marked"]) is bool for k in ("arm_a","arm_b")), '
                    '"unregistered clean measure")')
    compile(raw,"clean-inputs.py","exec")
    return raw,rows


def verify_bridge(plan, build):
    """Invoke only prime_inputs, including a deliberate wrong input at every position."""
    out = {}
    for stage in ("calibration","aa","policy_comparison"):
        code, rows = compose(plan,stage,TEST_BUDGET,1024**3)
        module = base.private_module("_clean_input_check", HERE/"bridge.py", code)
        rejected = 0
        for row in rows:
            module.prime_inputs(row, phase_scope(plan["scope"],stage), build)
            for difference in ({"arm_b":dict(row["arm_b"],marked=True)}, {"sensors":"server"},
                               {"map_sha256":"0"*64}, {"operations_per_block":row["operations_per_block"]+1},
                               {"quickack_variant":"D"}, {"attempt_id":"unregistered-clean"}):
                try:
                    module.prime_inputs(row | difference, phase_scope(plan["scope"],stage), build)
                except ValueError:
                    rejected += 1
                else:
                    raise ValueError("invalid input accepted "+str(difference))
        out[stage] = dict(scope=phase_scope(plan["scope"],stage),input_rows=len(rows), mutations_rejected=rejected,
                          code_sha256=base.c.digest(code.encode()), roster_sha256=ctl.digest(rows))
    return dict(phases=out, execution_authorized=False, qualification=False)


def audit_full(stage_dir, spec, build):
    """Run the inherited CPU, rate, traffic, storage, fixed-owner and transfer verifiers."""
    source = base.pinned("campaign.py","28e03d06b423fee077df44835588bbadb8074adff707ccaad1110b8efde74862")
    source = base.once(source,'verify = mod("audit_prime",work/"tester/verify_prime.py")',
                      'verify = clean_reader')
    auditor = base.private_module("_clean_audit", HERE.parent/"campaign.py", source)
    auditor.clean_reader = clean_modules()[0]
    auditor.check_traffic = base.require_windows
    folder = stage_dir/"attempts"/spec["attempt_id"]
    result = auditor.audit(None,stage_dir,build,spec,folder)
    ctl.need(not result.get("prime_stops") and result["network"]["effective_emulated_round_trip_ns"]==199936,
             "wrong pace or network settings")
    ctl.need(result["sensors"]=="off" and all(
        block["sensor_coverage"]==dict(sdk_by_slot=None,server_by_slot=None) for block in result["blocks"]),
        "unexpected observation")
    return result
