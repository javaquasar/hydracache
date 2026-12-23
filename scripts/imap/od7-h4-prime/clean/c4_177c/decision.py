"""Reconstruct the size gates from the validated prefix. A skip never consumes a key."""
from c4_177.matrix import compare_pair, digest, json_bytes, need, roster


ROWS = roster()[4:]


def population(record):
    name = record["attempt_id"]
    ranks = record["metrics"]["ranks"]
    groups = {arm: {} for arm in "AB"}
    for row in ranks:
        arm, role = row["arm"], row["role"]
        need(row["position"] == name and arm in groups and role in ("all", "F0", "F1", "L2")
             and role not in groups[arm] and type(row["count"]) is int and row["count"] > 0
             and row["rank"] == (row["count"] * 99 + 99) // 100
             and type(row["schedule_ns"]) is int and row["schedule_ns"] > 0, "C4 rank identity")
        groups[arm][role] = row
    for group in groups.values():
        need(len(group) == 4 and group["all"]["count"] == 49152
             and sum(group[r]["count"] for r in ("F0", "F1", "L2")) == 49152, "C4 full arm population")
    return groups


def decide(records):
    """Use physical count for the ledger, registration ordinal for the schedule."""
    cursor, blocked, skipped, pairs, first = 0, set(), [], [], None
    for record in records:
        need(cursor < len(ROWS) and record["ordinal"] == cursor and record["metrics"]["passed"] is True
             and record["attempt_id"] == ROWS[cursor].attempt_id, "position outside eligible prefix")
        row = ROWS[cursor]
        item = row, population(record), digest(json_bytes(record))
        if cursor % 2:
            by_policy = {v[0].policy: v for v in (first, item)}
            b, e = by_policy["B"], by_policy["E"]
            result = compare_pair(b[0], b[1], e[0], e[1])
            for vals in result["arms"].values():
                del vals["diagnostic"]
            pairs.append(dict(result, confirmations=dict(B=b[2], E=e[2])))
            if not result["passed"]:
                blocked.add(row.payload_bytes)
            first = None
        else:
            first = item
        cursor += 1
        while cursor < len(ROWS) and ROWS[cursor].payload_bytes in blocked:
            skipped.append(ROWS[cursor].attempt_id)
            cursor += 1
    return dict(pairs=pairs, blocked=sorted(blocked), skipped=skipped,
                next_index=cursor if cursor < len(ROWS) else None, finished=cursor == len(ROWS))


def next_slot(confirmed):
    index = decide(confirmed)["next_index"]
    need(index is not None, "no eligible C4 pair remains")
    return index
