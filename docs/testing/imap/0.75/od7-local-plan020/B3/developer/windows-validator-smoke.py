"""Run the pure validator unit tests against existing Windows Cargo artifacts.

The Linux process fixture still needs its own build and run. The types below
stand in for its surrounding evidence structs only.
"""

import argparse
import json
import subprocess
from pathlib import Path


ROOT = Path("target/debug")
SOURCE = "crates/hydracache-server/tests/support/imap_m3_read_index_trace.rs"
SCHEMA = "crates/hydracache-server/src/imap_put_confirmation_trace.rs"
BASE = "456aa812fee166613dcba0cd29c17a7faa753118"
FINGERPRINTS = ROOT / ".fingerprint"


def fingerprint(crate, digest):
    for candidate in FINGERPRINTS.glob(f"*/lib-{crate}"):
        suffix = candidate.parent.name.rsplit("-", 1)[1]
        library = ROOT / "deps" / f"lib{crate}-{suffix}.rlib"
        if library.exists() and candidate.read_text().strip() == digest:
            return library
    raise RuntimeError(f"No Windows library for {crate} ({digest})")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", action="store_true", help="Run the saved red test on the old module")
    options = parser.parse_args()
    # Use one dependency graph so the serde types and derives link consistently.
    graphs = sorted(
        FINGERPRINTS.glob("hydracache-server-*/lib-hydracache_server.json"),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    crates = ("hydracache", "hydracache_cluster_raft", "hydracache_client_hc2", "serde", "serde_json")
    for graph in graphs:
        metadata = json.loads(graph.read_text())
        if "od7-read-trace" not in json.loads(metadata["features"]):
            continue
        hashes = {name: digest for _, name, _, digest in metadata["deps"]}
        try:
            libraries = {crate: fingerprint(crate, hashes[crate].to_bytes(8, "little").hex())
                         for crate in crates}
        except RuntimeError:
            continue
        break
    else:
        raise RuntimeError("Run cargo test with od7-read-trace to populate the existing target")

    scratch = ROOT.parent / "plan020-b3-validator"
    scratch.mkdir(exist_ok=True)
    driver = scratch / "driver.rs"
    module = scratch / "read_index_trace.rs"
    program = scratch / ("validator-baseline.exe" if options.baseline else "validator-smoke.exe")
    evidence = Path(__file__).parent
    if options.baseline:
        source = subprocess.check_output(["git", "show", f"{BASE}:{SOURCE}"], text=True)
        patch = (evidence / "01-old-validator-test.patch").read_text(encoding="utf-8")
        before = next(line[1:] for line in patch.splitlines() if line.startswith("     fn path"))
        test = "\n".join(line[1:] for line in patch.splitlines()
                         if line.startswith("+") and not line.startswith("+++"))
        assert source.count(before) == 1
        source = source.replace(before, test + "\n" + before)
    else:
        source = Path(SOURCE).read_text(encoding="utf-8")
        source = source.replace('#[path = "../../src/imap_put_confirmation_trace.rs"]',
                                f'#[path = "../../{SCHEMA}"]')
        source += "\n" + (evidence / "replay-server-captures.rs").read_text(encoding="utf-8")
    module.write_text(source, encoding="utf-8")
    driver.write_text(
        """mod read_index_trace;
use std::path::PathBuf;
const MAX_ATTEMPTS: u64 = 8192;
const PORTS: [u16; 3] = [32610, 32929, 32502];
fn writer_generation(slot: u8) -> u64 { 75100 + u64::from(slot) }
struct Evidence { root: PathBuf }
impl Evidence {
    fn record(&mut self, _: &str, _: serde_json::Value) {}
}
struct WriterResult { attempts: Vec<serde_json::Value> }
struct WriterSeed { slot: u8, partition: u32 }
""",
        encoding="utf-8",
    )
    command = ["rustc", "+1.94.0", "--edition=2021", "--test",
               "-L", f"dependency={ROOT / 'deps'}"]
    for crate, library in libraries.items():
        command.extend(["--extern", f"{crate}={library}"])
    command.extend([str(driver), "-o", str(program)])
    print(subprocess.list2cmdline(command), flush=True)
    compiled = subprocess.run(command)
    print(f"compile exit={compiled.returncode}", flush=True)
    if compiled.returncode:
        return compiled.returncode
    args = ["plan020_baseline_confirmation_chain"] if options.baseline else []
    result = subprocess.run([str(program), "--nocapture", "--test-threads=1", *args])
    print(f"tests exit={result.returncode}", flush=True)
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
