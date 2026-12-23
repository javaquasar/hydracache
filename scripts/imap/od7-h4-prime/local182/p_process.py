"""Exercise the actual generated writer and file control with inert inputs."""
from argparse import ArgumentParser
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import p_install as p

BASE = p.ROOT / "target/od7-pipeline-075/section-182/p"

def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--composition", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    composition, output = args.composition.resolve(), args.out.resolve()
    if not all(path.is_relative_to(BASE) for path in (composition, output)):
        raise ValueError("use local §182 P evidence directories")
    output.mkdir()
    with tempfile.TemporaryDirectory(prefix="od7-182-file-gate-") as raw:
        temp = Path(raw)
        assembly = json.loads((composition / "assembly.json").read_bytes())
        sources = {}
        for name in ("od7_read_trace.rs", "typed_buffer.rs", "p_window.rs"):
            rel = p.old.RAFT + name
            original = composition / "assembled" / rel
            digest = p.sha(original)
            if digest != assembly["changes"][rel]["after"]:
                raise ValueError(f"{name} hash mismatch")
            sources[name] = digest
            shutil.copyfile(original, temp / name)
        shutil.copyfile(p.HERE / "p_process.rs", temp / "main.rs")
        (temp / "od7_h6_trace.rs").write_text("""use std::time::Instant;
pub fn capture_origin() -> Instant { Instant::now() }
pub fn open_block(_: u64, _: Instant) {}
pub fn close_block(_: u64) {}
""", encoding="utf-8")
        env = os.environ | {"RUSTUP_TOOLCHAIN":"1.94.0"}
        rustc = Path.home() / ".cargo/bin/rustc"
        with (output / "compile.log").open("xb") as log:
            subprocess.run([rustc, "--edition=2024", "-D", "warnings", "main.rs", "-o", "file-gate"],
                           cwd=temp, env=env, stdout=log, stderr=subprocess.STDOUT, check=True)
        for scenario in ("valid", "timeout"):
            with (output / f"{scenario}.log").open("xb") as log:
                subprocess.run([temp / "file-gate", output / scenario, scenario], cwd=temp,
                               env=env, stdout=log, stderr=subprocess.STDOUT, check=True)
        shutil.copyfile(temp / "file-gate", output / "file-gate")
        for name in ("main.rs", "od7_h6_trace.rs"):
            shutil.copyfile(temp / name, output / name)
        receipt = {"sources": sources, "binary_sha256":p.sha(output / "file-gate"),
                   "scenarios":["valid", "timeout"],"issued_gets":0}
        (output / "process-receipt.json").write_text(json.dumps(receipt, sort_keys=True, indent=2)+"\n",
                                                     encoding="utf8")

if __name__ == "__main__":
    main()
