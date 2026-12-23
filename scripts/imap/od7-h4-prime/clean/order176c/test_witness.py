"""One-file semantic mutations of real historical evidence and local scope controls."""

from argparse import ArgumentParser
from copy import deepcopy
import json
from pathlib import Path
from unittest.mock import patch

from witness import (NAMES, STAGES, WORK, adapter, boundary_checks, directory_reader, freeze_s2,
                     prior, require, target_scope)


def encode(obj):
    return (json.dumps(obj, sort_keys=True, indent=2) + "\n").encode()


def put(path, obj):
    with path.open("xb") as file:
        file.write(encode(obj))


def verify_mutations(work, local, output):
    output.mkdir()
    stage = work / STAGES[0]
    folder = stage / "attempts" / NAMES[0]
    evidence = folder / "archive/data"
    get = directory_reader(evidence)
    spec, = [s for s in directory_reader(stage)("registration.json")["attempts"] if s["attempt_id"] == NAMES[0]]
    build, _ = freeze_s2.check_build(work)
    s2 = adapter.check_s2(folder)
    native = adapter.bridge.audit_full(stage, spec, build)
    roster = get("stand-s2/gate/roster.json")
    owner_names = s2["owners"]["boundaries"]
    docs, export_sha, archive_sha = prior.read_export(folder)
    native_pair, native_prime = adapter.bridge.clean_modules()[0].private_readers()
    grid = native_pair.verify_placement_transfer(evidence, native["grid_request"], get("namespace.json"), spec["attempt_id"])
    suite = {}
    network_name = "evidence/network-active.json"
    before_issue = "evidence/owners-block-000-before-issue.json"

    def add(name, path, keys, value, validator, expected, *, delete=False):
        original = get(path)
        case = deepcopy(original)
        if not delete:
            target = case
            for key in keys[:-1]:
                target = target[key]
            require(target[keys[-1]] != value, "mutation did not change the field")
            target[keys[-1]] = value
        mutated = None if delete else case

        def changed(query):
            if query == path:
                require(not delete, "missing required witness " + path)
                return deepcopy(mutated)
            return get(query)

        before_sha = prior.digest((evidence / path).read_bytes())
        try:
            validator(changed, path, mutated)
        except (ValueError, KeyError) as error:
            require(expected in str(error), f"{name}: wrong rejection reason: {type(error).__name__} {error}")
            result = dict(document=path, path=keys, mutation="delete_document" if delete else "set_field",
                          original_sha256=before_sha, result="REJECTED", expected_reason=expected)
            if mutated is not None:
                put(output / f"{name}.json", mutated)
                result["mutated_sha256"] = prior.digest((output / f"{name}.json").read_bytes())
            put(output / f"{name}-result.json", result)
            suite[name] = result
            print(name, "REJECTED", expected, flush=True)
        else:
            raise ValueError(f"{name}: accepted a single altered input")
        require(prior.digest((evidence / path).read_bytes()) == before_sha, "changed original evidence")

    def boundary(read, path, value):
        boundary_checks(read, spec, owner_names)

    def placement(read, path, value):
        prior.check_placement(read, roster)

    def gate(read, path, value):
        prior.check_gate(read, {name for name in docs if name.startswith("stand-s2/")})

    def cpu(read, path, value):
        native_prime.verify_cpu(lambda n: read("evidence/" + n), get("evidence/run.json"), spec,
                                grid, native["grid_thread_attestation"])

    def network(read, path, value):
        auditor = adapter.bridge.base.c
        audit_read = auditor.read
        def get_network(file):
            if file == evidence / network_name:
                return read(network_name)
            return audit_read(file)
        with patch.object(auditor, "read", get_network):
            adapter.bridge.base.require_windows(evidence, evidence / "evidence", spec)

    def completion(read, path, value):
        patched = dict(docs)
        patched[path] = encode(value)
        with patch.object(prior, "read_export", return_value=(patched, export_sha, archive_sha)):
            prior.verify(folder)

    boundary(get, None, None)
    placement(get, None, None)
    gate(get, None, None)
    cpu(get, None, None)
    network(get, None, None)
    completion(get, "evidence/verdict.json", get("evidence/verdict.json"))
    add("missing-before-issue", before_issue, [], None, boundary, "missing required witness", delete=True)
    add("before-issue-failed", before_issue, ["passed"], False, boundary, "observed owner boundary")
    add("before-issue-wrong-phase", before_issue, ["boundary"], "block-000-before",
        boundary, "observed owner boundary")
    add("term", before_issue, ["observation", "Ok", "placement", "leader", "term"], 2,
        boundary, "leader term or epoch")
    add("epoch", before_issue, ["observation", "Ok", "placement", "leader", "epoch"], 4,
        boundary, "leader term or epoch")
    for role in ("primary", "backup"):
        old = get(before_issue)["observation"]["Ok"]["owners"][0][role]
        add(role, before_issue, ["observation", "Ok", "owners", 0, role], (old + 1) % 3,
            boundary, "observed owner boundary")
    add("readiness", "evidence/block-000.json", ["readiness", "at_window", "Ok", 0, "status"], 503,
        boundary, "readiness or quorum")
    add("placement-process", "evidence/placement-threads-after.json", ["members", 0, "pid"],
        roster["members"][0]["pid"] + 1, placement, "placement threads after differs")
    add("s2-order", "evidence/s2-admission.json", ["order"], [0, 1, 2], gate, "native S2 admission")
    name = "evidence/cpu-block-000-measurement.json"
    timer = get(name)["boundaries"]["before"]["timer"]["Ok"]
    cpu_key = next(k for k in ("affinity", "cpus", "affinity_list") if k in timer)
    current = timer[cpu_key]
    replacement = [1] if isinstance(current, list) else ("1" if isinstance(current, str) else 1)
    add("timer-cpu", name, ["boundaries", "before", "timer", "Ok", cpu_key], replacement,
        cpu, "CPU block 0 measurement before")
    qdisc = get(network_name)["qdisc"]
    idx = next(i for i, row in enumerate(qdisc) if row["kind"] == "netem")
    delay = qdisc[idx]["options"]["delay"]["delay"]
    add("observed-network-delay", network_name, ["qdisc", idx, "options", "delay", "delay"], delay * 2,
        network, "native and structured qdisc JSON disagree")
    add("status", "evidence/verdict.json", ["passed"], False, completion, "technical refusal")

    control = directory_reader(local)
    observed = control("local.json")
    block = control("contracts-before.json")[0]["block"]
    require(observed["dispatch_scope"] == "planned_only" and observed["network"] == "loopback"
            and observed["netem"] is observed["grid_verified"] is False
            and block["dispatch"]["namespace_isolated"] is True, "missing actual loopback scope contrast")

    def read_local(query):
        if query == "config.json":
            return {"network": {"kind": "private_netns" if block["dispatch"]["namespace_isolated"] else "loopback"}}
        if query == "evidence/run.json":
            return {"network_kind": observed["network"]}
        return control(query)

    try:
        target_scope(read_local)
    except prior.WitnessError as error:
        require(str(error) == "expected observed private network", "wrong loopback rejection")
    else:
        raise ValueError("planned dispatch promoted loopback evidence")
    suite["loopback-dispatch"] = dict(result="REJECTED", expected_reason="expected observed private network",
                                     observed_scope="loopback", planned_namespace_isolated=True)
    put(output / "summary.json", dict(accepted_unmodified_validators=6, rejected=len(suite), controls=suite,
                                      issued=False, qualification=False))
    print("rejected controls", len(suite), flush=True)


if __name__ == "__main__":
    cli = ArgumentParser(description=__doc__)
    cli.add_argument("output", type=Path)
    cli.add_argument("--work", type=Path, default=WORK)
    cli.add_argument("--loopback", type=Path,
                     default=WORK.parent / "section-176b/rust02/local-01-calibration-1-original/evidence")
    args = cli.parse_args()
    verify_mutations(args.work.resolve(strict=True), args.loopback, args.output)
