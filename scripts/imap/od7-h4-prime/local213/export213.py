"""One offline receipt per source, followed by a sealed, non-issuing §213 index."""
import argparse
from pathlib import Path
import re

from receipts213 import (ERRORS, KEYS, NO_PUBLICATION, checked_plan, d1, journal,
                         need, paired, read_preflight, uap211)
from observations213 import inspect_observations
from environment213 import assess_environment, estimate_native_archive
from i5_common import same_fields, uint


def check_link(key, binding, pin, plan, campaign, grid, admission, cell, loaded, roles,
               machine, finishes):
    """Source identity only. This never approves the whole run or a latency result."""
    need(key in KEYS and loaded["loaded"] is True and loaded["n"] == 10002,
         "missing loaded witness")
    same_fields(binding, {"candidate": "E", "operation": "get", "route": "owner",
                          "release_eligible": False, "executable_sha256": grid["build_sha256"],
                          "r9_registration_sha256": grid["registration_sha256"],
                          **{k: plan[k] for k in ("machine_id_sha256", "boot_id_sha256")}},
                "process and D1 identity")
    source = campaign["source"]
    same_fields(machine, {k: plan[k] for k in ("machine_id_sha256", "boot_id_sha256")}, "boot")
    need(loaded["run"] == 9 + 3 * KEYS.index(key) and set(finishes) == {"0", "1", "2"}
         and all(uint(value, "slot finish") >= loaded["start_ns"] for value in finishes.values())
         and cell["get"]["release_window_ns"] == 30_000_000_000, "window or slot receipt")
    need(binding["d1"] == dict(source, binaries=plan["binaries"]) and
         grid["build_sha256"] not in plan["binaries"].values() and
         all(plan[k] == source[k] for k in ("machine_id_sha256", "boot_id_sha256", "build_sha256")),
         "distinct D1 and E roles")
    ref = campaign["cells"][key]["reference"]
    same_fields(ref, dict(source, schema_version=2, cell=key), "reference source")
    need(len(ref["arms"]) == 27 and cell["get"]["successful"] == binding["samples_per_key"][key],
         "reference or registered count")
    same_fields(admission, {"binding": {"registration_sha256": pin, "d1_role": "L",
                                        "d1_reference": ref, "phase_sha256": cell["get_phase_sha256"]}},
                "admission source")
    cpu = cell["timer_cpu"]
    need(plan["cpu"] == roles["d1"] and roles["d1"] != roles["r8"] and
         (cpu is None if key.endswith("inflight_1") else cpu == roles["r8"]), "D1/R8 placement")
    clock = binding["clock"]
    origin = uint(clock["mono_ns"], "clock")
    anchor = uint(clock["unix_ns"], "anchor")
    begin = uint(cell["get"]["clock_start_ns"], "GET start")
    end = begin + uint(cell["get"]["drained_elapsed_ns"], "GET drain")
    need(0 < plan["prepared_unix_ns"] <= campaign["end_unix_ns"] <= binding["registered_unix_ns"]
         <= grid["not_before_unix_ms"] * 1_000_000 <= anchor and
         origin <= begin < end <= loaded["start_ns"] <= loaded["first_ns"] <= loaded["last_ns"] and
         anchor + max(loaded["last_ns"], *finishes.values()) - origin < grid["expires_unix_ms"] * 1_000_000,
         "D1 or process clock outside group")
    return True


def compare_group(group, observation, environment):
    """Match only directly comparable facts. Never use a PID as a connection generation."""
    grid = observation.get("grid")
    if not grid:
        return ["grid_unavailable"]
    checks = {
        "build": group["executable_sha256"] == grid["build_sha256"],
        "registration": group["registration"] == grid["registration_sha256"],
        "term": group["term"] == grid["term"],
        "leader": group["leader"] == grid["leader_slot"],
        "epoch": group["epoch"] == grid["epoch"],
        "map": group["map_sha256"] == grid["map_sha256"],
        "lifetime": all(group[k] == grid[k] for k in ("not_before_unix_ms", "expires_unix_ms")),
        "members": len(grid["members"]) == len(group["members"]) == 3,
    }
    for i, (member, seen) in enumerate(zip(group["members"], grid["members"])):
        for field in ("slot", "pid", "generation", "tls_leaf_sha256", "process_start_ticks"):
            checks[f"slot_{i}_{field}"] = member[field] == seen.get(field)
        checks[f"slot_{i}_sdk"] = type(seen.get("connection_generation")) is int and (
            seen["connection_generation"] > 0 and seen["hc2_connections"] == 1)
    timing = environment["timing"]
    required = timing["total_budget_ns"]
    span = (group["expires_unix_ms"] - group["not_before_unix_ms"]) * 1_000_000
    checks["fixed_windows"] = span > timing["fixed_windows_ns"]
    remaining = timing["remaining_registration_ns"]
    checks["whole_group"] = (required is not None and remaining is not None
                             and min(span, remaining) > required)
    return [k for k, ok in checks.items() if not ok]


def observe_environment(root, source, spec):
    snapshot = d1.read_pin(root / spec["filename"], spec["sha256"])
    need(d1.sha(source) == spec["native_sha256"], "archive changed")
    estimate = estimate_native_archive(source)
    need(snapshot["archive_estimate"] == estimate and d1.sha(source) == spec["native_sha256"],
         "estimate differs from archive")
    assessment = assess_environment(snapshot["inventory"], estimate, spec.get("plan"))
    need(snapshot["assessment"] == assessment, "inventory decision changed")
    return dict(snapshot, **NO_PUBLICATION)


def historical(root, spec):
    number = spec["attempt"]
    process = root/"unpacked"/number
    manifest = d1.read_pin(root/f"manifest-{number}.json", spec["manifest_sha256"])

    def seal():
        expected = {k[8:]: pin for k, pin in manifest.items() if k.startswith("process/")}
        need(expected and all(not Path(name).is_absolute() and ".." not in Path(name).parts
                              and not (process/name).is_symlink() and d1.sha(process/name) == pin
                              for name, pin in expected.items()), "process manifest mismatch")
        return expected

    expected = seal()
    observed = inspect_observations(process, executable_sha256=spec["executable_sha256"],
                                    registration_sha256=spec["registration_sha256"])
    need(observed["files"] and all(expected.get(k) == v for k, v in observed["files"].items()),
         "unsealed observations")
    disk = root/"d1"/("fsync-" + spec["fsync"])
    try:
        measured = journal(disk, process, manifest["fsync/fsync.json"])
    except ERRORS as exc:
        measured = None
        observed["stops"].append(dict(code="journal_invalid", error=type(exc).__name__))
        observed["status"] = "stopped"
    machine = [line.split()[0] for line in (process/"machine.txt").read_text().splitlines()]
    need(len(machine) == 2 and all(re.fullmatch("[0-9a-f]{64}", x) for x in machine), "host identity")
    admissions = {}
    for key in observed["cells"]:
        name = f"i5-native/{key}/admission.json"
        admissions[key] = d1.read_pin(process/name, expected[name]).get("binding")
    binding = None
    if "binding.json" in expected:
        binding = d1.read_pin(process/"binding.json", expected["binding.json"])
        need(binding["scope"] != "local_212_model", "virtual binding in saved acquisition")
    need(seal() == expected and d1.read_pin(root/f"manifest-{number}.json", spec["manifest_sha256"])
         == manifest, "source changed during export")
    return dict(observation=observed, journal=measured, process_manifest=expected,
                admission_links=admissions, binding=binding,
                machine_id_sha256=machine[0], boot_id_sha256=machine[1], **NO_PUBLICATION)


def withhold(plan, paired_result, preflight, archive, environment, policy=None):
    reasons = ["historical_group", "preissue_journal_missing", "monotonic_anchor_missing",
               "terminal_data_unverified", "observer_cost_not_accepted"]
    seen = archive["observation"]
    if seen["stops"]:
        reasons.append("incomplete_observations")
    if not archive["journal"]:
        reasons.append("journal_missing")
    if environment and preflight:
        group = preflight["groups"]["P"]
        reasons.extend("uap_" + key for key in compare_group(group, seen, environment["assessment"]))
        if not group["graceful_departure_proved"] or group["exit_codes"] != [0]*3:
            reasons.append("empty_shutdown_only")
    else:
        reasons.append("environment_or_preflight_missing")
    if plan:
        for field in ("machine_id_sha256", "boot_id_sha256"):
            if plan[field] != archive[field]:
                reasons.append("d1_" + field)
        if plan["prepared_unix_ns"] >= (seen.get("grid") or {}).get("expires_unix_ms", 0)*1_000_000:
            reasons.append("d1_plan_after_expiry")
    if not paired_result:
        reasons.append("paired_d1_missing")
    roles = (policy or {}).get("roles")
    if not roles:
        reasons.append("unverified_cpu_map")
    elif preflight and any(m["grid_cpu"] != [roles["grid" + str(m["slot"])]]
                           for m in preflight["groups"]["P"]["members"]):
        reasons.append("grid_placement")
    if not archive["binding"]:
        reasons.append("binding_missing")
    # Keep D1 references in their original receipt until machine and time are joined.
    cells = {}
    for key in KEYS:
        get = seen["cells"].get(key)
        loaded = seen["r9"]["windows"].get(f"read-{key}-on")
        ref = paired_result and paired_result["cells"].get(key)
        link = archive["admission_links"].get(key)
        matched = False
        if get and loaded and ref and link and roles and archive["binding"]:
            try:
                matched = check_link(key, archive["binding"], archive["process_manifest"]["binding.json"],
                                     plan, paired_result, seen["grid"], {"binding": link}, get, loaded,
                                     roles, archive, seen["r9"]["stages"][str(loaded["run"]-1)]["finishes_ns"])
            except ERRORS:
                reasons.append("foreign_link_" + key)
        cells[key] = dict(get_present=get is not None, r9_present=loaded is not None,
                          admission_link_present=link is not None, source_fields_match=matched,
                          paired_present=bool(ref), bound=False, local_p99_ns=None,
                          budget_ns=None, margin_ns=None, verdict=None)
    return dict(reasons=reasons, cells=cells, **NO_PUBLICATION)


def validate_spec(spec):
    need(spec["scope"] == "saved_receipts_only_213" and spec["version"] == 1,
         "unsupported input")
    need(re.fullmatch(r"inventory-[0-9]{2}\.json", spec["environment"]["filename"]), "snapshot")
    groups = spec["archives"]
    need(groups and len({g["attempt"] for g in groups}) == len(groups) and all(
        re.fullmatch("[0-9]{2}", g[k]) for g in groups for k in ("attempt", "fsync")), "archive id")


def export(root, passport, sha256, out):
    out.mkdir(exist_ok=False)
    files, stops, matrix = {}, [], {}

    def record(label, reader):
        try:
            obj = reader()
        except ERRORS as exc:
            stops.append(dict(code=label, error=type(exc).__name__))
            return None
        path = out/(label + ".json")
        uap211.publish(path, obj)
        files[path.name] = d1.sha(path)
        return obj

    def contract():
        spec = d1.read_pin(passport, sha256)
        validate_spec(spec)
        return spec

    spec = record("passport", contract)
    if spec:
        base = root/"section-211"
        env = record("environment", lambda: observe_environment(
            root/"section-213", root/"section-212/native-03/primary.zip", spec["environment"]))
        if env:
            stops.extend(dict(code=r) for r in env["assessment"]["refusals"])
        pre = record("preflight", lambda: read_preflight(base/"run-04", base/"daemon-04.gz", spec["uap"]))
        plan = record("plan", lambda: checked_plan(base/"d1plan", base/"d1build", spec["d1"]))
        campaign = None
        if plan:
            if env:
                for field in ("machine_id_sha256", "boot_id_sha256"):
                    if plan[field] != env["inventory"][field]:
                        stops.append(dict(code="stale_" + field))
            if "completed_sha256" in spec["d1"]:
                campaign = record("paired", lambda: paired(base/"d1plan", base/"d1build", spec["d1"]))
            else:
                stops.append(dict(code="completed_v2_unavailable"))
        for g in spec["archives"]:
            key = g["attempt"]
            source = record("source-" + key, lambda: historical(root/"section-189", g))
            if source:
                decision = record("join-" + key, lambda: withhold(
                    plan, campaign, pre, source, env, spec["environment"].get("plan")))
                if decision:
                    matrix[key] = decision["reasons"]
        if d1.sha(passport) != sha256:
            stops.append(dict(code="changed_passport"))
    need(all(d1.sha(out/k) == v for k, v in files.items()), "export prefix changed")
    index = dict(schema_version=1, scope="saved_receipts_only_213", status="stopped",
                 passport_sha256=sha256, files=files, stops=stops, groups=matrix, **NO_PUBLICATION)
    uap211.publish(out/"index.json", index)
    return d1.sha(out/"index.json")


def verify(out, digest):
    index = d1.read_pin(out/"index.json", digest)
    need(index["status"] == "stopped" and all(index[k] is False for k in NO_PUBLICATION),
         "publication not permitted")
    names = set(index["files"]) | {"index.json"}
    need(not out.is_symlink() and {p.name for p in out.iterdir()} == names and
         all(p.is_file() and not p.is_symlink() for p in out.iterdir()), "changed export namespace")
    for name, pin in index["files"].items():
        d1.read_pin(out/name, pin)
    return index


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("root", type=Path)
    cli.add_argument("passport", type=Path)
    cli.add_argument("sha256")
    cli.add_argument("out", type=Path)
    args = cli.parse_args()
    digest = export(args.root, args.passport, args.sha256, args.out)
    result = verify(args.out, digest)
    print(digest, result["status"], len(result["files"]), "receipts")
    raise SystemExit(1)
