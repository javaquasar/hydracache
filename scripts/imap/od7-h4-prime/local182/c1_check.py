"""Run four read-only C1 contract checks against the archived harness."""
from argparse import ArgumentParser
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import c1_build as b
from c1_admission import load, require

TESTS = {
    "local182_plan": "imap_od7::h4_ax42::local_c1_182::local182_plan",
    "local182_legacy128": "imap_od7::h4_ax42::local_c1_182::local182_legacy128",
    "local182_refusals": "imap_od7::h4_ax42::local_c1_182::local182_refusals",
    "local182_bundle": "imap_od7::h4_ax42::local_c1_182::local182_bundle",
}


def run(folder):
    require(folder.resolve().is_relative_to(b.BRANCH), "C1 evidence directory")
    artifacts = load(folder / "build.json")
    require(artifacts["cases"] == TESTS, "registered read-only tests differ")
    assembly = load(folder / "assembly.json")
    require(b.sha(folder / "assembly.json") == artifacts["assembly_sha256"]
            and b.sha(b.HERE / "c1_build.py") == assembly["installer_sha256"]
            and b.sha(b.HERE / "c1_clean.rs") == b.sha(folder / "composed/c1_clean.rs"), "source binding")
    require(set(artifacts["binaries"]) == {"harness", "daemon"}, "binary set")
    output = folder / "export"
    output.mkdir()
    outcomes = {}
    env = {key: value for key,value in os.environ.items()
           if not key.startswith(("HC_", "HYDRACACHE_", "OD7_", "RUST", "CARGO_"))}
    env["OD7_C1_PLAN_EXPORT_182"] = str(output.resolve())
    with tempfile.TemporaryDirectory(prefix="od7-c1-plan-only-") as work:
        scratch = Path(work)
        for name, tokens in artifacts["binaries"].items():
            before = folder / name
            require(before.is_file() and not before.is_symlink() and b.sha(before) == tokens["sha256"],
                    "saved executable digest")
            dest = scratch / name
            shutil.copyfile(before, dest)
            require(b.sha(dest) == tokens["sha256"], "copy digest")
            # §182 tests inspect the daemon and compute its digest. Execution is disabled.
            dest.chmod(0o500 if name == "harness" else 0o400)
        for label, name in TESTS.items():
            with (folder/(label+".log")).open("xb") as log:
                result = subprocess.run([scratch/"harness", "--exact", name, "--include-ignored",
                                         "--test-threads=1"], cwd=scratch, env=env, stdout=log,
                                        stderr=subprocess.STDOUT, check=False, timeout=180)
            outcomes[label] = result.returncode
    b.save(folder/"outcomes.json",dict(build_sha256=b.sha(folder/"build.json"), outcomes=outcomes,
           exports={p.name:b.sha(p) for p in sorted(output.iterdir()) if p.is_file()},
           issued_gets=0, execution_authorized=False))
    require(all(status == 0 for status in outcomes.values()), "C1 checks failed")


if __name__ == "__main__":
    cli = ArgumentParser(description=__doc__)
    cli.add_argument("--build", type=Path, required=True)
    opts = cli.parse_args()
    require(sys.platform == "linux" and os.geteuid() != 0, "non-root Linux")
    run(opts.build)
