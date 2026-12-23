"""Verify the chronology and reconstruct the gaps of one complete §205 series."""

MODES = "ABBABAAB"
TIMES = ("ready_ns", "issue_ns", "received_ns", "stored_ns", "checked_ns")


def _require(condition, label):
    if not condition:
        raise ValueError(label)


def _ns(record, key):
    value = record.get(key)
    _require(type(value) is int and value > 0, f"invalid {key}")
    return value


def check_series(number, rows, events, gaps):
    """Check the parent clock against validated native receipts and return 23 CSV rows."""
    _require(type(number) is int and 1 <= number <= len(MODES), "series number")
    _require(len(rows) == len(events) == 24, "incomplete series")
    _require(len(gaps) == 23 and all(type(gap) is int and gap > 0 for gap in gaps),
             "invalid reference gaps")
    mode = MODES[number - 1]
    result = []
    previous_end = None
    previous_event = None
    for index, (row, event) in enumerate(zip(rows, events, strict=True), 1):
        try:
            _require(type(row.get("index")) is int and row["index"] == index, "receipt index")
            for key, value in (("series", number), ("index", index), ("mode", mode)):
                _require(type(event.get(key)) is type(value) and event[key] == value, key)
            _require("target_ns" in event, "missing target")
            ready, issue, received, stored, checked = (_ns(event, key) for key in TIMES)
            start, end = (_ns(row, key) for key in ("outer_start_ns", "outer_finish_ns"))
            before = _ns(row["before"], "wall_ns")
            after = _ns(row["after"], "wall_ns")
            _require(ready <= issue <= before <= start < end <= after <= received <= stored <= checked,
                     "worker and parent clock boundaries")
            reference = gaps[index - 2] if index > 1 else None
            expected_target = previous_end + reference if mode == "A" and index > 1 else None
            target = event["target_ns"]
            _require(type(target) is type(expected_target) and target == expected_target, "target")
            if target is not None:
                _require(target <= issue, "early issue")
            if index > 1:
                _require(previous_event["checked_ns"] <= ready, "next position prepared before check")
                observed_gap = start - previous_end
                prev_finish_to_receive = previous_event["received_ns"] - previous_end
                store = previous_event["stored_ns"] - previous_event["received_ns"]
                check = previous_event["checked_ns"] - previous_event["stored_ns"]
                prepare = ready - previous_event["checked_ns"]
                hold = max(0, target - ready) if target is not None else 0
                dispatch = issue - ready - hold
                startup = start - issue
                accounted = prev_finish_to_receive + store + check + prepare + hold + dispatch + startup
                remaining = observed_gap - accounted
                _require(remaining == 0, "gap accounting")
                result.append(dict(
                    series=number, mode=mode, previous_index=index - 1, index=index,
                    reference_gap_ns=reference, observed_gap_ns=observed_gap,
                    prev_finish_to_receive_ns=prev_finish_to_receive, store_ns=store, check_ns=check,
                    prepare_ns=prepare, hold_ns=hold, dispatch_ns=dispatch, startup_ns=startup,
                    remaining_ns=remaining, target_ns=target, issue_ns=issue,
                    issue_late_ns=issue - target if target is not None else None,
                    start_late_ns=start - target if target is not None else None,
                ))
            previous_end = end
            previous_event = event
        except (ValueError, KeyError) as err:
            raise ValueError(f"series {number}, position {index}: {err}") from err
    return result

