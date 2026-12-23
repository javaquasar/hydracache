"""Local native preflight only. No command for issuing an attempt."""
import argparse
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "order176d"))
import handoff as previous
import matrix as m

PREFIX = "imap_od7::h4_ax42::order176e::od7_order176e_"
DRY = PREFIX + "preflight"
ISSUED = PREFIX + "s2_issued"
OLD = "od7_h4_ax42_pair"


def invoke(binary, test, at, env, reason=None):
    # The two operational selectors may only exercise their mandatory denial.
    m.need(test == DRY or (test in (OLD, ISSUED) and reason and
           not any("AUTHORITY" in k or "ISSUE" in k for k in env)), "unissued only")
    at.mkdir()
    with (at / "test.log").open("xb") as f:
        result = subprocess.run([binary, "--ignored", "--exact", test, "--test-threads=1", "--nocapture"],
                                stdout=f, stderr=subprocess.STDOUT, env=env, timeout=60)
    with (at / "test.exit").open("x") as f:
        print(result.returncode, file=f)
    log = (at / "test.log").read_text()
    if reason is None:
        m.successful(at, test)
    else:
        m.need(result.returncode != 0 and reason in log and "1 failed" in log, log[-800:])


def run(trial, binary, build):
    binaries = previous.preflight(binary, build)
    manifest = m.read(build / "od7-order176e.json")
    rows = m.catalog(build / "export")
    trial.mkdir()
    homes = trial / "registration"
    homes.mkdir()
    samples = {}
    for name, p in rows.items():
        dest = homes / name
        dest.mkdir()
        root = trial / name
        root.mkdir()
        samples[name] = previous.record_space(root, p)
        cfg = dest / "config.json"
        m.save(cfg, m.configuration(p, root))
        initial = m.sha(cfg)
        env = previous.arguments(dest, name)
        previous.invoke(binary, previous.REGISTER, dest, env)
        m.successful(dest, previous.REGISTER)
        m.need(initial == m.sha(cfg), "registration config changed")
        ref = dest / "reference.json"
        m.check_reference(m.read(ref), p, binaries)
        samples[name].update(config_sha256=initial, reference_sha256=m.sha(ref))
    # Freeze all fourteen before passing any reference to the second entry point.
    m.save(trial / "inputs.json", samples)
    seal = m.sha(trial / "inputs.json")
    print("sealed", seal, flush=True)
    index = {}
    plans = m.read(build / "export" / "plans.json")
    for name, p in rows.items():
        dest = homes / name
        out = trial / name / "export"
        out.mkdir()
        env = previous.arguments(dest, name) | {
            previous.RUN_CFG: str(dest / "config.json"),
            "HC_OD7_ORDER176E_OUTPUT": str(out),
            "HC_OD7_ORDER176E_CONFIG_SHA256": samples[name]["config_sha256"],
            "HC_OD7_ORDER176E_REFERENCE_SHA256": samples[name]["reference_sha256"],
        }
        invoke(binary, DRY, trial / name / "native", env)
        files = {f.name: m.sha(f) for f in out.iterdir()}
        m.need(set(files) == {"plan.json", "warmup-plan.json", "owners-reference.json", "preflight.json",
                              "order176b.json", "manifest.json"}, "preflight inventory")
        row = m.read(out / "preflight.json")
        expected = dict(mode="offline-preflight", diagnostic_only=True, qualification=False, synthetic=True,
                        issued=False, execution_authorized=False, get_count=0, preload_operations=0,
                        stages_planned=2*len(p["blocks"]), position=name, binding=p["binding"], plans=p["plans"],
                        config_sha256=samples[name]["config_sha256"], source_sha256=m.SOURCE, matrix_sha256=m.MATRIX_SHA,
                        overlay_sha256=manifest["overlay_sha256"], build=binaries)
        m.same({k: row[k] for k in expected}, expected, "native receipt binding")
        m.same(m.read(out / "owners-reference.json"),
               dict(sha256=samples[name]["reference_sha256"], reference=m.read(dest / "reference.json")),
               "reference content and original bytes")
        for role, filename in (("warmup", "warmup-plan.json"), ("measurement", "plan.json")):
            m.same(m.read(out / filename), plans[p["plans"][role+"_sha256"]], "full "+role+" plan")
        index[name] = files
        print(name, files["manifest.json"], flush=True)
    m.need(m.sha(trial / "inputs.json") == seal, "sealed inputs changed")
    m.save(trial / "preflight-index.json", index)
    controls = trial / "negative"
    controls.mkdir()
    # Last row is comparison-2-original. Its sibling has the same dimensions and order.
    other = homes / "comparison-2-cap4" / "reference.json"
    cases = [
        ("config-pin", DRY, {"HC_OD7_ORDER176E_CONFIG_SHA256": "0"*64}, "preflight config SHA-256 differs"),
        ("ref-pin", DRY, {"HC_OD7_ORDER176E_REFERENCE_SHA256": "1"*64}, "reference SHA-256 differs"),
        ("sibling", DRY, {"HYDRACACHE_OD7_FIXED_OWNERS_REFERENCE": str(other)}, "reference SHA-256 differs"),
        ("two-configs", DRY, {previous.REG_CFG: str(other.parent / "config.json")}, "config paths differ"),
        ("ordinary", OLD, {}, "stand execution is unissued"),
        ("no-issue", ISSUED, {}, "HC_OD7_ORDER176E_ISSUE_SHA256"),
    ]
    for label, test, changes, reason in cases:
        out = controls / (label + "-output")
        out.mkdir()
        invoke(binary, test, controls / label, env | changes | {"HC_OD7_ORDER176E_OUTPUT": str(out)}, reason)
        m.need(not list(out.iterdir()), "unexpected exported files on denial")
    m.need(not list(trial.rglob("order176e-consumed.json")) and not list(trial.rglob("run.json")), "issue")
    m.save(trial / "summary.json", dict(issued=False, qualification=False, gets=0, entries=len(index),
           phases=sum(2*len(p["blocks"]) for p in rows.values()), input_sha256=seal,
           overlay_sha256=manifest["overlay_sha256"], build=binaries, rejected=[c[0] for c in cases]))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    for key in ("trial", "binary", "build"):
        cli.add_argument(key, type=Path)
    run(**vars(cli.parse_args()))
