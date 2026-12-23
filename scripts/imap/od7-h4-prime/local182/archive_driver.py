"""Build the §182 archive bridge from the same prepared window as diagnostic S2."""
from pathlib import Path
import shutil
import subprocess
import sys
import os

import archive_replay as ar
from p_install import compose_window

HERE = Path(__file__).resolve().parent


def execute(command, logfile):
    with logfile.open("xb") as stream:
        subprocess.run(command, stdout=stream, stderr=subprocess.STDOUT, check=True)


def run(inputs, dest):
    ar.need(sys.platform == "linux", "run the standalone bridge on Linux")
    ar.need(shutil.disk_usage(dest.parent).free > (2 << 30), "workspace reserve")
    dest.mkdir()
    src = dest / "src"
    compose_window(src)
    for path in (HERE/"replay.rs", HERE.parent/"local181/marker.rs"):
        shutil.copyfile(path, src/path.name)
    compiler = Path.home()/".cargo/bin/rustc"
    os.environ["RUSTUP_TOOLCHAIN"] = "1.94.0"
    os.environ["RUSTUP_AUTO_INSTALL"] = "0"
    binary = dest/"replay"
    execute([compiler, "--version", "--verbose"], dest/"compiler.log")
    execute([compiler, "--edition", "2024", "-O", src/"replay.rs", "-o", binary], dest/"compile.log")
    plan = ar.load(inputs/"plan.json")
    receipt = dict(binary=ar.old.sha(binary), plan=ar.old.sha(inputs/"plan.json"),
                   sources={p.name: ar.old.sha(p) for p in src.iterdir()})
    ar.save(dest/"build.json", receipt)
    for tag in ar.TAGS:
        for slot in range(3):
            selected = [w for w in plan["windows"] if w["tag"] == tag and w["slot"] == slot]
            ar.need(len(selected) == 4, "incomplete slot")
            args = [v for w in selected for v in (str(w["epoch"]),w["name"],str(w["rows"]))]
            execute([binary, inputs, dest, *args], dest/f"{tag}-s{slot}.log")
        print(tag, "drained", flush=True)
    ar.need(ar.old.sha(binary) == receipt["binary"], "binary changed")


if __name__ == "__main__":
    run(*map(Path,sys.argv[1:]))
