"""Reconcile per-block resource counters and aggregate by phase and incarnation."""

from od7_verify_fixture import digest, file_bytes, read_json, require
from verify_sidecars import resource_interval, verify_window


PHASES = ("warmup", "window", "drain", "window_and_drain")
CPU = ("user_ticks", "system_ticks")
COUNTERS = (*CPU, "voluntary", "involuntary")


def block_resources(block, run, diag, exported=None):
    results = {}
    for name in ("warmup", "measurement"):
        phase = block[name]
        if phase is None:
            continue
        if diag is not None:
            filename = f"window-{block['index']:03}-{name}.json"
            raw = file_bytes(diag, filename)
            entry = exported[f"diag/{filename}"]
            require(len(raw) == entry["bytes"] and digest(raw) == entry["sha256"],
                    f"{filename}: resource file differs from its export seal")
            proof = verify_window(read_json(raw), phase, block["index"],
                                  name, name == "measurement" and block["marked"], run)
            for entry in proof["cpu"]:
                for stage, sample in entry.items():
                    results.setdefault(stage, []).append(sample)
        counters = phase["resources"]
        require(all([sample["process"] for sample in counters[key]] == run["processes"]
                    for key in ("before", "window_end", "after")), "wrong CPU process roster at phase boundary")
        end = phase["phase"]["elapsed_ns"]
        window = phase["window_end_ns"]
        if diag is None and name == "warmup":
            phases = (("warmup", "before", "after", end),)
        elif name == "measurement":
            combined = (("window_and_drain", "before", "after", end),)
            phases = combined if diag is not None else (
                ("window", "before", "window_end", window),
                ("drain", "window_end", "after", end - window),
                *combined,
            )
        else:
            phases = ()
        for stage, start, finish, duration in phases:
            rows = []
            for first, last in zip(counters[start], counters[finish]):
                require(first["process"] == last["process"], "CPU boundary changes the process roster")
                a = first if first["threads"] is not None else {
                    **first, "threads": {"Err": "native H4 omits TIDs at the issuance boundary"},
                }
                b = last if last["threads"] is not None else {
                    **last, "threads": {"Err": "native H4 omits TIDs at the issuance boundary"},
                }
                rows.append(resource_interval(first, last, a, b, duration, run["clk_tck"], stage))
            results[stage] = rows
    return results


def count_metric(values, expected):
    present = [value for value in values if value is not None]
    return {"sum_observed": sum(present) if present else None,
            "observed_blocks": len(present), "expected_blocks": expected,
            "complete": len(present) == expected and expected > 0}


def aggregate_resources(blocks, arm, order):
    expected = order.count(arm)
    phases = {}
    for stage in PHASES:
        grouped = {}
        for block in blocks:
            if block["arm"] != arm:
                continue
            for sample in block["resources"].get(stage, []):
                proc = sample["process"]
                key = proc["role"], proc["slot"]
                group = grouped.setdefault(key, {})
                require(block["index"] not in group, f"{arm}/{stage}: duplicate resource block")
                group[block["index"]] = sample
        processes = []
        for group in grouped.values():
            samples = list(group.values())
            first = samples[0]
            require(all(sample["process"] == first["process"] and
                        sample["process_start_ticks"] == first["process_start_ticks"] and
                        sample["clk_tck"] == first["clk_tck"] for sample in samples),
                    f"{arm}/{stage}: changed process incarnation or CLK_TCK")
            grouped_tids = {}
            for sample in samples:
                for row in sample["matched_tids"]:
                    grouped_tids.setdefault((row["tid"], row["start_ticks"]), []).append(row)
            processes.append({
                "process": first["process"], "process_start_ticks": first["process_start_ticks"],
                "clk_tck": first["clk_tck"], "sampled_blocks": sorted(group),
                "cpu": {key: count_metric([sample[key] for sample in samples], expected) for key in CPU},
                "duration_ns": count_metric([sample["duration_ns"] for sample in samples], expected),
                "blocks_below_tick_quantum": [i for i, sample in group.items()
                                              if sample["duration_below_tick_quantum"]],
                "matched_tid_totals": {
                    key: count_metric([(sample["matched_tid_totals"] or {}).get(key)
                                       for sample in samples], expected) for key in COUNTERS
                },
                "coverage_by_block": {
                    index: {"matched": len(sample["matched_tids"]),
                            "unmatched_before": len(sample["unmatched_before"]),
                            "unmatched_after": len(sample["unmatched_after"]),
                            "unreadable_before": sample["unreadable_before"],
                            "unreadable_after": sample["unreadable_after"]}
                    for index, sample in group.items()
                },
                "matched_tids": [
                    {"tid": tid, "start_ticks": start,
                     **{key: count_metric([row[key] for row in rows], expected) for key in COUNTERS}}
                    for (tid, start), rows in sorted(grouped_tids.items())
                ],
            })
        phases[stage] = {"expected_blocks": expected, "processes": processes}
    return phases
