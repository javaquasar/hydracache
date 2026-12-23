"""Replay a §161 instrumented archive using the pinned observer and the new C1 gate."""

from pathlib import Path
import sys

from reader import pinned_source, private_module, replace_once


HERE = Path(__file__).resolve().parent
BASE = HERE.parent / "observe_replay.py"
BASE_SHA = "a6dd7bb515ecddbf733682d0e4b5a8b562e6b799fe56438de08e8976f441177a"
C1_POSITIVE_STOP = "c1_b_positive_control_missing_resolved_window_update_pause"
C1_POSITIVE_MINIMUM = 1


def c1_positive_controls(details):
    """Select only pauses with a unique matched standalone control read and ordered ACK/TX."""
    matches = []
    for row in details:
        if (row["status"] == "resolved"
                and row.get("window_link_candidate") is True
                and row.get("outstanding_class") == "standalone_window_update"
                and row["window_pause"] == "at_least_25ms"
                and row.get("window_ack_vs_reply_tx") == "before_tx"):
            matches.append({"block": row["block"], "id": row["id"], "slot": row["slot"],
                            "write_to_tx_prefix_ns": row["final_write_to_tx_prefix_ns"]})
    return matches


def observer_source(source):
    edits = (
        ('from observe_install import HERE, OBSERVER',
         'from observe_install import HERE, OBSERVER\n'
         'OBSERVER = OBSERVER.parent.parent / "section-161" / "observer"'),
        ('            and registration["network_kind"] == "private_netns"',
         '            and registration["observation_sensors"] == spec["sensors"] == "both"\n'
         '            and registration["network_kind"] == "private_netns"'),
        ('    shape = (order, registration["operations_per_block"], registration["warmup_operations"])\n'
         '    require((stage == "calibration" and shape == ("ABBA", 1024, 271))\n'
         '            or (stage == "observation" and shape in {("ABBABAAB", 12288, 1024), ("BAABABBA", 12288, 1024)}),',
         '    count, warmup = registration["operations_per_block"], registration["warmup_operations"]\n'
         '    full_count = 16_384 if generator == "c1" else 12_288\n'
         '    require((stage == "calibration" and order in {"ABBA", "BAAB"} and (count, warmup) == (1024, 271))\n'
         '            or (stage == "observation" and order in {"ABBABAAB", "BAABABBA"} and (count, warmup) == (full_count, 1024)),'),
        ('    return stage == "observation" and (variant == "B" or (generator == "linux" and variant in {"C", "E"}))',
         '    return stage == "observation" and generator == "linux" and variant in {"B", "C", "E"}'),
        ('    if stage == "observation" and generator == "c1" and variant in {"D", "E"}:',
         '    if stage == "observation" and generator == "c1" and variant == "B":\n'
         '        matches = c1_positive_controls(details)\n'
         '        summary["c1_b_positive_control"] = {"minimum": C1_POSITIVE_MINIMUM, "resolved_pauses": matches}\n'
         '        if len(matches) < C1_POSITIVE_MINIMUM:\n'
         '            stops.append(C1_POSITIVE_STOP)\n'
         '    if stage == "observation" and generator == "c1" and variant in {"D", "E"}:'),
    )
    for old, new in edits:
        source = replace_once(source, old, new)
    return source


def private_observer():
    paths = sys.path[:]
    try:
        sys.path.insert(0, str(BASE.parent))
        return private_module("_repeat_observer", BASE, observer_source(pinned_source(BASE, BASE_SHA)),
                              c1_positive_controls=c1_positive_controls,
                              C1_POSITIVE_STOP=C1_POSITIVE_STOP, C1_POSITIVE_MINIMUM=C1_POSITIVE_MINIMUM)
    finally:
        sys.path[:] = paths


if __name__ == "__main__":
    raise SystemExit(private_observer().main())
