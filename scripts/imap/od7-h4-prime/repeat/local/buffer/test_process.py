"""Replay both writers through the generated gate in separate local processes."""

from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import install

WORK = install.HERE.parents[5] / "target/od7-pipeline-075/section-162/buffer-dev"


def rows(path):
    events = []
    for line in (path / "od7-read-trace.tsv").read_text("utf8").splitlines():
        stamp, kind, context, *payload = line.split("\t")
        assert int(stamp) > 0
        assert context == "0" * 32
        events.append((kind, tuple(payload)))
    return sorted(events)


def main():
    source = Path(sys.argv[1]).resolve() / install.RAFT
    work = Path(tempfile.mkdtemp(prefix="capture-process-", dir=WORK)).resolve()
    for name in ("od7_read_trace.rs", "od7_local_typed_buffer.rs"):
        shutil.copyfile(source / name, work / name)
    shutil.copyfile(install.HERE / "capture_process.rs", work / "main.rs")
    (work / "od7_h6_trace.rs").write_text(
        """use std::time::Instant;
pub fn capture_origin() -> Instant { Instant::now() }
pub fn open_block(_: u64, _: Instant) {}
pub fn close_block(_: u64) {}
""", encoding="utf8",
    )
    output = work / "capture-process.exe"
    subprocess.run(["rustc", "--edition", "2024", "-D", "warnings", "main.rs", "-o", str(output)],
                   cwd=work, check=True)
    for mode in ("typed", "legacy", "stale"):
        subprocess.run([str(output), str(work / mode), mode], check=True)
    expected = sorted(("hc2_dispatch", ("42", str(100 * i + n), ""))
                      for i in [1, 2] for n in range(64))
    assert rows(work / "typed") == rows(work / "legacy") == expected
    print("Both control modes emitted exactly the same 128 invocation events")
    print("Raw capture retained in", work.name)


if __name__ == "__main__":
    main()
