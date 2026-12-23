"""Negative controls at both raw component and joined receipt boundaries."""
from copy import deepcopy
from fractions import Fraction

import admission207 as a
from i5_cells import saturation_report
from i5_common import Evidence, need, validate_registration
from i5_native import phase_report, profile_for
from i5_pair import background_report, d1_report, journal_report


def controls(report):
    ref = a.model(report)
    c = ref["cells"]["128-inflight_1"]
    cases = {
        "lost_cell": lambda b: b["cells"].pop("4096-util_80"),
        "missing_D1": lambda b: b["cells"]["128-util_80"].pop("d1"),
        "other_D1": lambda b: b["cells"]["4096-util_50"].update(d1=c["d1"]),
        "same_size_other_D1": lambda b: b["cells"]["128-util_50"].update(d1=c["d1"]),
        "altered_local": lambda b: b["cells"]["4096-util_50"].update(local_ns=80000),
        "other_ladder": lambda b: b["cells"]["4096-util_80"].update(ladder=c["ladder"]),
        "missing_get_receipt": lambda b: b["cells"]["128-util_80"].pop("phase"),
        "missing_read_background": lambda b: b["cells"]["128-util_50"].pop("background"),
        "d1_failed": lambda b: b["cells"]["128-util_50"]["method"].update(intervals_accepted=False),
        "d1_missing_pairs": lambda b: b["cells"]["4096-util_80"]["method"].update(ab_pairs=5),
        "other_registration": lambda b: b["cells"]["128-util_80"]["subject"].update(registration_id="e"*64),
        "other_build": lambda b: b["subject"].update(build_sha256="f"*64),
        "other_R11": lambda b: b["subject"].update(roster_sha256="f"*64),
        "read_instead_of_write": lambda b: b.update(canonical=c["loaded"]),
        "missing_write_background": lambda b: b.pop("write_background"),
        "loaded_as_idle": lambda b: b.update(idle=c["loaded"]),
        "missing_observer": lambda b: b.pop("observer"),
        "H6_as_R9": lambda b: b["observer"].update(kind="H6"),
        "missing_cost": lambda b: b["observer"].update(owner_cost_decision=None),
        "absent_OFF_ON": lambda b: b["observer"].update(off_on=[]),
        "three_pairs": lambda b: b["observer"]["off_off"].pop(),
        "above_5pct": lambda b: b["observer"]["off_off"][1].__setitem__(1, 105001),
        "below_5pct": lambda b: b["observer"]["off_off"][0].__setitem__(1, 94999),
        "diagnostic_promotion": lambda b: b.update(scope="diagnostic", release_eligible=True),
        "forged_publishable": lambda b: b.update(publishable=True),
    }
    for name, change in cases.items():
        bundle = deepcopy(ref)
        change(bundle)
        yield name, a.evaluate(bundle, report)


def raw_controls():
    # Deliberately skip pins here so content checks must reject each semantic fault.
    reg = a.registration()
    source = Evidence(a.INPUTS)
    profile = profile_for(reg, 128)
    prefix = "i5-native/128-util_80/"
    phase = source.read(prefix + "phase.json")
    ledger = phase["measurement"]["ledger"]
    rows = ledger["attempts"]
    reaps = phase["measurement"]["dispatch"]["reaps"]
    after = source.read(prefix + "placement-after.json")
    rung = source.read("i5-native/128-saturation-1/level.json")
    local = source.read("d1/128-util_80.json")
    probe = source.read("r9/idle.json")
    journal = source.read("journal.json")
    pair = source.read("background/read-128-util_80.json")
    loaded = a.r9_check(source.read("r9/read-128-util_80.json"), reg, "read-128-util_80")

    class Overlay(Evidence):
        def read(self, name, with_hash=False):
            if name == prefix + "phase.json":
                return phase
            if name == prefix + "placement-after.json":
                return after
            if name == "i5-native/128-saturation-1/level.json":
                return rung
            return super().read(name, with_hash)

    data = Overlay(a.INPUTS)

    def verify_get():
        phase_report(data, profile, "util_80", 10000, 1024, Fraction(800))

    def verify_r9():
        a.r9_check(probe, reg, "idle")

    def verify_local():
        d1_report(local, reg, 128, "util_80")

    def verify_disk():
        journal_report(journal, reg)

    def verify_pair():
        background_report(pair, reg, "read-128-util_80", loaded, Fraction(800))

    def verify_rung():
        saturation_report(data, profile, 10000)

    def verify_reg():
        validate_registration(reg)

    cases = (
        ("r11_changed", verify_reg, reg["placement"]["primary"], 1, 2),
        ("stopped_ladder", verify_rung, rung, "decision", "invalid"),
        ("incomplete_util_80", verify_get, ledger, "attempts", rows[:-1]),
        ("duplicate_ID", verify_get, rows[1], "id", 0),
        ("lost_receipt", verify_get, phase["measurement"]["dispatch"], "reaps", reaps[:-1]),
        ("failed_outcome", verify_get, rows[1], "issue", "error"),
        ("bad_boundary", verify_get, rows[1]["primary"], "reply_ns", 1),
        ("wrong_rate", verify_get, phase, "offered_ops_per_sec", 799),
        ("changed_term", verify_get, after["leader"], "term", 10),
        ("foreign_host", verify_local, local, "host_id", "a" * 64),
        ("wrong_dispatch", verify_local, local, "dispatch", "dynamic"),
        ("not_paired", verify_local, local, "paired", False),
        ("false_L", verify_local, local, "p99_ns", 80001),
        ("capabilities", verify_r9, probe, "transport", "capabilities"),
        ("loaded_state", verify_r9, probe, "state", "under_load"),
        ("short_reply", verify_r9, probe, "reply_bytes", 63),
        ("late_direction", verify_r9, probe, "late", 1),
        ("wrong_interval", verify_r9, probe, "period_per_direction_ns", 15000001),
        ("deadline", verify_r9, probe, "deadline_ns", 100000001),
        ("bad_pool", verify_r9, probe, "p99_ns", 200001),
        ("missing_direction", verify_r9, probe, "directions", probe["directions"][:-1]),
        ("duplicate_direction", verify_r9, probe["directions"][1], "dst", 1),
        ("unrelated_window", verify_pair, pair, "r9_run", 99),
        ("missing_completion", verify_pair, pair["with_probe"], "attempts", []),
        ("missing_sync", verify_disk, journal, "fsync", {}),
        ("wrong_volume", verify_disk, journal["fsync"], "device_id", "other"),
        ("short_reserve", verify_disk, journal, "free_min_bytes", 64 * 1024**2 - 1),
        ("partial_sync", verify_disk, journal["fsync"], "samples", 9999),
    )
    for verify in dict.fromkeys(row[1] for row in cases):
        verify()
    for name, check, obj, key, bad in cases:
        previous = obj[key]
        obj[key] = bad
        try:
            check()
        except (ValueError, KeyError) as exc:
            result = a.incomplete(str(exc))
        else:
            raise AssertionError(f"unrejected raw mutation {name}")
        finally:
            obj[key] = previous
        yield name, result


def negative(report):
    outcomes = dict(controls(report))
    outcomes.update(raw_controls())
    for name, row in outcomes.items():
        need(row["status"] == "incomplete" and row["reason"] and not row["publishable"] and
             not row["release_eligible"] and all(all(v is None for v in cell.values())
             for cell in row["cells"].values()), name)
    return outcomes
