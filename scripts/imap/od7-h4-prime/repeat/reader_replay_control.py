"""Replay the source-specific checks on completed short and full §160 controls."""

import argparse
import hashlib
import json
from pathlib import Path

import reader


SOURCES = (
    ("prime-03", "calibration-e-linux-1"),
    ("paired-02-p", "observation-e-linux-1"),
)


def load(path):
    return json.loads(path.read_bytes())


def check_attempt(root, scope, attempt):
    attempt_root = root / scope / "attempts" / attempt
    folder = attempt_root / "archive"
    data = folder / "data"
    native = data / "evidence"
    receipt = load(data / "attempt-receipt.json")
    spec = receipt["attempt"]
    pair, prime = reader.private_readers()
    transfer = load(folder / "verified-transfer.json")
    # Verify both the original tar stream and the expanded bytes before adapting views.
    _, manifest, export_sha = prime.checked_transfer(folder, spec, transfer["session"])
    get, _, native_sha = pair.manifest_sources(native, manifest["evidence/manifest.json"]["sha256"])
    marker_state = (0, [0, 0, 0])
    sdk_seen, server_seen, dual_epochs, single_epochs = set(), set(), set(), set()
    rows = []
    for index, arm in enumerate(spec["order"]):
        label = f"{attempt} block {index}"
        block = get(f"block-{index:03}.json")
        reader.require((block["index"], block["arm"], block["marked"]) == (index, arm, arm == "B"),
                       f"{label}: different registered block")
        reader.verify_sensor_phase(block["warmup"], False, False, set(), label + " warmup")
        meas = block["measurement"]
        if arm == "A":
            reader.verify_sensor_phase(meas, False, False, set(), label)
            reader.verify_server(pair, block["server_marks"], meas, False, False, dual_epochs, label)
        else:
            reader.verify_sensor_phase(meas, True, True, sdk_seen, label)
            sdk = pair.verify_transport(meas, True, True, sdk_seen, label)
            polls = get(f"owners-block-{index:03}-measurement-poll-successors.json")
            actual = pair.fixed_successors(polls, meas, label)
            server_dual = reader.verify_server(pair, block["server_marks"], meas, True, True, dual_epochs, label)
            identity = {**meas, "transport": None, "request_identities": {"rows": [
                {name: row[name] for name in ("id", "generation", "correlation")}
                for row in meas["transport"]["rows"]], "repeated_stages": 0}}
            reader.verify_sensor_phase(identity, False, True, server_seen, label)
            server_single = reader.verify_server(
                pair, block["server_marks"], identity, False, True, single_epochs, label,
            )
            reader.require(server_dual == server_single, f"{label}: different ReadIndex joins")
            rows.append(dict(block=index, sdk_completed=sdk["complete_poll_joins"], server_joined=server_single["joined"],
                             actual_successors=sum(sum(info["k_histogram"].values()) for info in actual.values())))
        epoch, sizes, _ = pair.server_mark_boundary(block, *marker_state, True, True, label)
        marker_state = (epoch, sizes)
    metrics = prime.six_p99(get, spec, 2)
    historical = load(attempt_root / "analysis.json")
    ticks, by_process, rounding = reader.measured_cpu(historical, spec)
    marker = reader.marker_contrast(ticks, rounding, metrics)
    if scope == "paired-02-p":
        stops = [key for key, row in marker["p99"].items() if not row["within_5_percent"]]
        reader.require(marker["cpu_within_20_percent"] and set(stops) == {
            "follower_slot_1/reply_from_schedule", "follower_slot_1/reply_from_sdk",
        } and not marker["passed"], "the archived full marker comparison must still stop")
    return dict(scope=scope, attempt=attempt, semantics="replay of archived dual capture with server-only identity view",
                measured_blocks=len(spec["order"]), evidence_sha256=native_sha, export_sha256=export_sha,
                archive_sha256=transfer["archive_sha256"], marked=rows, six_p99=metrics,
                cpu_ticks_by_process=by_process, observed_marker_effect=marker)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive_root", type=Path, help="section-160 or a fresh complete restoration")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    source = args.archive_root.resolve(strict=True)
    records = [check_attempt(source, scope, attempt) for scope, attempt in SOURCES]
    content = json.dumps(records, indent=2, sort_keys=True, allow_nan=False) + "\n"
    with args.output.open("x", encoding="utf-8", newline="\n") as result:
        result.write(content)
    print("verified", [(row["attempt"], len(row["marked"]), sum(b["sdk_completed"] for b in row["marked"]))
                       for row in records], hashlib.sha256(content.encode()).hexdigest())


if __name__ == "__main__":
    main()
