"""Read the five short P positions before comparing any full position's storage."""

import argparse
from pathlib import Path
import time

from p_readback import BASE, BUILD_PIN, FIXTURE_SCOPE, REGISTRY_PIN, digest, exact, fmt, native, need, read, run, specs, write

VOLUMES = {"local": "required_local_bytes", "temp": "required_temporary_bytes",
           "persistent": "required_persistent_bytes"}


def forecast(row, calibration, sample, evaluation_ns, offline):
    exact(sample["specification"], row["specification"], "storage observation for another position")
    exact(sample["basis"], FIXTURE_SCOPE if offline else "independent_preissue", "storage observation provenance")
    before, expiry = sample["observed_unix_ns"], sample["valid_until_unix_ns"]
    need(type(before) is type(expiry) is int and 0 < before <= evaluation_ns <= expiry,
         "fresh storage observation unavailable")
    free = sample["free"]
    exact(sorted(free), sorted(VOLUMES), "free volume roster")
    need(all(type(n) is int and n >= native.FLOOR for n in free.values()), "protected free reserve")
    expected = calibration["space"]["peak"]
    budget = fmt.prior.budget(calibration["generator"], expected, free)
    missing = {v: budget[field]-free[v] for v,field in VOLUMES.items() if free[v] < budget[field]}
    export_cap = 3*budget["projected_export_bytes"] <= 4*1024*native.MIB
    exact(budget["passed"], export_cap and not missing, "forecast arithmetic mismatch")
    return dict(position=row["position"], specification=row["specification"],
                short_position=calibration["position"], short_index=calibration["source_index_sha256"],
                observed_unix_ns=before, valid_until_unix_ns=expiry, free=free, peak=expected,
                budget=budget, missing_bytes=missing, three_export_cap_passed=export_cap,
                ready_for_separate_admission=False)


def width_checked(doc, expected_sha, positions, scope):
    exact(digest(doc), expected_sha, "storage index changed")
    observations = read(doc)
    exact([observations["scope"], observations["registration"], observations["build"]],
          [scope, REGISTRY_PIN, BUILD_PIN], "storage index scope")
    exact(sorted(observations["positions"]), sorted(positions), "storage index position roster")
    return observations


def evaluate(short_source, short_pin, sample_path, sample_pin, out, *, offline=False):
    need(out.is_relative_to(BASE) and out != BASE, "output outside §185 P")
    out.mkdir()
    try:
        plans, entries, _ = specs()
        full = entries[5:]
        want = [row["position"] for row in full]
        scope = FIXTURE_SCOPE if offline else "native"
        pinned = width_checked(sample_path, sample_pin, want, scope)
        run(short_source, out/"short-readback", offline, limit=5, expected_index=short_pin)
        recalculated = read(out/"short-readback/positions.json")
        exact([p["position"] for p in recalculated], [p["key"] for p in plans[:5]], "five short inputs")
        need(all(p["source_kind"] == scope and p["decision"]["calibration_passed"] is True
                 and p["coverage"]["blocks"] == 4 and p["joined"] == 2048 for p in recalculated),
             "incomplete short control")
        by_cell = {p["cell"]: p for p in recalculated}
        observed_at = pinned["fixture_evaluation_unix_ns"] if offline else time.time_ns()
        results = [forecast(row, by_cell[plan["cell"]], pinned["positions"][row["position"]], observed_at, offline)
                   for row, plan in zip(full, plans[5:], strict=True)]
        exact(digest(sample_path), sample_pin, "storage index changed during replay")
        exact(digest(short_source/"campaign-input.json"), short_pin, "short input changed during replay")
        summary = dict(scope=scope, storage_sha256=sample_pin, short_input_sha256=short_pin,
                       registration=REGISTRY_PIN, build=BUILD_PIN, evaluation_unix_ns=observed_at,
                       short_positions=len(recalculated), evaluated_full_positions=len(results),
                       released_full_positions=0, issued_gets=0, execution_authorized=False,
                       passes=sum(item["budget"]["passed"] for item in results), positions=results)
        write(out/"forecast.json", summary)
        return summary
    except (ValueError, KeyError, TypeError, OSError, ArithmeticError, IndexError, AssertionError) as error:
        write(out/"refused.json", dict(reason=str(error), issued_gets=0, execution_authorized=False))
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--short-source", type=Path, required=True)
    parser.add_argument("--short-index-sha256", required=True)
    parser.add_argument("--storage", type=Path, required=True)
    parser.add_argument("--storage-sha256", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--offline-fixture", action="store_true")
    args = parser.parse_args()
    result = evaluate(args.short_source.resolve(), args.short_index_sha256, args.storage.resolve(),
                      args.storage_sha256, args.out.resolve(), offline=args.offline_fixture)
    print("forecasts", result["evaluated_full_positions"], "passed", result["passes"],
          "measurement releases", result["released_full_positions"])
    if result["passes"] != result["evaluated_full_positions"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()

