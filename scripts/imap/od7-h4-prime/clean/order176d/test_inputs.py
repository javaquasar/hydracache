"""Isolated native input faults. Each uses a fresh directory, never a stand command."""
import argparse
from pathlib import Path
import shutil

from handoff import CYCLE, RUN_CFG, cycle_env, invoke, preflight
import matrix as m


BAD_INPUTS = {
    "config-path": ("config", "config paths differ"),
    "config-bytes": ("config", "config SHA-256 differs"),
    "wrong-pacer": ("config", "Linux pacer CPU differs"),
    "wrong-count": ("config", "block plan or control parameters"),
    "reference-bytes": ("reference_pin", "reference SHA-256 differs"),
    "reference-placeholder": ("reference_pin", "expected lowercase SHA-256"),
    "previous-build": ("native_admission", "build or harness CPU affinity differs"),
    "wrong-position": ("native_admission", "different §176b position"),
    "daemon-only": ("native_admission", "build or harness CPU affinity differs"),
    "mask-harness": ("native_admission", "build or harness CPU affinity differs"),
    "missing-contract": ("native_admission", "block plan differs"),
    "mask-member": ("registered_inputs", "member CPU masks differ"),
    "mask-grid": ("registered_inputs", "grid CPU masks differ"),
    "warmup-contract": ("registered_inputs", "registered keys"),
    "measurement-contract": ("registered_inputs", "registered keys"),
}
POSITION = "aa-1-cap4"
PRIOR = Path("target/od7-pipeline-075/section-176c/trial-01/registration")


def inputs(trial, output, label, p):
    cfg = m.configuration(p, output)
    data = output / "inputs"
    data.mkdir()
    cfg_path, path = data / "config.json", data / "reference.json"
    original = trial / "registration" / POSITION / "reference.json"
    ref = m.read(original)
    if label == "wrong-pacer":
        cfg["control"]["pacer_cpu"] = 3
    elif label == "wrong-count":
        cfg["warmup_operations"] += 1
    elif label == "daemon-only":
        ref["build"]["daemon_sha256"] = "0" * 64
    elif label == "mask-harness":
        ref["cpu"]["harness"] = "0-6"
    elif label == "mask-member":
        ref["cpu"]["members"][2] = "0-6"
    elif label == "mask-grid":
        ref["cpu"]["grid"][0] = "5"
    elif label == "missing-contract":
        del ref["plans"]["block-000-warmup"]
    elif label.endswith("-contract"):
        phase = label.split("-")[0]
        ref["plans"][f"block-007-{phase}"]["schedule_sha256"] = "0" * 64

    m.save(cfg_path, cfg)
    if label == "previous-build":
        shutil.copyfile(PRIOR / POSITION / "reference.json", path)
    elif label == "wrong-position":
        shutil.copyfile(trial / "registration/aa-1-original/reference.json", path)
    elif ref == m.read(original):
        shutil.copyfile(original, path)
    else:
        m.save(path, ref)
    entry = dict(position=POSITION, case=POSITION, reference_sha256=m.sha(path), config_sha256=m.sha(cfg_path))
    env = cycle_env(data, output, entry)
    if label == "config-path":
        other = data / "other.json"
        shutil.copyfile(cfg_path, other)
        env[RUN_CFG] = str(other)
    elif label == "reference-placeholder":
        env["HC_OD7_ORDER176D_REFERENCE_SHA256"] = "scripted-local-input"
    elif label in ("reference-bytes", "config-bytes"):
        changed = path if label.startswith("reference") else cfg_path
        before = m.read(changed)
        with changed.open("ab") as file:
            file.write(b"\n")
        m.same(m.read(changed), before, "expected identical decoded input")
    m.save(output / "expected.json", dict(**entry, label=label, expected_stage=BAD_INPUTS[label][0],
           requested_reference=env["HC_OD7_ORDER176D_REFERENCE_SHA256"],
           actual_reference=m.sha(path), actual_config=m.sha(cfg_path)))
    return env


def run(trial, exe, build, pin, out):
    binaries = preflight(exe, build)
    rows = m.catalog(build / "export")
    m.anchored(trial, rows, binaries, m.sha(build / "od7-order176d.json"), pin)
    out.mkdir()
    results = []
    for label, (stage, reason) in BAD_INPUTS.items():
        folder = out / label
        proof = folder / "evidence"
        proof.mkdir(parents=True)
        env = inputs(trial, folder, label, rows[POSITION])
        status = invoke(exe, CYCLE, folder, env)
        answer = m.read(proof / "input-rejection.json")
        m.need(status == 101 and answer["stage"] == stage and reason in answer["error"]
               and answer["passed"] is False and answer["attempted_blocks"] == 0, label)
        expected = {"input-rejection.json", "scope.json", "manifest.json"}
        if stage == "native_admission":
            expected.add("owners-reference-rejected.json")
        if stage == "registered_inputs" or label == "reference-bytes":
            expected.add("owners-reference.json")
        m.need({x.name for x in proof.iterdir()} == expected, label + ": unexpected file")
        m.same(m.read(proof / "manifest.json")["files"],
               {n: m.sha(proof / n) for n in expected - {"manifest.json"}}, label + ": inventory")
        results.append(dict(case=label, stage=stage, error=answer["error"], status=status, attempted_blocks=0,
                            manifest_sha256=m.sha(proof / "manifest.json")))
    m.save(out / "summary.json", dict(**m.SCOPE, registry_sha256=pin, rejections=results))
    print("verified rejections", len(results), flush=True)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    for name in ("trial", "exe", "build", "output"):
        cli.add_argument(name, type=Path)
    cli.add_argument("pin")
    args = cli.parse_args()
    run(args.trial.resolve(), args.exe.resolve(), args.build.resolve(), args.pin, args.output.resolve())
